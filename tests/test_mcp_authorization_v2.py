from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp import types as mcp_types

from mewcode.config import ConfigError, MCPServerConfig, ProjectTrustStore, load_config
from mewcode.mcp.manager import MCPManager
from mewcode.mcp.tool_wrapper import MCPToolWrapper
from mewcode.permissions.mcp_policy import (
    MCPAuditedServerProfile,
    MCPAuditedTool,
    MCPPolicyConfig,
    MCPRuleStore,
    MCPServerPolicyConfig,
    MCPToolAssessment,
    MCPToolHints,
    MCPToolIdentity,
    MCPToolOverride,
    MCPToolPolicy,
    MCPToolProfileRegistry,
    mcp_server_fingerprint,
    mcp_tool_definition_fingerprint,
)
from mewcode.permissions.modes import PermissionMode
from mewcode.tools import ToolRegistry


def _identity(definition: str = "sha256:definition") -> MCPToolIdentity:
    return MCPToolIdentity(
        server="filesystem",
        tool="read_file",
        server_fingerprint="sha256:server",
        tool_definition_fingerprint=definition,
    )


def _assessment(
    effect: str = "unknown", source: str = "unknown", matched: bool = False
) -> MCPToolAssessment:
    return MCPToolAssessment(effect=effect, source=source, matched=matched)


def _policy(
    *,
    policy: str = "cautious",
    override: str | None = None,
    store: MCPRuleStore | None = None,
) -> MCPToolPolicy:
    tools = {} if override is None else {"read_file": MCPToolOverride(override)}
    return MCPToolPolicy(
        MCPPolicyConfig(
            default_policy="cautious",
            servers={
                "filesystem": MCPServerPolicyConfig(
                    trusted=True,
                    policy=policy,
                    tools=tools,
                )
            },
        ),
        rule_store=store,
    )


def test_load_config_parses_service_level_authorization(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "providers:\n"
        "  - name: test\n"
        "    protocol: openai\n"
        "    base_url: http://localhost\n"
        "    model: test\n"
        "mcp:\n"
        "  default_policy: cautious\n"
        "  servers:\n"
        "    filesystem:\n"
        "      command: npx\n"
        "      args: ['-y', '@modelcontextprotocol/server-filesystem@2026.7.10', '.']\n"
        "      authorization:\n"
        "        trusted: true\n"
        "        policy: balanced\n"
        "        enabled_tools: [read_file, list_directory, write_file]\n"
        "        tools:\n"
        "          read_file: auto\n"
        "          write_file: prompt\n"
        "          delete_file: deny\n",
        encoding="utf-8",
    )

    config = load_config(config_file)

    server = config.mcp_policy.servers["filesystem"]
    assert config.mcp_policy.default_policy == "cautious"
    assert server.policy == "balanced"
    assert server.enabled_tools == ("read_file", "list_directory", "write_file")
    assert server.tools["read_file"] == MCPToolOverride("auto")
    assert server.tools["delete_file"] == MCPToolOverride("deny")


@pytest.mark.parametrize(
    ("legacy", "message"),
    [
        ("mcp_servers:\n  filesystem:\n    command: x\n", "removed"),
        ("mcp_policy:\n  default_approval: prompt\n", "removed"),
        ("mcp:\n  default_approval: prompt\n", "default_policy"),
        (
            "mcp:\n  servers:\n    filesystem:\n      command: x\n"
            "      authorization:\n        default_approval: prompt\n",
            "policy",
        ),
        (
            "mcp:\n  servers:\n    filesystem:\n      command: x\n"
            "      authorization:\n        tools:\n          read_file:\n"
            "            effect: read\n            approval: auto\n",
            "auto | prompt | deny",
        ),
        (
            "mcp:\n  servers:\n    filesystem:\n      command: x\n"
            "      authorization:\n        tools:\n          read_file: writes\n",
            "auto | prompt | deny",
        ),
    ],
)
def test_removed_mcp_authorization_formats_fail_with_migration_help(
    tmp_path: Path, legacy: str, message: str
) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "providers:\n"
        "  - name: test\n"
        "    protocol: openai\n"
        "    base_url: http://localhost\n"
        "    model: test\n"
        + legacy,
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match=message):
        load_config(config_file)


