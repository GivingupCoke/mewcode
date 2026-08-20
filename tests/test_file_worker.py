from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mewcode.file_worker import (
    FileWorkerClient,
    FileWorkerProtocolError,
    RemoteFileHistory,
)
from mewcode.sandbox import (
    BackendAvailability,
    SandboxBackend,
    SandboxConfig,
    SandboxManager,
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
