from __future__ import annotations

from pathlib import Path
import platform
import shutil
import sys

import pytest

from mewcode.permissions import PermissionMode
from mewcode.permissions import (
    DangerousCommandDetector,
    PathAccessPolicy,
    PathSandbox,
    PermissionChecker,
    RuleEngine,
)
from mewcode.sandbox import (
    BackendAvailability,
    BubblewrapBackend,
    ProcessResult,
    SandboxBackend,
    SandboxConfig,
    SandboxManager,
    SandboxMode,
    SandboxUnavailableError,
)
from mewcode.tools.base import ToolExecutionContext
from mewcode.tools.bash import Bash, Params
from mewcode.tools import create_default_registry
from mewcode.config import load_config
from mewcode.validator import ConfigError, validate_config_structure


class StubBackend(SandboxBackend):
    name = "stub"

    def __init__(self, *, available: bool) -> None:
        self._available = available

    def probe(self) -> BackendAvailability:
        return BackendAvailability(
            available=self._available,
            reason="ready" if self._available else "not installed",
        )

    def build_command(self, argv, *, policy, cwd):
        return tuple(argv)


def test_required_sandbox_fails_closed_when_backend_is_unavailable(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=False),
    )

    with pytest.raises(SandboxUnavailableError, match="not installed"):
        manager.initialize()


def test_legacy_path_sandbox_name_is_only_a_compatibility_alias() -> None:
    assert PathSandbox is PathAccessPolicy


def test_default_registry_injects_the_shared_process_executor() -> None:
    executor = object()

    registry = create_default_registry(process_executor=executor)  # type: ignore[arg-type]

    bash = registry.get("Bash")
    assert isinstance(bash, Bash)
    assert bash.process_executor is executor


def test_optional_fallback_is_explicit_and_does_not_claim_enforcement(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=False),
        backend=StubBackend(available=False),
    )
    try:
        status = manager.initialize()

        assert status.enforced is False
        assert "not installed" in status.warning
        assert manager.session_tmp.is_dir()
    finally:
        manager.close()

    assert not manager.session_tmp.exists()


def test_permission_modes_map_to_distinct_runtime_boundaries(tmp_path: Path) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    try:
        manager.initialize()

        assert manager.policy_for(PermissionMode.PLAN).mode is SandboxMode.READ_ONLY
        assert (
            manager.policy_for(PermissionMode.DEFAULT).mode
            is SandboxMode.WORKSPACE_WRITE
        )
        assert (
            manager.policy_for(PermissionMode.DONT_ASK).mode
            is SandboxMode.WORKSPACE_WRITE
        )
        assert manager.policy_for(PermissionMode.BYPASS).mode is SandboxMode.FULL_ACCESS
    finally:
        manager.close()


