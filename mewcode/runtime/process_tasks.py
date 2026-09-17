"""Session-owned and detached shell process lifecycle management."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from mewcode.sandbox import (
    ProcessExecutor,
    SandboxPolicy,
    close_process_tree_handle,
    terminate_process_tree,
)

ActivityCallback = Callable[[str], Awaitable[None] | None]


class ProcessStartOutcomeUnknownError(RuntimeError):
    """A launch deadline expired after the OS start request began."""


class ProcessTaskStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class ManagedProcessTask:
    id: str
    name: str
    command: str
    status: ProcessTaskStatus = ProcessTaskStatus.RUNNING
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    last_activity_at: datetime = field(
        default_factory=lambda: datetime.now(UTC)
    )
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    _process: asyncio.subprocess.Process | None = field(
        default=None, repr=False, compare=False
    )
    _process_tree_handle: int | None = field(
        default=None, repr=False, compare=False
    )
    _watcher: asyncio.Task[None] | None = field(
        default=None, repr=False, compare=False
    )
    _cancel_requested: bool = field(default=False, repr=False, compare=False)


class ProcessTaskManager:
    """Own managed user processes for this MewCode session only."""

    def __init__(
        self,
        executor: ProcessExecutor,
        *,
        start_timeout: float = 10.0,
        detached_start_timeout: float = 30.0,
        cancel_grace: float = 3.0,
        cleanup_timeout: float = 5.0,
        max_output_bytes: int = 64 * 1024,
    ) -> None:
        self._executor = executor
        self.start_timeout = start_timeout
        self.detached_start_timeout = detached_start_timeout
        self.cancel_grace = cancel_grace
        self.cleanup_timeout = cleanup_timeout
        self.max_output_bytes = max(1024, max_output_bytes)
        self._tasks: dict[str, ManagedProcessTask] = {}
        self._closing = False

    @property
    def active_tasks(self) -> list[ManagedProcessTask]:
        return [
            task
            for task in self._tasks.values()
            if task.status is ProcessTaskStatus.RUNNING
        ]

    def get(self, task_id: str) -> ManagedProcessTask | None:
        return self._tasks.get(task_id)

    async def start_managed(
        self,
        argv: Sequence[str],
        *,
        command: str,
        name: str,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
        activity_callback: ActivityCallback | None = None,
    ) -> ManagedProcessTask:
        if self._closing:
            raise RuntimeError("managed process supervisor is shutting down")
        start = getattr(self._executor, "start", None)
        if not callable(start):
            raise TypeError("process executor does not support background tasks")
        try:
            spawned = await asyncio.wait_for(
                start(argv, policy=policy, cwd=cwd, env=env),
                timeout=self.start_timeout,
            )
        except TimeoutError as exc:
            raise ProcessStartOutcomeUnknownError(
                "managed process start timed out; launch outcome is unknown"
            ) from exc
        record = ManagedProcessTask(
            id=uuid.uuid4().hex[:12],
            name=name,
            command=command,
            _process=spawned.process,
            _process_tree_handle=spawned.process_tree_handle,
        )
        self._tasks[record.id] = record
        record._watcher = asyncio.create_task(
            self._watch(record, activity_callback),
            name=f"mewcode:process:{record.id}",
        )
        return record

    async def start_detached(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
    ) -> None:
        if self._closing:
            raise RuntimeError("managed process supervisor is shutting down")
        start = getattr(self._executor, "start_detached", None)
        if not callable(start):
            raise TypeError("process executor does not support detached tasks")
        try:
            await asyncio.wait_for(
                start(argv, policy=policy, cwd=cwd, env=env),
                timeout=self.detached_start_timeout,
            )
        except TimeoutError as exc:
            raise ProcessStartOutcomeUnknownError(
                "detached process start timed out; launch outcome is unknown"
            ) from exc

    async def _watch(
        self,
        record: ManagedProcessTask,
        activity_callback: ActivityCallback | None,
    ) -> None:
        process = record._process
        assert process is not None
        stdout_task = asyncio.create_task(
            self._read_stream(record, process.stdout, "stdout", activity_callback)
        )
        stderr_task = asyncio.create_task(
            self._read_stream(record, process.stderr, "stderr", activity_callback)
        )
        try:
            record.returncode = await process.wait()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            if record._cancel_requested:
                record.status = ProcessTaskStatus.CANCELLED
            elif record.returncode == 0:
                record.status = ProcessTaskStatus.COMPLETED
            else:
                record.status = ProcessTaskStatus.FAILED
        except asyncio.CancelledError:
            if record._cancel_requested:
                record.status = ProcessTaskStatus.CANCELLED
            raise
        except Exception:
            record.status = ProcessTaskStatus.FAILED
        finally:
            for reader in (stdout_task, stderr_task):
                if not reader.done():
                    reader.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            close_process_tree_handle(record._process_tree_handle)
            record._process_tree_handle = None
            record.finished_at = datetime.now(UTC)

    async def _read_stream(
        self,
        record: ManagedProcessTask,
        stream: asyncio.StreamReader | None,
        target: str,
        activity_callback: ActivityCallback | None,
    ) -> None:
        if stream is None:
            return
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            record.last_activity_at = datetime.now(UTC)
            text = chunk.decode(errors="replace")
            current = getattr(record, target) + text
            encoded = current.encode(errors="replace")[-self.max_output_bytes :]
            setattr(record, target, encoded.decode(errors="replace"))
            if activity_callback is not None:
                reported = activity_callback(text.rstrip())
                if isinstance(reported, Awaitable):
                    await reported

    async def cancel(self, task_id: str) -> bool:
        record = self._tasks.get(task_id)
        if record is None or record.status is not ProcessTaskStatus.RUNNING:
            return False
        process = record._process
        if process is None or process.returncode is not None:
            return False
        record._cancel_requested = True
        self._request_graceful_stop(process)
        try:
            await asyncio.wait_for(process.wait(), timeout=self.cancel_grace)
        except TimeoutError:
            await terminate_process_tree(
                process,
                process_tree_handle=record._process_tree_handle,
                wait_timeout=self.cleanup_timeout,
            )
        watcher = record._watcher
        if watcher is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.shield(watcher), timeout=self.cleanup_timeout
                )
        return True

    @staticmethod
    def _request_graceful_stop(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            if os.name == "nt":
                process.terminate()
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            with contextlib.suppress(ProcessLookupError):
                process.terminate()

    async def shutdown(self) -> list[ManagedProcessTask]:
        self._closing = True
        active = list(self.active_tasks)
        if not active:
            return []
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    *(self.cancel(task.id) for task in active),
                    return_exceptions=True,
                ),
                timeout=self.cleanup_timeout + self.cancel_grace,
            )
        except TimeoutError:
            pass
        return self.active_tasks
