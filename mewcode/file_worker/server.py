from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import re
import sys
from typing import Any

from mewcode.cache import FileCache
from mewcode.filehistory import FileHistory
from mewcode.permissions.protected import project_hook_config_path
from mewcode.tools.base import ToolExecutionContext, ToolResult
from mewcode.tools.edit_file import EditFile
from mewcode.tools.file_state_cache import FileStateCache
from mewcode.tools.glob import Glob
from mewcode.tools.grep import Grep
from mewcode.tools.read_file import ReadFile
from mewcode.tools.write_file import WriteFile

PROTOCOL_VERSION = 1
FILE_TOOLS = frozenset({"ReadFile", "WriteFile", "EditFile", "Glob", "Grep"})


class BoundaryValidator:
    def __init__(self, data: dict[str, Any]) -> None:
        self.cwd = Path(self._string(data, "cwd")).resolve(strict=False)
        self.mode = self._string(data, "mode")
        self.workspace_roots = self._paths(data, "workspace_roots")
        self.writable_roots = self._paths(data, "writable_roots")
        self.protected_paths = self._paths(data, "protected_paths")
        self.protected_directories = self._paths(
            data, "protected_directories", default=[]
        )
        self.additional_writable_paths = self._paths(
            data, "additional_writable_paths", default=[]
        )
        self.deny_read = self._paths(data, "deny_read")
        if self.mode not in {"read-only", "workspace-write", "full-access"}:
            raise ValueError("invalid sandbox mode")
        if self.mode != "full-access" and not self._inside(self.cwd, self.workspace_roots):
            raise ValueError("working directory is outside workspace roots")
        if any(
            not self._inside(path, self.writable_roots)
            for path in self.additional_writable_paths
        ):
            raise ValueError("additional writable path is outside writable roots")

    def validate_tool(self, tool: str, arguments: dict[str, Any]) -> None:
        if tool not in FILE_TOOLS:
            raise ValueError(f"unsupported tool: {tool}")
        field = "file_path" if tool in {"ReadFile", "WriteFile", "EditFile"} else "path"
        raw_path = arguments.get(field, ".")
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise ValueError(f"invalid {field}")
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = self.cwd / path
        path = path.resolve(strict=False)
        write = tool in {"WriteFile", "EditFile"}
        if self.mode != "full-access":
            allowed = self.writable_roots if write else self.workspace_roots
            if not self._inside(path, allowed):
                raise ValueError(f"path is outside the worker boundary: {raw_path}")
        if write and self._inside(path, self.protected_paths):
            if not self._is_exact_hook_config_write(path):
                raise ValueError(f"path is protected by the worker boundary: {raw_path}")
        if not write and self._inside(path, self.deny_read):
            raise ValueError(f"path is unreadable in the worker boundary: {raw_path}")
        if tool in {"Glob", "Grep"}:
            pattern = arguments.get("pattern", "")
            include = arguments.get("include", "")
            for candidate in (pattern, include):
                if isinstance(candidate, str) and (
                    Path(candidate).is_absolute() or ".." in Path(candidate).parts
                ):
                    raise ValueError("glob patterns may not escape the base path")

    @staticmethod
    def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
        return any(path == root or path.is_relative_to(root) for root in roots)

    @staticmethod
    def _string(data: dict[str, Any], key: str) -> str:
        value = data.get(key)
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError(f"invalid boundary field: {key}")
        return value

    @staticmethod
    def _paths(
        data: dict[str, Any], key: str, *, default: list[Any] | None = None
    ) -> tuple[Path, ...]:
        values = data.get(key, default)
        if not isinstance(values, list):
            raise ValueError(f"invalid boundary field: {key}")
        paths: list[Path] = []
        for value in values:
            if not isinstance(value, str) or not value or "\x00" in value:
                raise ValueError(f"invalid boundary field: {key}")
            paths.append(Path(value).resolve(strict=False))
        return tuple(paths)

    def _is_exact_hook_config_write(self, path: Path) -> bool:
        if path not in self.additional_writable_paths:
            return False
        return any(path == project_hook_config_path(root) for root in self.workspace_roots)