def test_agent_boundary_changes_notify_long_lived_processes(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    from mewcode.agent import Agent

    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    manager.initialize()
    try:
        agent = object.__new__(Agent)
        agent.work_dir = str(tmp_path)
        agent.permission_mode = PermissionMode.DEFAULT
        agent.permission_checker = MagicMock(sandbox_manager=manager)
        agent.hook_engine = None
        agent.execution_boundary_changed = MagicMock()

        agent.set_permission_mode(PermissionMode.PLAN)
        new_root = tmp_path / "worktree"
        new_root.mkdir()
        agent.set_work_dir(str(new_root))

        assert agent.execution_boundary_changed.call_count == 2
        agent.execution_boundary_changed.assert_called_with(
            str(new_root.resolve()),
            PermissionMode.PLAN,
        )
    finally:
        manager.close()


def test_bubblewrap_policy_keeps_host_read_only_and_network_unshared(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    protected = workspace / ".mewcode" / "permissions.yaml"
    protected.parent.mkdir()
    protected.write_text("rules: []", encoding="utf-8")
    manager = SandboxManager(
        workspace,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    try:
        manager.initialize()
        policy = manager.policy_for(PermissionMode.DEFAULT)
        command = BubblewrapBackend("/usr/bin/bwrap").build_command(
            ("/bin/sh", "-lc", "python malicious.py"),
            policy=policy,
            cwd=workspace,
        )
    finally:
        manager.close()

    assert command[:2] == ("/usr/bin/bwrap", "--die-with-parent")
    assert "--unshare-net" in command
    assert ("--ro-bind", "/", "/") == tuple(command[command.index("--ro-bind") : command.index("--ro-bind") + 3])
    workspace_index = command.index(str(workspace))
    assert command[workspace_index - 1] == "--bind"
    protected_indexes = [i for i, value in enumerate(command) if value == str(protected)]
    assert any(command[i - 1] == "--ro-bind" for i in protected_indexes)
    assert command[-3:] == ("/bin/sh", "-lc", "python malicious.py")


@pytest.mark.asyncio
async def test_bash_routes_authorized_process_through_sandbox_executor(
    tmp_path: Path,
) -> None:
    calls: list[tuple[tuple[str, ...], object]] = []

    class RecordingExecutor:
        async def run(self, argv, *, policy, cwd, env, timeout):
            calls.append((tuple(argv), policy))
            return ProcessResult(stdout=b"sandboxed", stderr=b"", returncode=0)

    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    try:
        manager.initialize()
        policy = manager.policy_for(PermissionMode.DEFAULT)
        context = ToolExecutionContext.from_environment(
            {"PATH": ""},
            working_directory=str(tmp_path),
            sandbox_policy=policy,
        )
        result = await Bash(
            "bash", process_executor=RecordingExecutor()
        ).execute_authorized(Params(command="pwd"), context)
    finally:
        manager.close()

    assert result.is_error is False
    assert "sandboxed" in result.output
    assert calls and calls[0][1] is policy


def test_permission_decision_carries_runtime_policy_snapshot(tmp_path: Path) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    try:
        manager.initialize()
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(),
            mode=PermissionMode.PLAN,
            shell_dialect="bash",
            sandbox_manager=manager,
        )

        decision = checker.check(Bash("bash"), {"command": "pwd"})
    finally:
        manager.close()

    assert decision.effect == "allow"
    assert decision.execution_context is not None
    assert decision.execution_context.sandbox_policy is not None
    assert decision.execution_context.sandbox_policy.mode is SandboxMode.READ_ONLY
    environment = decision.execution_context.environment_dict()
    assert environment["TMPDIR"] == str(manager.session_tmp)
    assert environment["TEMP"] == str(manager.session_tmp)


def test_sandbox_config_is_validated_with_safe_defaults() -> None:
    raw = {
        "providers": [
            {
                "name": "test",
                "protocol": "openai",
                "base_url": "https://example.invalid",
                "model": "test",
            }
        ],
        "sandbox": {"required": True, "network_access": False},
    }

    validated = validate_config_structure(raw)

    assert validated["sandbox"] == {
        "enabled": True,
        "required": True,
        "network_access": False,
    }

    raw["sandbox"] = {"required": "yes"}
    with pytest.raises(ConfigError, match="sandbox.required"):
        validate_config_structure(raw)


def test_sandbox_config_is_loaded_into_app_config(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        "providers:\n"
        "  - name: test\n"
        "    protocol: openai\n"
        "    base_url: https://example.invalid\n"
        "    model: test\n"
        "sandbox:\n"
        "  enabled: true\n"
        "  required: true\n"
        "  network_access: false\n",
        encoding="utf-8",
    )

    config = load_config(config_file)

    assert config.sandbox == SandboxConfig(
        enabled=True,
        required=True,
        network_access=False,
    )


def test_full_access_policy_does_not_wrap_the_command(tmp_path: Path) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=StubBackend(available=True),
    )
    try:
        manager.initialize()
        policy = manager.policy_for(PermissionMode.BYPASS)
        command = BubblewrapBackend("/usr/bin/bwrap").build_command(
            ("python", "-V"), policy=policy, cwd=tmp_path
        )
    finally:
        manager.close()

    assert command == ("python", "-V")


@pytest.mark.asyncio
async def test_live_bubblewrap_blocks_permission_checker_bypass(tmp_path: Path) -> None:
    if platform.system() != "Linux" or shutil.which("bwrap") is None:
        pytest.skip("live bubblewrap integration requires Linux/WSL2 and bwrap")
    backend = BubblewrapBackend()
    availability = backend.probe()
    if not availability.available:
        pytest.skip(availability.reason)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    inside = workspace / "inside.txt"
    manager = SandboxManager(
        workspace,
        SandboxConfig(enabled=True, required=True),
        backend=backend,
    )
    try:
        manager.initialize()
        script = (
            "from pathlib import Path\n"
            f"Path({str(inside)!r}).write_text('inside')\n"
            "try:\n"
            f"    Path({str(outside)!r}).write_text('escape')\n"
            "except OSError:\n"
            "    print('outside-blocked')\n"
        )
        result = await manager.executor.run(
            (sys.executable, "-c", script),
            policy=manager.policy_for(PermissionMode.DEFAULT),
            cwd=workspace,
            env={"PATH": ""},
            timeout=10,
        )
    finally:
        manager.close()

    assert result.returncode == 0
    assert b"outside-blocked" in result.stdout
    assert inside.read_text(encoding="utf-8") == "inside"
    assert not outside.exists()
