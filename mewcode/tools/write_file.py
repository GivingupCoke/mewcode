# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel, Field

from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult

if TYPE_CHECKING:
    from mewcode.cache import FileCache
    from mewcode.file_worker import FileWorkerClient
    from mewcode.tools.file_state_cache import FileStateCache


_INHERIT_FILE_HISTORY = object()
_INHERIT_FILE_WORKER = object()
_INHERIT_FILE_CACHE = object()


class Params(BaseModel):
    file_path: str = Field(description="Path to the file to write")
    content: str = Field(description="Content to write to the file")


class WriteFile(Tool[Params]):
    name = "WriteFile"
    description = (
        "Write content to a file, creating parent directories if needed. Overwrites existing files.\n"
        "You MUST read existing files with ReadFile before overwriting them. This tool will fail otherwise."
    )
    params_model = Params
    category = "write"


    def __init__(self, file_cache: FileCache | None = None, file_history: Any = None, file_state_cache: FileStateCache | None = None, file_worker: FileWorkerClient | None = None) -> None:
        self._cache = file_cache
        self.file_history = file_history
        self._state_cache = file_state_cache
        self._file_worker = file_worker

    def clone_with_state_cache(
        self,
        file_state_cache: FileStateCache | None,
        *,
        file_cache: FileCache | None | object = _INHERIT_FILE_CACHE,
        file_history: Any = _INHERIT_FILE_HISTORY,
        file_worker: FileWorkerClient | None | object = _INHERIT_FILE_WORKER,
    ) -> "WriteFile":
        """Create a tool with the same I/O dependencies and a new state cache."""
        if file_cache is _INHERIT_FILE_CACHE:
            file_cache = self._cache
        if file_history is _INHERIT_FILE_HISTORY:
            file_history = self.file_history
        if file_worker is _INHERIT_FILE_WORKER:
            file_worker = self._file_worker
        return type(self)(
            file_cache=file_cache,  # type: ignore[arg-type]
            file_history=file_history,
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
        path = context.resolve_path(params.file_path) if context else Path(params.file_path)

        if self._state_cache and path.exists():
            resolved = str(path.resolve())
            ok, err_msg = self._state_cache.check(resolved)
            if not ok:
                return ToolResult(output=err_msg, is_error=True)

        try:
            history_edit = getattr(self.file_history, "edit", None)
            if self.file_history is not None and not callable(history_edit):
                self.file_history.track_edit(str(path))
            lease = (
                cast(
                    AbstractContextManager[Any],
                    history_edit(str(path), params.content),
                )
                if callable(history_edit)
                else nullcontext()
            )
            with lease:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(params.content, encoding="utf-8")
            if self._cache is not None:
                self._cache.invalidate(str(path.resolve()))
            if self._state_cache:
                self._state_cache.update(str(path.resolve()))
        except Exception as e:
            return ToolResult(output=f"Error writing file: {e}", is_error=True)
        return ToolResult(output=f"Successfully wrote to {params.file_path}")