class FileWorkerServer:
    def __init__(self, boundary: dict[str, Any], max_message_bytes: int) -> None:
        self.boundary = BoundaryValidator(boundary)
        self.max_message_bytes = max_message_bytes
        cache = FileCache()
        state = FileStateCache()
        if self.boundary.mode == "read-only":
            session_tmp = Path(
                BoundaryValidator._string(boundary, "session_tmp")
            ).resolve(strict=False)
            for path in self.boundary.writable_roots:
                if path == session_tmp or not path.is_file():
                    continue
                try:
                    if path.stat().st_size == 0:
                        state.record(str(path), "", path.stat().st_mtime_ns)
                except OSError:
                    continue
        for path in self.boundary.additional_writable_paths:
            if not path.is_file():
                continue
            try:
                if path.stat().st_size == 0:
                    state.record(str(path), "", path.stat().st_mtime_ns)
            except OSError:
                continue
        self.history: FileHistory | None = None
        history = boundary.get("history")
        if history is not None:
            if not isinstance(history, dict):
                raise ValueError("invalid history configuration")
            workspace = BoundaryValidator._string(history, "workspace_root")
            session_id = BoundaryValidator._string(history, "session_id")
            storage_root = BoundaryValidator._string(history, "storage_root")
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", session_id):
                raise ValueError("invalid history session id")
            workspace_path = Path(workspace).resolve(strict=False)
            storage_path = Path(storage_root).resolve(strict=False)
            session_tmp = Path(BoundaryValidator._string(boundary, "session_tmp")).resolve(strict=False)
            if workspace_path not in self.boundary.workspace_roots:
                raise ValueError("history workspace is outside worker roots")
            if storage_path != session_tmp and not storage_path.is_relative_to(session_tmp):
                raise ValueError("history storage is outside the session temp directory")
            self.history = FileHistory(
                workspace,
                session_id,
                storage_root=storage_root,
            )
        self.tools = {
            "ReadFile": ReadFile(file_cache=cache, file_state_cache=state),
            "WriteFile": WriteFile(
                file_cache=cache, file_history=self.history, file_state_cache=state
            ),
            "EditFile": EditFile(
                file_cache=cache, file_history=self.history, file_state_cache=state
            ),
            "Glob": Glob(),
            "Grep": Grep(),
        }
        self.context = ToolExecutionContext(working_directory=str(self.boundary.cwd))
        self.tasks: dict[int, asyncio.Task[None]] = {}
        self.write_lock = asyncio.Lock()

    async def run(self) -> None:
        reader = asyncio.StreamReader(limit=self.max_message_bytes + 1)
        protocol = asyncio.StreamReaderProtocol(reader)
        await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin.buffer)
        while True:
            try:
                line = await reader.readline()
            except ValueError:
                await self._write_error(None, -32600, "message exceeds configured limit")
                return
            if not line:
                return
            if len(line) > self.max_message_bytes:
                await self._write_error(None, -32600, "message exceeds configured limit")
                return
            try:
                message = json.loads(line)
                self._validate_frame(message)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                await self._write_error(None, -32600, f"invalid request: {exc}")
                continue
            if message.get("method") == "$/cancelRequest":
                request_id = message["params"].get("id")
                task = self.tasks.get(request_id)
                if task is not None:
                    task.cancel()
                continue
            request_id = message["id"]
            task = asyncio.create_task(self._handle(request_id, message["method"], message["params"]))
            self.tasks[request_id] = task
            task.add_done_callback(lambda _task, rid=request_id: self.tasks.pop(rid, None))

    @staticmethod
    def _validate_frame(message: Any) -> None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("expected JSON-RPC 2.0 object")
        method = message.get("method")
        params = message.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            raise ValueError("method and params have invalid types")
        if method != "$/cancelRequest" and not isinstance(message.get("id"), int):
            raise ValueError("request id must be an integer")

    async def _handle(self, request_id: int, method: str, params: dict[str, Any]) -> None:
        try:
            if method == "worker.ping":
                result: Any = {"protocol_version": PROTOCOL_VERSION}
            elif method == "test.sleep":
                seconds = params.get("seconds")
                if not isinstance(seconds, (int, float)) or not 0 <= seconds <= 60:
                    raise ValueError("invalid sleep duration")
                await asyncio.sleep(seconds)
                result = None
            else:
                result = await asyncio.to_thread(self._dispatch_sync, method, params)
            await self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            await self._write_error(request_id, -32602, str(exc))

    def _dispatch_sync(self, method: str, params: dict[str, Any]) -> Any:
        if method == "file.execute":
            tool_name = params.get("tool")
            arguments = params.get("arguments")
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                raise ValueError("invalid file.execute parameters")
            self.boundary.validate_tool(tool_name, arguments)
            tool = self.tools[tool_name]
            validated = tool.params_model.model_validate(arguments)
            result: ToolResult = asyncio.run(tool.execute_authorized(validated, self.context))
            return {"output": result.output, "is_error": result.is_error}
        history = self.history
        if history is None:
            raise ValueError("file history is not configured")
        if method == "history.make_snapshot":
            index = params.get("message_index")
            text = params.get("user_text")
            if not isinstance(index, int) or index < 0 or not isinstance(text, str):
                raise ValueError("invalid snapshot parameters")
            history.make_snapshot(index, text)
            return None
        if method == "history.get_snapshots":
            return [asdict(snapshot) for snapshot in history.get_snapshots()]
        if method == "history.has_snapshots":
            return history.has_snapshots()
        if method == "history.rewind":
            index = params.get("index")
            if not isinstance(index, int):
                raise ValueError("invalid rewind index")
            snapshots = history.get_snapshots()
            if 0 <= index < len(snapshots):
                for path in snapshots[index].backups:
                    self.boundary.validate_tool(
                        "WriteFile", {"file_path": path, "content": ""}
                    )
            return history.rewind(index)
        raise ValueError(f"unsupported method: {method}")

    async def _write_error(self, request_id: int | None, code: int, message: str) -> None:
        await self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message[:2000]},
            }
        )

    async def _write(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(payload) > self.max_message_bytes:
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "error": {"code": -32001, "message": "response exceeds configured limit; use a smaller read range"},
                },
                separators=(",", ":"),
            ).encode("utf-8") + b"\n"
        async with self.write_lock:
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--boundary-json", required=True)
    parser.add_argument("--max-message-bytes", required=True, type=int)
    args = parser.parse_args()
    if not 128 <= args.max_message_bytes <= 64 * 1024 * 1024:
        raise SystemExit("invalid message limit")
    try:
        boundary = json.loads(args.boundary_json)
        if not isinstance(boundary, dict):
            raise ValueError("boundary must be an object")
        server = FileWorkerServer(boundary, args.max_message_bytes)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SystemExit(f"invalid worker boundary: {exc}") from exc
    asyncio.run(server.run())


if __name__ == "__main__":
    main()
