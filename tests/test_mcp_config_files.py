from __future__ import annotations

from pathlib import Path

import pytest

from mewcode.config import ConfigError, load_config
from mewcode.project_trust import ProjectTrustStore
from mewcode.permissions.mcp_policy import MCPToolOverride


def _write_user_config(home: Path, *, mcp: str = "", split_config) -> Path:
    path = home / ".mewcode" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    split_config(
        path,
        "providers:\n"
        "  - name: test\n"
        "    protocol: openai\n"
        "    base_url: https://api.example.invalid\n"
        "    model: test\n"
        + mcp,
        encoding="utf-8",
    )
    return path


def _write_mcp(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _trust_project(tmp_path: Path, project: Path) -> ProjectTrustStore:
    store = ProjectTrustStore(tmp_path / "trusted-projects.json")
    store.trust(project)
    return store


def _server_block(command: str, *, policy: str = "cautious") -> str:
    return (
        "    filesystem:\n"
        f"      command: {command}\n"
        "      args: ['--stdio']\n"
        "      authorization:\n"
        f"        policy: {policy}\n"
        "        tools:\n"
        "          read_file: allow\n"
        "          write_file: ask\n"
    )


def test_flat_mcp_yaml_populates_runtime_and_canonicalizes_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(home, split_config=split_config)
    _write_mcp(
        home / ".mewcode" / "mcp.yaml",
        "version: 1\n"
        "default_policy: balanced\n"
        "servers:\n"
        "  filesystem:\n"
        "    command: filesystem-mcp\n"
        "    args: ['--stdio']\n"
        "    authorization:\n"
        "      tools:\n"
        "        read_file: auto\n"
        "        write_file: prompt\n",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    config = load_config(
        project_root=project,
        trust_store=_trust_project(tmp_path, project),
    )

    assert [server.name for server in config.mcp_servers] == ["filesystem"]
    assert config.mcp_servers[0].command == "filesystem-mcp"
    assert config.mcp_policy.default_policy == "balanced"
    assert config.mcp_policy.servers["filesystem"].tools == {
        "read_file": MCPToolOverride("allow"),
        "write_file": MCPToolOverride("ask"),
    }


def test_mcp_layers_load_user_then_project_shared_then_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(home, split_config=split_config)
    _write_mcp(
        home / ".mewcode" / "mcp.yaml",
        "version: 1\n"
        "servers:\n"
        "  user_server:\n"
        "    command: user-mcp\n",
    )
    _write_mcp(
        project / ".mewcode" / "mcp.yaml",
        "version: 1\n"
        "servers:\n"
        "  project_server:\n"
        "    command: project-mcp\n"
        "  user_server:\n"
        "    authorization:\n"
        "      policy: balanced\n",
    )
    _write_mcp(
        project / ".mewcode" / "mcp.local.yaml",
        "version: 1\n"
        "servers:\n"
        "  user_server:\n"
        "    authorization:\n"
        "      tools:\n"
        "        read_file: deny\n",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    config = load_config(
        project_root=project,
        trust_store=_trust_project(tmp_path, project),
    )

    assert [server.name for server in config.mcp_servers] == [
        "user_server",
        "project_server",
    ]
    user_policy = config.mcp_policy.servers["user_server"]
    assert user_policy.policy == "balanced"
    assert user_policy.tools["read_file"] == MCPToolOverride("deny")


def test_project_mcp_yaml_cannot_replace_user_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(home, split_config=split_config)
    _write_mcp(
        home / ".mewcode" / "mcp.yaml",
        "version: 1\nservers:\n  shared:\n    command: user-mcp\n",
    )
    _write_mcp(
        project / ".mewcode" / "mcp.yaml",
        "version: 1\nservers:\n  shared:\n    command: project-mcp\n",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    with pytest.raises(ConfigError, match="cannot override a user MCP connection"):
        load_config(
            project_root=project,
            trust_store=_trust_project(tmp_path, project),
        )


def test_project_local_mcp_yaml_overrides_project_shared_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(home, split_config=split_config)
    _write_mcp(
        project / ".mewcode" / "mcp.yaml",
        "version: 1\nservers:\n  shared:\n    command: project-mcp\n",
    )
    _write_mcp(
        project / ".mewcode" / "mcp.local.yaml",
        "version: 1\nservers:\n  shared:\n    command: local-mcp\n",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    config = load_config(
        project_root=project,
        trust_store=_trust_project(tmp_path, project),
    )

    assert [server.name for server in config.mcp_servers] == ["shared"]
    assert config.mcp_servers[0].command == "local-mcp"


def test_new_mcp_file_takes_precedence_over_legacy_mcp_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(
        home,
        mcp=("mcp:\n  servers:\n    filesystem:\n      command: legacy-mcp\n"),
        split_config=split_config,
    )
    _write_mcp(
        home / ".mewcode" / "mcp.yaml",
        "version: 1\nservers:\n  filesystem:\n    command: new-mcp\n",
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    config = load_config(project_root=project)

    assert [server.command for server in config.mcp_servers] == ["new-mcp"]


def test_legacy_mcp_block_remains_compatible_without_new_mcp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, split_config
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    _write_user_config(
        home,
        mcp=("mcp:\n  servers:\n    filesystem:\n      command: legacy-mcp\n"),
        split_config=split_config,
    )
    monkeypatch.setattr("mewcode.config.Path.home", lambda: home)

    config = load_config(project_root=project)

    assert [server.command for server in config.mcp_servers] == ["legacy-mcp"]


@pytest.mark.parametrize(
    "content",
    [
        "version: 1\ntrusted: true\nservers: {}\n",
        "version: 1\nservers:\n  service:\n    command: x\n    authorization:\n      trusted: true\n",
        "version: 1\nmcp:\n  servers: {}\n",
    ],
)
def test_new_mcp_schema_rejects_trusted_and_nested_legacy_wrapper(
    tmp_path: Path, content: str
) -> None:
    from mewcode.mcp.config_loader import load_mcp_config

    path = _write_mcp(tmp_path / "mcp.yaml", content)

    with pytest.raises(ConfigError):
        load_mcp_config(path)


def test_new_mcp_schema_does_not_rewrite_legacy_files(tmp_path: Path) -> None:
    from mewcode.mcp.config_loader import load_mcp_config

    path = _write_mcp(
        tmp_path / "mcp.yaml",
        "version: 1\nservers:\n  service:\n    command: x\n",
    )
    before = path.read_bytes()

    load_mcp_config(path)

    assert path.read_bytes() == before
