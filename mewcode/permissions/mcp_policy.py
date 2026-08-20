"""Independent authorization policy for external MCP tool calls."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from mewcode.permissions.modes import DecisionEffect, PermissionMode

MCPApproval = Literal["auto", "prompt", "deny"]
MCPServicePolicy = Literal["cautious", "balanced", "service_hints"]
MCPEffect = Literal["read", "write", "destructive", "unknown"]
MCPAssessmentSource = Literal["local_profile", "service_hint", "unknown"]
MCPServerTrustState = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class MCPServerIdentity:
    server: str
    server_fingerprint: str


@dataclass(frozen=True)
class MCPToolIdentity:
    server: str
    tool: str
    server_fingerprint: str
    tool_definition_fingerprint: str


@dataclass(frozen=True)
class MCPToolHints:
    read_only: bool | None = None
    destructive: bool | None = None
    idempotent: bool | None = None
    open_world: bool | None = None


@dataclass(frozen=True)
class MCPToolOverride:
    approval: MCPApproval


@dataclass(frozen=True)
class MCPToolAssessment:
    effect: MCPEffect = "unknown"
    source: MCPAssessmentSource = "unknown"
    matched: bool = False


@dataclass(frozen=True)
class MCPAuditedTool:
    effect: MCPEffect
    definition_fingerprint: str


@dataclass(frozen=True)
class MCPAuditedServerProfile:
    name: str
    command: str
    package: str
    tools: dict[str, MCPAuditedTool] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPServerPolicyConfig:
    # None means no explicit config decision: require first-connection confirmation.
    trusted: bool | None = None
    policy: MCPServicePolicy = "cautious"
    enabled_tools: tuple[str, ...] | None = None
    disabled_tools: tuple[str, ...] = ()
    tools: dict[str, MCPToolOverride] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPPolicyConfig:
    default_policy: MCPServicePolicy = "cautious"
    servers: dict[str, MCPServerPolicyConfig] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPPolicyDecision:
    effect: DecisionEffect
    reason: str
    persistence_allowed: bool = False
    assessment_source: MCPAssessmentSource = "unknown"


def canonical_mcp_tool_name(server: str, tool: str) -> str:
    """UI/registry name only; authorization always uses MCPToolIdentity."""
    return f"mcp__{server}__{tool}"


def mcp_server_fingerprint(config: Any) -> str:
    """Bind persisted approval to a connection target without storing secrets."""
    if getattr(config, "command", None):
        command = str(config.command)
        resolved = shutil.which(command) or command
        identity = {
            "transport": "stdio",
            "command": os.path.normcase(str(Path(resolved).expanduser().resolve(strict=False))),
            "args": list(getattr(config, "args", ()) or ()),
            "env": dict(getattr(config, "env", {}) or {}),
        }
    else:
        identity = {
            "transport": "http",
            "url": str(getattr(config, "url", "") or ""),
            "headers": dict(getattr(config, "headers", {}) or {}),
        }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _compat_field(value: Any, snake_name: str, camel_name: str, default: Any = None) -> Any:
    return getattr(value, snake_name, getattr(value, camel_name, default))


def _canonical_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _canonical_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if hasattr(value, "model_dump"):
        return _canonical_value(value.model_dump(mode="json", by_alias=True, exclude_none=False))
    return str(value)


def mcp_tool_definition_fingerprint(tool_def: Any) -> str:
    """Hash the full MCP contract so approvals expire when a tool drifts."""
    identity = {
        "name": str(getattr(tool_def, "name", "")),
        "description": str(getattr(tool_def, "description", "") or ""),
        "input_schema": _canonical_value(
            _compat_field(tool_def, "input_schema", "inputSchema", {})
        ),
        "output_schema": _canonical_value(
            _compat_field(tool_def, "output_schema", "outputSchema")
        ),
        "annotations": _canonical_value(getattr(tool_def, "annotations", None)),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


_SENSITIVE_ARGUMENT_KEY = re.compile(
    r"(?:authorization|api[_-]?key|token|password|passwd|secret|cookie|credential)",
    re.IGNORECASE,
)


def redact_mcp_arguments(value: Any, *, _depth: int = 0) -> Any:
    """Return a bounded, display-safe copy of MCP arguments."""
    if _depth >= 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in list(value.items())[:50]:
            name = str(key)
            redacted[name] = (
                "[REDACTED]"
                if _SENSITIVE_ARGUMENT_KEY.search(name)
                else redact_mcp_arguments(item, _depth=_depth + 1)
            )
        return redacted
    if isinstance(value, (list, tuple)):
        return [redact_mcp_arguments(item, _depth=_depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return value if len(value) <= 240 else value[:237] + "..."
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:240]


def describe_mcp_permission(
    identity: MCPToolIdentity,
    policy: MCPServicePolicy,
    assessment: MCPToolAssessment,
    hints: MCPToolHints,
    arguments: dict[str, Any],
) -> str:
    match_state = "matched" if assessment.matched else "not matched"
    annotations = (
        f"readOnly={hints.read_only}, destructive={hints.destructive}, "
        f"idempotent={hints.idempotent}, openWorld={hints.open_world}"
    )
    safe_arguments = json.dumps(
        redact_mcp_arguments(arguments),
        ensure_ascii=False,
        sort_keys=True,
    )
    return "\n".join(
        (
            f"Server: {identity.server}",
            f"Tool: {identity.tool}",
            f"Policy: {policy}",
            f"Local assessment: {assessment.effect} ({assessment.source}, {match_state})",
            f"Service annotations: {annotations}",
            f"Definition: {identity.tool_definition_fingerprint[:19]}",
            f"Arguments: {safe_arguments}",
        )
    )


BUILTIN_MCP_PROFILES = (
    MCPAuditedServerProfile(
        name="filesystem-2026.7.10",
        command="npx",
        package="@modelcontextprotocol/server-filesystem@2026.7.10",
        tools={
            "read_file": MCPAuditedTool(
                "read", "sha256:2837701b6da8a6366f51c59d685f8e03f4e84e9462fbe19db1d41ae7065df51f"
            ),
            "read_text_file": MCPAuditedTool(
                "read", "sha256:561a090534e935660e1ed6f8aff423e44edb7945960839106c38a6974ea28885"
            ),
            "read_media_file": MCPAuditedTool(
                "read", "sha256:8255f7b691703e3cc74e4bfe5ef88536d258a2fd41ca66000da4623c9e9428e9"
            ),
            "read_multiple_files": MCPAuditedTool(
                "read", "sha256:a9288655465f9cade39d118be8077a24fa748e52f3c7c5ad1630e74844183c96"
            ),
            "list_directory": MCPAuditedTool(
                "read", "sha256:1682112ad81153f554e904f01fa0aa9e0c0306db82475d94e2ff4fdec10ebdf4"
            ),
            "list_directory_with_sizes": MCPAuditedTool(
                "read", "sha256:f3e1a9d4e54da31a9f9eee42b724b4afbae50034868864e2da42baa74e7f84f9"
            ),
            "directory_tree": MCPAuditedTool(
                "read", "sha256:c9208f38ce5ece12db2b212f70237f2456825bb86cc667f320eba9db9af02a95"
            ),
            "search_files": MCPAuditedTool(
                "read", "sha256:ae6fe5ffea9ed33299909b57f239c639f0f3569c66cca558ae5ea473124882fd"
            ),
            "get_file_info": MCPAuditedTool(
                "read", "sha256:84d74d76d6fa4bf15e77f1154eb2cd79e2c42c13e769d00c2a5b2aceef693133"
            ),
            "list_allowed_directories": MCPAuditedTool(
                "read", "sha256:417ecf62f26161e50b7c27690e1c90d56cd1d12340813a96005439a1d7616fc8"
            ),
        },
    ),
)


class MCPToolProfileRegistry:
    """Locally audited, version-pinned MCP tool classifications."""

    def __init__(
        self, profiles: tuple[MCPAuditedServerProfile, ...] | None = None
    ) -> None:
        self.profiles = BUILTIN_MCP_PROFILES if profiles is None else profiles

    @staticmethod
    def _command_name(command: str | None) -> str:
        name = Path(command or "").name.lower()
        for suffix in (".exe", ".cmd", ".bat"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        return name

    def assess(self, config: Any, identity: MCPToolIdentity) -> MCPToolAssessment:
        command = self._command_name(getattr(config, "command", None))
        args = tuple(str(arg) for arg in (getattr(config, "args", ()) or ()))
        for profile in self.profiles:
            if command != self._command_name(profile.command) or profile.package not in args:
                continue
            tool = profile.tools.get(identity.tool)
            if tool is None:
                return MCPToolAssessment(source="local_profile", matched=False)
            if tool.definition_fingerprint != identity.tool_definition_fingerprint:
                return MCPToolAssessment(source="local_profile", matched=False)
            return MCPToolAssessment(
                effect=tool.effect,
                source="local_profile",
                matched=True,
            )
        return MCPToolAssessment()


class MCPServerTrustStore:
    """User-owned first-connection trust bound to the MCP connection target."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "mcp-trust.yaml"))

    def load_trusted(self) -> set[MCPServerIdentity]:
        if not self.path.is_file():
            return set()
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return set()
        entries = raw.get("servers", []) if isinstance(raw, dict) else []
        trusted: set[MCPServerIdentity] = set()
        if not isinstance(entries, list):
            return trusted
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("decision") != "trust":
                continue
            server = entry.get("server")
            fingerprint = entry.get("server_fingerprint")
            if all(
                isinstance(value, str) and value
                for value in (server, fingerprint)
            ):
                trusted.add(MCPServerIdentity(server, fingerprint))
        return trusted

    def is_trusted(self, identity: MCPServerIdentity) -> bool:
        return identity in self.load_trusted()

    def append_trust(self, identity: MCPServerIdentity) -> bool:
        trusted = self.load_trusted()
        if identity in trusted:
            return True
        trusted.add(identity)
        entries = [
            {
                "server": item.server,
                "server_fingerprint": item.server_fingerprint,
                "decision": "trust",
            }
            for item in sorted(
                trusted,
                key=lambda item: (item.server, item.server_fingerprint),
            )
        ]
        payload = yaml.safe_dump(
            {"version": 1, "servers": entries},
            allow_unicode=True,
            sort_keys=False,
        )
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix="mcp-trust-", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError:
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        return True


