# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from mewcode.file_access import read_snapshot
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult

if TYPE_CHECKING:
    from mewcode.cache import FileCache
    from mewcode.file_worker import FileWorkerClient
    from mewcode.tools.file_state_cache import FileStateCache


_INHERIT_FILE_WORKER = object()
_INHERIT_FILE_CACHE = object()


class Params(BaseModel):
    file_path: str = Field(description="Absolute or relative path to the file to read")
    offset: int = Field(default=0, description="Line offset to start reading from (0-based)")
    limit: int = Field(default=2000, description="Maximum number of lines to read")


class ReadFile(Tool[Params]):
    name = "ReadFile"
    description = "Read a file and return its contents with line numbers."
    params_model = Params
    category = "read"
    is_concurrency_safe = True


    def __init__(self, file_cache: FileCache | None = None, file_state_cache: FileStateCache | None = None, file_worker: FileWorkerClient | None = None) -> None:
        self._cache = file_cache
        self._state_cache = file_state_cache
        self._file_worker = file_worker

    def clone_with_state_cache(
        self,
        file_state_cache: FileStateCache | None,
        *,
        file_cache: FileCache | None | object = _INHERIT_FILE_CACHE,
        file_worker: FileWorkerClient | None | object = _INHERIT_FILE_WORKER,
    ) -> "ReadFile":
        """Create a tool with the same I/O dependencies and a new state cache."""
        if file_cache is _INHERIT_FILE_CACHE:
            file_cache = self._cache
        if file_worker is _INHERIT_FILE_WORKER:
            file_worker = self._file_worker
        return type(self)(
            file_cache=file_cache,  # type: ignore[arg-type]
            file_state_cache=file_state_cache,
            file_worker=file_worker,  # type: ignore[arg-type]
        )


    async def execute(self, params: Params) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(
        self, params: Params, context: ToolExecutionContext | None = None
    ) -> ToolResult:
        if self._file_worker is not None:
            if context is None:
                return ToolResult("Error: file worker requires an authorized execution context", True)
            return await self._file_worker.execute(self.name, params.model_dump(), context)
        path = context.resolve_path(params.file_path) if context else Path(params.file_path).expanduser().resolve()
        return await asyncio.to_thread(self._read_local, path, params, context)

    def _read_local(self, path: Path, params: Params,
                    context: ToolExecutionContext | None) -> ToolResult:
        if not path.exists():
            return ToolResult(output=f"Error: file not found: {params.file_path}", is_error=True)
        if not path.is_file():
            return ToolResult(output=f"Error: not a file: {params.file_path}", is_error=True)

        resolved = str(path.resolve())
        boundary_key = context.execution_boundary_key if context else None

        try:
            # Always observe the bytes under a shared target lock. A metadata
            # cache hit cannot prove freshness when timestamps are restored.
            snapshot = read_snapshot(path, authorized_identity=context.authorized_identity(path) if context else None)
            text = (
                self._cache.get(resolved, boundary_key=boundary_key, version=snapshot.version)
                if self._cache is not None and boundary_key is not None
                else None
            )
            if text is None:
                text = snapshot.text
                if self._cache is not None and boundary_key is not None:
                    self._cache.put(resolved, text, boundary_key=boundary_key, version=snapshot.version)
        except Exception as e:
            return ToolResult(output=f"Error reading file: {e}", is_error=True)

        if self._state_cache:
            self._state_cache.record(resolved, snapshot.version)

        lines = text.splitlines()
        selected = lines[params.offset : params.offset + params.limit]
        numbered = [f"{i + params.offset + 1}\t{line}" for i, line in enumerate(selected)]
        return ToolResult(output="\n".join(numbered))
