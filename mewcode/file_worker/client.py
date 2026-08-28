from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from mewcode.permissions.protected import is_exact_project_hook_config_path
from mewcode.sandbox.backend import SandboxBackend
from mewcode.sandbox.policy import SandboxMode, SandboxPolicy
from mewcode.tools.base import ToolExecutionContext, ToolResult

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
DEFAULT_MAX_MESSAGE_BYTES = 8 * 1024 * 1024
FILE_TOOLS = frozenset({"ReadFile", "WriteFile", "EditFile", "Glob", "Grep"})
READ_TOOLS = frozenset({"ReadFile", "Glob", "Grep"})


class FileWorkerError(RuntimeError):
    pass


class FileWorkerProtocolError(FileWorkerError):
    pass


class FileWorkerRemoteError(FileWorkerProtocolError):
    pass


class FileWorkerCrashedError(FileWorkerError):
    pass


class FileWorkerOutcomeUnknownError(FileWorkerError):
    pass


@dataclass(frozen=True)
class _HistoryConfig:
    workspace_root: str
    session_id: str
    storage_root: str


@dataclass(frozen=True)
class _Boundary:
    cwd: str
    mode: str
    workspace_roots: tuple[str, ...]
    writable_roots: tuple[str, ...]
    protected_paths: tuple[str, ...]
    protected_directories: tuple[str, ...]
    deny_read: tuple[str, ...]
    session_tmp: str
    history: _HistoryConfig | None
    network_access: bool = False
    additional_writable_paths: tuple[str, ...] = ()

    @classmethod
    def from_context(
        cls,
        context: ToolExecutionContext,
        history: _HistoryConfig | None,
    ) -> _Boundary:
        if context.sandbox_policy is None:
            raise FileWorkerProtocolError("file worker requires a sandbox policy")
        policy = context.sandbox_policy
        cwd = str(Path(context.working_directory).expanduser().resolve(strict=False))
        if history is not None:
            history = replace(history, workspace_root=cwd)
        return cls(
            cwd=cwd,
            mode=policy.mode.value,
            workspace_roots=tuple(str(path) for path in policy.workspace_roots),
            writable_roots=tuple(str(path) for path in policy.writable_roots),
            protected_paths=tuple(str(path) for path in policy.protected_paths),
            protected_directories=tuple(
                str(path) for path in policy.protected_directories
            ),
            deny_read=tuple(str(path) for path in policy.deny_read),
            session_tmp=str(policy.session_tmp),
            history=history,
            network_access=policy.network_access,
            additional_writable_paths=tuple(
                str(path) for path in policy.additional_writable_paths
            ),
        )

    def to_json(self) -> str:
        history = None
        if self.history is not None:
            history = {
                "workspace_root": self.history.workspace_root,
                "session_id": self.history.session_id,
                "storage_root": self.history.storage_root,
            }
        return json.dumps(
            {
                "cwd": self.cwd,
                "mode": self.mode,
                "workspace_roots": self.workspace_roots,
                "writable_roots": self.writable_roots,
                "protected_paths": self.protected_paths,
                "protected_directories": self.protected_directories,
                "deny_read": self.deny_read,
                "session_tmp": self.session_tmp,
                "history": history,
                "network_access": self.network_access,
                "additional_writable_paths": self.additional_writable_paths,
            },
            separators=(",", ":"),
        )