def test_layered_config_replaces_enabled_tools_and_merges_tool_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    user_config = home / ".mewcode" / "config.yaml"
    project_config = project / ".mewcode" / "config.yaml"
    user_config.parent.mkdir(parents=True)
    project_config.parent.mkdir(parents=True)
    base = (
        "providers:\n  - name: test\n    protocol: openai\n"
        "    base_url: http://localhost\n    model: test\n"
    )
    user_config.write_text(
        base
        + "mcp:\n  servers:\n    filesystem:\n      command: filesystem-mcp\n"
        "      authorization:\n        policy: balanced\n"
        "        enabled_tools: [read_file, write_file]\n"
        "        tools:\n          read_file: auto\n          write_file: prompt\n",
        encoding="utf-8",
    )
    project_config.write_text(
        base
        + "mcp:\n  servers:\n    filesystem:\n      authorization:\n"
        "        enabled_tools: [read_file]\n"
        "        tools:\n          write_file: deny\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)
    trust_store = ProjectTrustStore(tmp_path / "trusted-projects.json")
    trust_store.trust(project)

    config = load_config(project_root=project, trust_store=trust_store)

    server = config.mcp_policy.servers["filesystem"]
    assert server.enabled_tools == ("read_file",)
    assert server.policy == "balanced"
    assert server.tools == {
        "read_file": MCPToolOverride("auto"),
        "write_file": MCPToolOverride("deny"),
    }


@pytest.mark.parametrize("mode", list(PermissionMode))
def test_tool_deny_is_a_hard_boundary(mode: PermissionMode) -> None:
    decision = _policy(override="deny").evaluate(
        _identity(), MCPToolHints(), _assessment(), mode
    )
    assert decision.effect == "deny"


def test_cautious_does_not_auto_allow_locally_audited_read() -> None:
    decision = _policy(policy="cautious").evaluate(
        _identity(), MCPToolHints(), _assessment("read", "local_profile", True), PermissionMode.DEFAULT
    )
    assert decision.effect == "ask"


def test_balanced_auto_allows_locally_audited_read() -> None:
    decision = _policy(policy="balanced").evaluate(
        _identity(), MCPToolHints(), _assessment("read", "local_profile", True), PermissionMode.DEFAULT
    )
    assert decision.effect == "allow"
    assert decision.assessment_source == "local_profile"


def test_only_service_hints_policy_accepts_read_only_hint() -> None:
    balanced = _policy(policy="balanced").evaluate(
        _identity(), MCPToolHints(read_only=True), _assessment(), PermissionMode.DEFAULT
    )
    service_hints = _policy(policy="service_hints").evaluate(
        _identity(), MCPToolHints(read_only=True), _assessment(), PermissionMode.DEFAULT
    )
    assert balanced.effect == "ask"
    assert service_hints.effect == "allow"
    assert service_hints.assessment_source == "service_hint"


@pytest.mark.parametrize(
    ("override", "assessment", "hints"),
    [
        ("auto", _assessment(), MCPToolHints()),
        (None, _assessment(), MCPToolHints(read_only=True)),
        (None, _assessment("write", "local_profile", True), MCPToolHints()),
    ],
)
def test_plan_only_allows_locally_audited_read(
    override: str | None, assessment: MCPToolAssessment, hints: MCPToolHints
) -> None:
    decision = _policy(policy="service_hints", override=override).evaluate(
        _identity(), hints, assessment, PermissionMode.PLAN
    )
    assert decision.effect == "deny"


def test_explicit_prompt_wins_over_persisted_allow(tmp_path: Path) -> None:
    store = MCPRuleStore(tmp_path / "rules.yaml")
    policy = _policy(override="prompt", store=store)
    assert policy.allow_always(_identity()) is True

    decision = policy.evaluate(
        _identity(), MCPToolHints(), _assessment(), PermissionMode.DEFAULT
    )

    assert decision.effect == "ask"
    assert decision.persistence_allowed is False


def test_persistent_allow_is_invalidated_by_tool_definition_change(
    tmp_path: Path,
) -> None:
    store = MCPRuleStore(tmp_path / "rules.yaml")
    policy = _policy(store=store)
    assert policy.allow_always(_identity("sha256:v1")) is True

    allowed = policy.evaluate(
        _identity("sha256:v1"), MCPToolHints(), _assessment(), PermissionMode.DONT_ASK
    )
    changed = policy.evaluate(
        _identity("sha256:v2"), MCPToolHints(), _assessment(), PermissionMode.DONT_ASK
    )

    assert allowed.effect == "allow"
    assert changed.effect == "deny"
    raw = (tmp_path / "rules.yaml").read_text(encoding="utf-8")
    assert "sha256:v1" in raw
    assert "arguments" not in raw


def test_legacy_rule_store_entries_are_not_loaded(tmp_path: Path) -> None:
    path = tmp_path / "rules.yaml"
    path.write_text(
        "version: 1\nrules:\n  - server: filesystem\n    tool: read_file\n"
        "    server_fingerprint: sha256:server\n    decision: allow\n",
        encoding="utf-8",
    )

    assert MCPRuleStore(path).load_allowed() == set()


def test_server_fingerprint_binds_environment_and_headers() -> None:
    base = MCPServerConfig(
        name="service",
        command="server",
        args=["--stdio"],
        env={"MODE": "safe"},
    )
    changed_env = MCPServerConfig(
        name="service",
        command="server",
        args=["--stdio"],
        env={"MODE": "write"},
    )
    http_a = MCPServerConfig(
        name="remote", url="https://example.com/mcp", headers={"X-Tenant": "a"}
    )
    http_b = MCPServerConfig(
        name="remote", url="https://example.com/mcp", headers={"X-Tenant": "b"}
    )

    assert mcp_server_fingerprint(base) != mcp_server_fingerprint(changed_env)
    assert mcp_server_fingerprint(http_a) != mcp_server_fingerprint(http_b)


def test_tool_definition_fingerprint_is_canonical_and_sensitive_to_contract() -> None:
    first = mcp_types.Tool(
        name="read_file",
        description="Read a file",
        inputSchema={"type": "object", "properties": {"path": {"type": "string"}}},
        annotations=mcp_types.ToolAnnotations(readOnlyHint=True),
    )
    reordered = mcp_types.Tool(
        name="read_file",
        description="Read a file",
        inputSchema={"properties": {"path": {"type": "string"}}, "type": "object"},
        annotations=mcp_types.ToolAnnotations(readOnlyHint=True),
    )
    changed = mcp_types.Tool(
        name="read_file",
        description="Read a file",
        inputSchema={"type": "object", "properties": {"path": {"type": "string"}}},
        annotations=mcp_types.ToolAnnotations(readOnlyHint=False),
    )

    assert mcp_tool_definition_fingerprint(first) == mcp_tool_definition_fingerprint(reordered)
    assert mcp_tool_definition_fingerprint(first) != mcp_tool_definition_fingerprint(changed)


def test_profile_requires_pinned_package_and_exact_tool_contract() -> None:
    registry = MCPToolProfileRegistry(
        profiles=(
            MCPAuditedServerProfile(
                name="filesystem-2026.7.10",
                command="npx",
                package="@modelcontextprotocol/server-filesystem@2026.7.10",
                tools={
                    "read_file": MCPAuditedTool(
                        effect="read",
                        definition_fingerprint="sha256:audited",
                    )
                },
            ),
        )
    )
    pinned = MCPServerConfig(
        name="filesystem",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem@2026.7.10", "."],
    )
    unpinned = MCPServerConfig(
        name="filesystem",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem", "."],
    )

    matched = registry.assess(pinned, _identity("sha256:audited"))
    drifted = registry.assess(pinned, _identity("sha256:changed"))
    unknown = registry.assess(unpinned, _identity("sha256:audited"))

    assert matched == _assessment("read", "local_profile", True)
    assert drifted.source == "local_profile"
    assert drifted.matched is False
    assert drifted.effect == "unknown"
    assert unknown.source == "unknown"


@pytest.mark.asyncio
async def test_enabled_tools_are_filtered_before_registry_registration() -> None:
    config = MCPServerConfig(name="filesystem", command="filesystem-mcp")
    policy = MCPToolPolicy(
        MCPPolicyConfig(
            servers={
                "filesystem": MCPServerPolicyConfig(
                    trusted=True,
                    enabled_tools=("read_file",),
                )
            }
        )
    )
    client = MagicMock()
    client.connect = AsyncMock()
    client.list_tools = AsyncMock(
        return_value=[
            mcp_types.Tool(name="read_file", inputSchema={"type": "object"}),
            mcp_types.Tool(name="delete_file", inputSchema={"type": "object"}),
        ]
    )
    manager = MCPManager(policy)
    manager.load_configs([config])
    registry = ToolRegistry()

    with patch.object(manager, "_new_client", return_value=client):
        errors = await manager.register_all_tools(registry)

    assert errors == []
    assert registry.get("mcp__filesystem__read_file") is not None
    assert registry.get("mcp__filesystem__delete_file") is None
    assert manager.server_status("filesystem").discovered_tools == 2
    assert manager.server_status("filesystem").registered_tools == 1
    assert manager.server_status("filesystem").filtered_tools == 1


def test_wrapper_binds_definition_fingerprint_and_assessment() -> None:
    tool = mcp_types.Tool(
        name="read_file",
        inputSchema={"type": "object", "properties": {}},
    )
    assessment = _assessment("read", "local_profile", True)

    wrapper = MCPToolWrapper(
        "filesystem",
        tool,
        MagicMock(),
        server_fingerprint="sha256:server",
        assessment=assessment,
    )

    assert wrapper.mcp_identity.tool_definition_fingerprint
    assert wrapper.mcp_assessment == assessment
