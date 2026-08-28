from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from mewcode.permissions import PermissionMode
from mewcode.permissions import (
    DangerousCommandDetector,
    PathSandbox,
    PermissionChecker,
    RuleEngine,
)
from mewcode.file_worker import (
    FileWorkerClient,
    FileWorkerOutcomeUnknownError,
    FileWorkerProtocolError,
    RemoteFileHistory,
)
from mewcode.file_worker.client import _Boundary
from mewcode.filehistory import FileHistory
from mewcode.sandbox import (
    BackendAvailability,
    SandboxBackend,
    SandboxConfig,
    SandboxManager,
    SandboxUnavailableError,
    SandboxMode,
    SandboxPolicy,
)
from mewcode.tools import create_default_registry
from mewcode.tools.base import ToolExecutionContext
from mewcode.tools.edit_file import Params as EditParams
from mewcode.tools.glob import Params as GlobParams
from mewcode.tools.grep import Params as GrepParams
from mewcode.tools.read_file import Params as ReadParams
from mewcode.tools.write_file import Params as WriteParams


class PassthroughBackend(SandboxBackend):
    name = "test"

    def probe(self) -> BackendAvailability:
        return BackendAvailability(True, "test backend")

    def build_command(self, argv, *, policy, cwd):
        return tuple(argv)


@pytest.fixture
def sandbox_manager(tmp_path: Path):
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True),
        backend=PassthroughBackend(),
    )
    manager.initialize()
    try:
        yield manager
    finally:
        manager.close()


def _context(manager: SandboxManager, root: Path) -> ToolExecutionContext:
    return ToolExecutionContext(
        working_directory=str(root),
        sandbox_policy=manager.policy_for("default", workspace_root=root),
    )