class FileWorkerClient:
    """Multiplexed JSON-RPC client for one sandboxed, long-lived file process."""

    def __init__(
        self,
        backend: SandboxBackend,
        *,
        request_timeout: float = 30.0,
        startup_timeout: float = 5.0,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        self.backend = backend
        self.request_timeout = request_timeout
        self.startup_timeout = startup_timeout
        self.max_message_bytes = max_message_bytes
        self.start_count = 0
        self._process: asyncio.subprocess.Process | None = None
        self._boundary: _Boundary | None = None
        self._history: _HistoryConfig | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 1
        self._lifecycle_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._boundary_condition = asyncio.Condition()
        self._active_requests = 0
        self._switching_boundary = False

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def configure_history(
        self,
        *,
        workspace_root: str | Path,
        session_id: str,
        storage_root: str | Path,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session_id):
            raise ValueError("invalid file history session id")
        self._history = _HistoryConfig(
            workspace_root=str(Path(workspace_root).resolve(strict=False)),
            session_id=session_id,
            storage_root=str(Path(storage_root).resolve(strict=False)),
        )

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolResult:
        if tool_name not in FILE_TOOLS:
            raise FileWorkerProtocolError(f"unsupported tool: {tool_name}")
        attempts = 2 if tool_name in READ_TOOLS else 1
        for attempt in range(attempts):
            try:
                result = await self.request(
                    "file.execute",
                    {"tool": tool_name, "arguments": arguments},
                    context,
                )
                if not isinstance(result, dict):
                    raise FileWorkerProtocolError("worker returned a non-object result")
                output = result.get("output")
                is_error = result.get("is_error")
                if not isinstance(output, str) or not isinstance(is_error, bool):
                    raise FileWorkerProtocolError("worker returned an invalid tool result")
                return ToolResult(output=output, is_error=is_error)
            except FileWorkerCrashedError as exc:
                if tool_name not in READ_TOOLS:
                    raise FileWorkerOutcomeUnknownError(
                        "file worker stopped during a write; the operation may have completed"
                    ) from exc
                if attempt + 1 >= attempts:
                    raise
                await self._stop_after_requests()
            except asyncio.TimeoutError as exc:
                if tool_name not in READ_TOOLS:
                    raise FileWorkerOutcomeUnknownError(
                        "file worker timed out during a write; the operation may have completed"
                    ) from exc
                raise
            except FileWorkerRemoteError as exc:
                return ToolResult(output=f"Error: {exc}", is_error=True)
        raise AssertionError("unreachable")

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        context: ToolExecutionContext,
    ) -> Any:
        boundary = _Boundary.from_context(context, self._history)
        await self._acquire_boundary(boundary)
        try:
            request_id = self._next_id
            self._next_id += 1
            message = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
            payload = self._encode(message)
            loop = asyncio.get_running_loop()
            future: asyncio.Future[Any] = loop.create_future()
            self._pending[request_id] = future
            try:
                await self._send(payload)
                return await asyncio.wait_for(future, timeout=self.request_timeout)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                self._pending.pop(request_id, None)
                with contextlib.suppress(Exception):
                    await self._send(
                        self._encode(
                            {
                                "jsonrpc": "2.0",
                                "method": "$/cancelRequest",
                                "params": {"id": request_id},
                            }
                        )
                    )
                raise
            finally:
                self._pending.pop(request_id, None)
        finally:
            await self._release_boundary()

    async def rebind(self, context: ToolExecutionContext) -> None:
        """Eagerly invalidate the current process after an execution-boundary change."""
        del context
        await self._stop_after_requests()

    async def close(self) -> None:
        await self._stop_after_requests()

    def terminate_nowait(self) -> None:
        """Best-effort emergency cleanup when the owning event loop has exited."""
        process = self._process
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()

    async def _acquire_boundary(self, boundary: _Boundary) -> None:
        should_start = False
        async with self._boundary_condition:
            while self._switching_boundary or (
                self._active_requests > 0
                and (self._boundary != boundary or not self.is_running)
            ):
                await self._boundary_condition.wait()
            if self._active_requests == 0 and (
                self._boundary != boundary or not self.is_running
            ):
                self._switching_boundary = True
                should_start = True
            else:
                self._active_requests += 1
                return
        if should_start:
            error: BaseException | None = None
            try:
                await self._ensure_started(boundary)
            except BaseException as exc:
                error = exc
            async with self._boundary_condition:
                self._switching_boundary = False
                if error is None:
                    self._active_requests += 1
                self._boundary_condition.notify_all()
            if error is not None:
                raise error

    async def _release_boundary(self) -> None:
        async with self._boundary_condition:
            self._active_requests -= 1
            if self._active_requests < 0:
                self._active_requests = 0
                raise RuntimeError("file worker boundary lease underflow")
            if self._active_requests == 0:
                self._boundary_condition.notify_all()

    async def _stop_after_requests(self) -> None:
        async with self._boundary_condition:
            while self._switching_boundary or self._active_requests > 0:
                await self._boundary_condition.wait()
            self._switching_boundary = True
        try:
            await self._discard_process()
        finally:
            async with self._boundary_condition:
                self._switching_boundary = False
                self._boundary_condition.notify_all()

    async def _ensure_started(self, boundary: _Boundary) -> None:
        async with self._lifecycle_lock:
            if self.is_running and self._boundary == boundary:
                return
            await self._stop_locked()
            await self._start_locked(boundary)

    async def _start_locked(self, boundary: _Boundary) -> None:
        policy = self._policy_from_boundary(boundary)
        launch_policy = self._worker_launch_policy(policy)
        self._prepare_additional_write_paths(launch_policy)
        argv = (
            sys.executable,
            "-m",
            "mewcode.file_worker.server",
            "--boundary-json",
            boundary.to_json(),
            "--max-message-bytes",
            str(self.max_message_bytes),
        )
        command = self.backend.build_command(
            argv, policy=launch_policy, cwd=boundary.cwd
        )
        self._process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=boundary.cwd,
            env=self._worker_environment(boundary),
        )
        self._boundary = boundary
        self.start_count += 1
        self._reader_task = asyncio.create_task(self._read_responses())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            result = await asyncio.wait_for(
                self._request_started("worker.ping", {}),
                timeout=self.startup_timeout,
            )
        except Exception:
            await self._stop_locked()
            raise
        if result != {"protocol_version": PROTOCOL_VERSION}:
            await self._stop_locked()
            raise FileWorkerProtocolError("file worker protocol version mismatch")

    async def _request_started(self, method: str, params: dict[str, Any]) -> Any:
        request_id = self._next_id
        self._next_id += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._send(
                self._encode(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    }
                )
            )
            return await future
        finally:
            self._pending.pop(request_id, None)

    async def _send(self, payload: bytes) -> None:
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise FileWorkerCrashedError("file worker is not running")
        async with self._write_lock:
            try:
                process.stdin.write(payload)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionError) as exc:
                raise FileWorkerCrashedError("file worker connection closed") from exc

    def _encode(self, message: dict[str, Any]) -> bytes:
        try:
            payload = json.dumps(
                message, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError) as exc:
            raise FileWorkerProtocolError(f"message is not JSON serializable: {exc}") from exc
        if len(payload) > self.max_message_bytes:
            raise FileWorkerProtocolError(
                f"message exceeds {self.max_message_bytes} byte limit"
            )
        return payload

    async def _read_responses(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    raise FileWorkerCrashedError("file worker exited")
                if len(line) > self.max_message_bytes:
                    raise FileWorkerProtocolError("worker response exceeds message limit")
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise FileWorkerProtocolError("worker returned invalid JSON") from exc
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise FileWorkerProtocolError("worker returned an invalid JSON-RPC frame")
                request_id = message.get("id")
                if not isinstance(request_id, int):
                    raise FileWorkerProtocolError("worker response has an invalid id")
                future = self._pending.get(request_id)
                if future is None or future.done():
                    continue
                if "error" in message:
                    error = message["error"]
                    detail = error.get("message", "unknown error") if isinstance(error, dict) else "unknown error"
                    future.set_exception(FileWorkerRemoteError(str(detail)))
                elif "result" in message:
                    future.set_result(message["result"])
                else:
                    future.set_exception(
                        FileWorkerProtocolError("worker response has no result or error")
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = exc if isinstance(exc, FileWorkerError) else FileWorkerCrashedError(str(exc))
            for future in list(self._pending.values()):
                if not future.done():
                    future.set_exception(error)

    async def _drain_stderr(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        while True:
            line = await process.stderr.readline()
            if not line:
                return
            log.warning("file worker: %s", line.decode(errors="replace").rstrip())

    async def _discard_process(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        process = self._process
        reader = self._reader_task
        stderr = self._stderr_task
        self._process = None
        self._reader_task = None
        self._stderr_task = None
        self._boundary = None
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        current = asyncio.current_task()
        for task in (reader, stderr):
            if task is not None and task is not current:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        error = FileWorkerCrashedError("file worker stopped")
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    @staticmethod
    def _policy_from_boundary(boundary: _Boundary) -> SandboxPolicy:
        session_tmp = Path(boundary.session_tmp)
        writable = tuple(Path(path) for path in boundary.writable_roots)
        if boundary.additional_writable_paths:
            additional = tuple(Path(path) for path in boundary.additional_writable_paths)
        elif boundary.mode == SandboxMode.READ_ONLY.value:
            additional = tuple(path for path in writable if path != session_tmp)
        else:
            standard = {session_tmp, *(Path(path) for path in boundary.workspace_roots)}
            additional = tuple(path for path in writable if path not in standard)
        return SandboxPolicy(
            workspace_roots=tuple(Path(path) for path in boundary.workspace_roots),
            session_tmp=session_tmp,
            protected_paths=tuple(Path(path) for path in boundary.protected_paths),
            protected_directories=tuple(
                Path(path) for path in boundary.protected_directories
            ),
            deny_read=tuple(Path(path) for path in boundary.deny_read),
            additional_writable_paths=additional,
            network_access=boundary.network_access,
            mode=SandboxMode(boundary.mode),
        )

    @staticmethod
    def _worker_environment(boundary: _Boundary) -> dict[str, str]:
        """Do not copy provider keys, credentials, or other Agent secrets."""
        return {
            "HOME": boundary.session_tmp,
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "PATH": os.defpath,
            "PYTHONIOENCODING": "utf-8",
            "TMPDIR": boundary.session_tmp,
            "TMP": boundary.session_tmp,
            "TEMP": boundary.session_tmp,
        }

    def _worker_launch_policy(self, policy: SandboxPolicy) -> SandboxPolicy:
        return policy

    @staticmethod
    def _prepare_additional_write_paths(policy: SandboxPolicy) -> None:
        for path in policy.additional_writable_paths:
            if path.is_symlink():
                raise FileWorkerProtocolError(
                    f"authorized write path may not be a symlink: {path}"
                )
            if path.exists():
                continue
            is_hook_config = any(
                is_exact_project_hook_config_path(root, path)
                for root in policy.workspace_roots
            )
            if is_hook_config:
                # The parent tree is itself protected by the sandbox.  Create
                # only the approved leaf's directory scaffolding before the
                # final bind; sibling files remain protected in the worker.
                for parent in (path.parent.parent, path.parent):
                    if parent.exists():
                        if parent.is_symlink() or not parent.is_dir():
                            raise FileWorkerProtocolError(
                                f"authorized write parent is not a directory: {parent}"
                            )
                        continue
                    parent.mkdir()
                path.touch(exist_ok=False)
                continue
            if not path.parent.is_dir():
                raise FileWorkerProtocolError(
                    f"authorized write parent does not exist: {path.parent}"
                )
            path.touch(exist_ok=False)