class MCPRuleStore:
    """User-owned persistent MCP approvals; arguments and credentials are never stored."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or (Path.home() / ".mewcode" / "mcp-rules.yaml"))

    def load_allowed(self) -> set[MCPToolIdentity]:
        if not self.path.is_file():
            return set()
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            return set()
        if not isinstance(raw, dict) or raw.get("version") != 2:
            return set()
        entries = raw.get("rules", [])
        allowed: set[MCPToolIdentity] = set()
        if not isinstance(entries, list):
            return allowed
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("decision") != "allow":
                continue
            server = entry.get("server")
            tool = entry.get("tool")
            fingerprint = entry.get("server_fingerprint")
            definition = entry.get("tool_definition_fingerprint")
            if all(
                isinstance(value, str) and value
                for value in (server, tool, fingerprint, definition)
            ):
                allowed.add(MCPToolIdentity(server, tool, fingerprint, definition))
        return allowed

    def append_allow(self, identity: MCPToolIdentity) -> bool:
        allowed = self.load_allowed()
        if identity in allowed:
            return True
        allowed.add(identity)
        entries = [
            {
                "server": item.server,
                "tool": item.tool,
                "server_fingerprint": item.server_fingerprint,
                "tool_definition_fingerprint": item.tool_definition_fingerprint,
                "decision": "allow",
            }
            for item in sorted(
                allowed,
                key=lambda item: (
                    item.server,
                    item.tool,
                    item.server_fingerprint,
                    item.tool_definition_fingerprint,
                ),
            )
        ]
        payload = yaml.safe_dump(
            {"version": 2, "rules": entries},
            allow_unicode=True,
            sort_keys=False,
        )
        temporary: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix="mcp-rules-", suffix=".tmp", dir=self.path.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError:
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        return True


class MCPToolPolicy:
    def __init__(
        self,
        config: MCPPolicyConfig | None = None,
        *,
        rule_store: MCPRuleStore | None = None,
        server_trust_store: MCPServerTrustStore | None = None,
        profile_registry: MCPToolProfileRegistry | None = None,
    ) -> None:
        self.config = config or MCPPolicyConfig()
        self.rule_store = rule_store or MCPRuleStore()
        self.server_trust_store = server_trust_store or MCPServerTrustStore()
        self.profile_registry = profile_registry or MCPToolProfileRegistry()
        self._session_allowed: set[MCPToolIdentity] = set()
        self._session_trusted_servers: set[MCPServerIdentity] = set()

    def server_trust_state(
        self, identity: MCPServerIdentity
    ) -> MCPServerTrustState:
        server_config = self.config.servers.get(identity.server)
        if server_config is not None and server_config.trusted is not None:
            return "allow" if server_config.trusted else "deny"
        if (
            identity in self._session_trusted_servers
            or self.server_trust_store.is_trusted(identity)
        ):
            return "allow"
        return "ask"

    def server_is_trusted(
        self, server: str, server_fingerprint: str
    ) -> bool:
        return self.server_trust_state(
            MCPServerIdentity(server, server_fingerprint)
        ) == "allow"

    def trust_server(self, identity: MCPServerIdentity) -> bool:
        self._session_trusted_servers.add(identity)
        return self.server_trust_store.append_trust(identity)

    def allow_for_session(self, identity: MCPToolIdentity) -> None:
        self._session_allowed.add(identity)

    def allow_always(self, identity: MCPToolIdentity) -> bool:
        return self.rule_store.append_allow(identity)

    def server_config(self, server: str) -> MCPServerPolicyConfig:
        return self.config.servers.get(
            server,
            MCPServerPolicyConfig(policy=self.config.default_policy),
        )

    def policy_for(self, server: str) -> MCPServicePolicy:
        return self.server_config(server).policy

    def is_tool_enabled(self, server: str, tool: str) -> bool:
        config = self.server_config(server)
        enabled = config.enabled_tools
        return (
            (enabled is None or tool in enabled)
            and tool not in config.disabled_tools
        )

    def assess_tool(self, config: Any, identity: MCPToolIdentity) -> MCPToolAssessment:
        return self.profile_registry.assess(config, identity)

    def evaluate(
        self,
        identity: MCPToolIdentity,
        hints: MCPToolHints,
        assessment: MCPToolAssessment,
        mode: PermissionMode,
    ) -> MCPPolicyDecision:
        server_identity = MCPServerIdentity(
            identity.server, identity.server_fingerprint
        )
        if self.server_trust_state(server_identity) != "allow":
            return MCPPolicyDecision("deny", "MCP server is not trusted")

        server_config = self.server_config(identity.server)
        tool_override = server_config.tools.get(identity.tool)
        approval = tool_override.approval if tool_override is not None else None

        if identity.tool in server_config.disabled_tools:
            return MCPPolicyDecision("deny", "MCP tool is explicitly disabled")

        if (
            server_config.enabled_tools is not None
            and identity.tool not in server_config.enabled_tools
        ):
            return MCPPolicyDecision("deny", "MCP tool is not enabled")

        if approval == "deny":
            return MCPPolicyDecision("deny", "MCP tool is denied by policy")

        if mode is PermissionMode.PLAN:
            if (
                assessment.source == "local_profile"
                and assessment.matched
                and assessment.effect == "read"
            ):
                return MCPPolicyDecision(
                    "allow",
                    "Plan allows locally audited read-only MCP tool",
                    assessment_source="local_profile",
                )
            return MCPPolicyDecision(
                "deny", "Plan denies MCP tool not locally audited read-only"
            )

        if mode is PermissionMode.BYPASS:
            return MCPPolicyDecision("allow", "bypassPermissions allows trusted MCP tool")

        if approval == "prompt":
            if mode is PermissionMode.DONT_ASK:
                return MCPPolicyDecision("deny", "dontAsk cannot prompt for MCP tool")
            return MCPPolicyDecision(
                "ask", "MCP tool is configured to prompt", persistence_allowed=False
            )

        if approval == "auto":
            return MCPPolicyDecision(
                "allow", "MCP tool is explicitly configured for auto approval"
            )

        persisted = (
            identity in self._session_allowed
            or identity in self.rule_store.load_allowed()
        )
        if persisted:
            return MCPPolicyDecision(
                "allow", "MCP tool has explicit approval", persistence_allowed=True
            )

        if mode is PermissionMode.CUSTOM:
            return MCPPolicyDecision(
                "ask", "custom mode requires confirmation", persistence_allowed=True
            )

        source: MCPAssessmentSource = assessment.source
        auto_read = False
        reason = "MCP tool is not locally proven read-only"
        if (
            server_config.policy in {"balanced", "service_hints"}
            and assessment.source == "local_profile"
            and assessment.matched
            and assessment.effect == "read"
        ):
            auto_read = True
            source = "local_profile"
            reason = "MCP tool is locally audited read-only"
        elif server_config.policy == "service_hints" and hints.read_only is True:
            source = "service_hint"
            if hints.destructive is not True:
                auto_read = True
                reason = "MCP service declares the tool read-only"
            else:
                reason = "MCP service declares conflicting destructive annotations"

        if auto_read:
            return MCPPolicyDecision("allow", reason, assessment_source=source)
        if mode is PermissionMode.DONT_ASK:
            return MCPPolicyDecision(
                "deny",
                "dontAsk denies MCP tool that would require confirmation",
                assessment_source=source,
            )
        return MCPPolicyDecision(
            "ask",
            reason,
            persistence_allowed=True,
            assessment_source=source,
        )