@pytest.mark.asyncio
async def test_registry_routes_all_file_tools_through_one_long_lived_worker(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    worker = FileWorkerClient(sandbox_manager.backend)
    registry = create_default_registry(file_worker=worker)
    context = _context(sandbox_manager, tmp_path)
    try:
        write = await registry.get("WriteFile").execute_authorized(  # type: ignore[union-attr]
            WriteParams(file_path="notes.txt", content="alpha\nbeta\n"), context
        )
        read = await registry.get("ReadFile").execute_authorized(  # type: ignore[union-attr]
            ReadParams(file_path="notes.txt"), context
        )
        edit = await registry.get("EditFile").execute_authorized(  # type: ignore[union-attr]
            EditParams(file_path="notes.txt", old_string="beta", new_string="gamma"),
            context,
        )
        glob = await registry.get("Glob").execute_authorized(  # type: ignore[union-attr]
            GlobParams(pattern="*.txt"), context
        )
        grep = await registry.get("Grep").execute_authorized(  # type: ignore[union-attr]
            GrepParams(pattern="gamma", include="*.txt"), context
        )

        assert not write.is_error
        assert "alpha" in read.output
        assert not edit.is_error
        assert glob.output == "notes.txt"
        assert "notes.txt:2:gamma" in grep.output
        assert worker.start_count == 1
        assert worker.is_running
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_worker_restarts_when_execution_boundary_changes(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "same.txt").write_text("first", encoding="utf-8")
    (second / "same.txt").write_text("second", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    try:
        one = await worker.execute(
            "ReadFile",
            ReadParams(file_path="same.txt").model_dump(),
            _context(sandbox_manager, first),
        )
        pid_one = worker.pid
        two = await worker.execute(
            "ReadFile",
            ReadParams(file_path="same.txt").model_dump(),
            _context(sandbox_manager, second),
        )

        assert "first" in one.output
        assert "second" in two.output
        assert worker.start_count == 2
        assert worker.pid != pid_one
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_worker_validates_paths_even_if_called_without_permission_checker(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    outside = tmp_path.parent / "outside-worker-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    try:
        result = await worker.execute(
            "ReadFile",
            {"file_path": str(outside)},
            _context(sandbox_manager, tmp_path),
        )
        assert result.is_error
        assert "outside the worker boundary" in result.output
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_worker_rejects_unknown_methods_and_oversized_messages(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    worker = FileWorkerClient(sandbox_manager.backend, max_message_bytes=256)
    context = _context(sandbox_manager, tmp_path)
    try:
        with pytest.raises(FileWorkerProtocolError, match="unsupported tool"):
            await worker.execute("NotAFileTool", {}, context)
        with pytest.raises(FileWorkerProtocolError, match="message exceeds"):
            await worker.execute(
                "WriteFile",
                {"file_path": "large.txt", "content": "x" * 1024},
                context,
            )
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_cancelled_request_does_not_leave_rpc_connection_stuck(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    (tmp_path / "ok.txt").write_text("ok", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    context = _context(sandbox_manager, tmp_path)
    try:
        task = asyncio.create_task(worker.request("test.sleep", {"seconds": 30}, context))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        result = await worker.execute("ReadFile", {"file_path": "ok.txt"}, context)
        assert not result.is_error
        assert "ok" in result.output
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_file_history_runs_in_worker_and_survives_boundary_restart(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    target = tmp_path / "tracked.txt"
    target.write_text("before", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    history = RemoteFileHistory(worker)
    context = _context(sandbox_manager, tmp_path)
    history.configure(
        workspace_root=tmp_path,
        session_id="session-1",
        storage_root=sandbox_manager.session_tmp,
    )
    try:
        await worker.execute("ReadFile", {"file_path": "tracked.txt"}, context)
        await worker.execute(
            "WriteFile", {"file_path": "tracked.txt", "content": "after"}, context
        )
        await history.make_snapshot(2, "changed file", context)

        await worker.rebind(_context(sandbox_manager, tmp_path))
        snapshots = await history.get_snapshots(context)
        changed = await history.rewind(0, context)

        assert len(snapshots) == 1
        assert snapshots[0].user_text == "changed file"
        assert changed == [str(target)]
        assert target.read_text(encoding="utf-8") == "before"
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_real_bubblewrap_worker_can_write_workspace_but_not_outside(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True, network_access=False),
    )
    try:
        try:
            manager.initialize()
        except SandboxUnavailableError as exc:
            pytest.skip(str(exc))
        worker = FileWorkerClient(manager.backend)
        context = _context(manager, tmp_path)
        try:
            written = await worker.execute(
                "WriteFile",
                {"file_path": "inside.txt", "content": "sandboxed"},
                context,
            )
            outside = await worker.execute(
                "WriteFile",
                {
                    "file_path": str(tmp_path.parent / "outside.txt"),
                    "content": "escape",
                },
                context,
            )

            assert not written.is_error
            assert (tmp_path / "inside.txt").read_text(encoding="utf-8") == "sandboxed"
            assert outside.is_error
            assert not (tmp_path.parent / "outside.txt").exists()
        finally:
            await worker.close()
    finally:
        manager.close()


@pytest.mark.asyncio
async def test_worker_does_not_inherit_agent_secrets(
    tmp_path: Path,
    sandbox_manager: SandboxManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEWCODE_TEST_SECRET", "must-not-cross-worker-boundary")
    (tmp_path / "file.txt").write_text("ok", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    try:
        await worker.execute(
            "ReadFile", {"file_path": "file.txt"}, _context(sandbox_manager, tmp_path)
        )
        environ = Path(f"/proc/{worker.pid}/environ").read_bytes()
        assert b"MEWCODE_TEST_SECRET" not in environ
        assert b"must-not-cross-worker-boundary" not in environ
    finally:
        await worker.close()


def test_history_session_id_cannot_escape_dedicated_storage(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    worker = FileWorkerClient(sandbox_manager.backend)
    with pytest.raises(ValueError, match="session id"):
        worker.configure_history(
            workspace_root=tmp_path,
            session_id="../escape",
            storage_root=sandbox_manager.session_tmp,
        )


@pytest.mark.asyncio
async def test_write_timeout_reports_unknown_outcome(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    worker = FileWorkerClient(sandbox_manager.backend, request_timeout=0.01)
    context = _context(sandbox_manager, tmp_path)
    try:
        with pytest.raises(FileWorkerOutcomeUnknownError, match="may have completed"):
            await worker.execute(
                "WriteFile",
                {
                    "file_path": "large.txt",
                    "content": "x" * (4 * 1024 * 1024),
                },
                context,
            )
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_boundary_switch_waits_for_in_flight_requests(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    first = tmp_path / "first-concurrent"
    second = tmp_path / "second-concurrent"
    first.mkdir()
    second.mkdir()
    (second / "value.txt").write_text("second", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    try:
        in_flight = asyncio.create_task(
            worker.request("test.sleep", {"seconds": 0.1}, _context(sandbox_manager, first))
        )
        await asyncio.sleep(0.02)
        read = asyncio.create_task(
            worker.execute(
                "ReadFile",
                {"file_path": "value.txt"},
                _context(sandbox_manager, second),
            )
        )

        await in_flight
        result = await read
        assert not result.is_error
        assert "second" in result.output
        assert worker.start_count == 2
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_history_configuration_follows_worktree_boundary(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    worktree = tmp_path / "worktree-history"
    worktree.mkdir()
    (worktree / "tracked.txt").write_text("before", encoding="utf-8")
    worker = FileWorkerClient(sandbox_manager.backend)
    worker.configure_history(
        workspace_root=tmp_path,
        session_id="worktree-session",
        storage_root=sandbox_manager.session_tmp,
    )
    try:
        context = _context(sandbox_manager, worktree)
        await worker.execute("ReadFile", {"file_path": "tracked.txt"}, context)
        result = await worker.execute(
            "EditFile",
            {"file_path": "tracked.txt", "old_string": "before", "new_string": "after"},
            context,
        )
        assert not result.is_error
        assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "after"
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_full_access_file_worker_preserves_unrestricted_policy(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    class RecordingBubblewrap(PassthroughBackend):
        name = "bubblewrap"

        def __init__(self) -> None:
            self.policies = []

        def build_command(self, argv, *, policy, cwd):
            self.policies.append(policy)
            return tuple(argv)

    backend = RecordingBubblewrap()
    worker = FileWorkerClient(backend)
    policy = sandbox_manager.policy_for(
        PermissionMode.BYPASS, workspace_root=tmp_path
    )
    context = ToolExecutionContext(
        working_directory=str(tmp_path),
        sandbox_policy=policy,
    )
    (tmp_path / "value.txt").write_text("ok", encoding="utf-8")
    try:
        result = await worker.execute("ReadFile", {"file_path": "value.txt"}, context)
        assert not result.is_error
        assert backend.policies[0].mode is SandboxMode.FULL_ACCESS
        assert backend.policies[0].workspace_roots == (tmp_path.resolve(),)
        assert backend.policies[0].network_access is True
        assert backend.policies[0].protected_paths == ()
        assert backend.policies[0].protected_directories == ()
        assert backend.policies[0].deny_read == ()
    finally:
        await worker.close()


def test_file_worker_boundary_preserves_protected_directories(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    directories = (tmp_path / ".mewcode", tmp_path / ".mewcode" / "rules")
    policy = SandboxPolicy(
        workspace_roots=(tmp_path,),
        session_tmp=sandbox_manager.session_tmp,
        protected_directories=directories,
        network_access=True,
        mode=SandboxMode.FULL_ACCESS,
    )
    context = ToolExecutionContext(
        working_directory=str(tmp_path), sandbox_policy=policy
    )

    boundary = _Boundary.from_context(context, None)
    encoded = json.loads(boundary.to_json())
    assert encoded["protected_directories"] == [str(path) for path in directories]
    assert encoded["network_access"] is True

    restored = FileWorkerClient._policy_from_boundary(boundary)
    assert restored.protected_directories == directories
    assert restored.network_access is True


def test_file_worker_boundary_preserves_additional_writable_paths(
    tmp_path: Path, sandbox_manager: SandboxManager
) -> None:
    hook_config = tmp_path / ".mewcode" / "hooks" / "hooks.yaml"
    policy = SandboxPolicy(
        workspace_roots=(tmp_path,),
        session_tmp=sandbox_manager.session_tmp,
        protected_paths=(hook_config.parent,),
        protected_directories=(tmp_path / ".mewcode",),
        additional_writable_paths=(hook_config,),
        mode=SandboxMode.WORKSPACE_WRITE,
    )
    boundary = _Boundary.from_context(
        ToolExecutionContext(working_directory=str(tmp_path), sandbox_policy=policy),
        None,
    )

    encoded = json.loads(boundary.to_json())
    assert encoded["additional_writable_paths"] == [str(hook_config)]
    restored = FileWorkerClient._policy_from_boundary(boundary)
    assert restored.additional_writable_paths == (hook_config,)


@pytest.mark.asyncio
async def test_real_bubblewrap_worker_allows_only_approved_hook_config(
    tmp_path: Path,
) -> None:
    hooks = tmp_path / ".mewcode" / "hooks"
    hooks.mkdir(parents=True)
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True, network_access=False),
    )
    try:
        try:
            manager.initialize()
        except SandboxUnavailableError as exc:
            pytest.skip(str(exc))
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(),
            mode=PermissionMode.DEFAULT,
            shell_dialect="bash",
            sandbox_manager=manager,
        )
        hook_config = hooks / "hooks.yaml"
        decision = checker.check(
            create_default_registry().get("WriteFile"),  # type: ignore[arg-type]
            {"file_path": str(hook_config), "content": "version: 1\nhooks: []\n"},
        )
        assert decision.effect == "ask"
        assert decision.execution_context is not None

        worker = FileWorkerClient(manager.backend)
        try:
            allowed = await worker.execute(
                "WriteFile",
                {"file_path": str(hook_config), "content": "version: 1\nhooks: []\n"},
                decision.execution_context,
            )
            sibling = await worker.execute(
                "WriteFile",
                {"file_path": str(hooks / "sibling.yaml"), "content": "escape"},
                decision.execution_context,
            )
            rules = await worker.execute(
                "WriteFile",
                {
                    "file_path": str(tmp_path / ".mewcode" / "rules" / "x.rules"),
                    "content": "escape",
                },
                decision.execution_context,
            )
        finally:
            await worker.close()
    finally:
        manager.close()

    assert not allowed.is_error
    assert hook_config.read_text(encoding="utf-8") == "version: 1\nhooks: []\n"
    assert sibling.is_error
    assert rules.is_error
    assert not (hooks / "sibling.yaml").exists()


def test_file_history_rejects_backup_paths_outside_session_storage(
    tmp_path: Path,
) -> None:
    storage = tmp_path / "storage"
    session_dir = storage / "file-history" / "session"
    session_dir.mkdir(parents=True)
    outside = tmp_path / "outside-backup"
    outside.write_text("secret", encoding="utf-8")
    (session_dir / "state.json").write_text(
        json.dumps(
            {
                "tracked": {str(tmp_path / "target.txt"): 1},
                "snapshots": [
                    {
                        "message_index": 1,
                        "user_text": "tampered",
                        "timestamp": 1,
                        "backups": {
                            str(tmp_path / "target.txt"): {
                                "backup_path": str(outside),
                                "version": 1,
                                "timestamp": 1,
                            }
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    history = FileHistory(str(tmp_path), "session", storage_root=str(storage))
    assert history.has_snapshots() is False


@pytest.mark.asyncio
async def test_plan_mode_worker_can_write_only_the_authorized_plan_file(
    tmp_path: Path,
) -> None:
    plan = tmp_path / ".mewcode" / "plans" / "plan.md"
    plan.parent.mkdir(parents=True)
    manager = SandboxManager(
        tmp_path,
        SandboxConfig(enabled=True, required=True, network_access=False),
    )
    try:
        try:
            manager.initialize()
        except SandboxUnavailableError as exc:
            pytest.skip(str(exc))
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(),
            mode=PermissionMode.PLAN,
            shell_dialect="bash",
            sandbox_manager=manager,
        )
        checker.plan_file_path = str(plan)
        decision = checker.check(
            create_default_registry().get("WriteFile"),  # type: ignore[arg-type]
            {"file_path": str(plan), "content": "# Plan\n"},
        )
        assert decision.effect == "allow"
        assert decision.execution_context is not None

        worker = FileWorkerClient(manager.backend)
        try:
            result = await worker.execute(
                "WriteFile",
                {"file_path": str(plan), "content": "# Plan\n"},
                decision.execution_context,
            )
            assert not result.is_error
            assert plan.read_text(encoding="utf-8") == "# Plan\n"

            other = await worker.execute(
                "WriteFile",
                {
                    "file_path": str(plan.with_name("other.md")),
                    "content": "escape",
                },
                decision.execution_context,
            )
            assert other.is_error
            assert not plan.with_name("other.md").exists()
        finally:
            await worker.close()
    finally:
        manager.close()
