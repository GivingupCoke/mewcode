from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult
from mewcode.tools.file_search import WalkStats, glob_regex, ignored_note, walk_files

if TYPE_CHECKING:
    from mewcode.file_worker import FileWorkerClient


class Params(BaseModel):
    pattern: str = Field(description="Glob pattern to match (e.g. '**/*.py' or '**/*.{py,md}')")
    path: str = Field(default=".", description="Base directory to search from")


class Glob(Tool[Params]):
    name = "Glob"
    description = (
        "Find files matching a glob pattern, returning relative paths. "
        "Files ignored by .gitignore are skipped unless path names an ignored directory."
    )
    params_model = Params
    category = "read"
    is_concurrency_safe = True

    def __init__(self, file_worker: FileWorkerClient | None = None) -> None:
        self._file_worker = file_worker

    def clone_with_file_worker(
        self, file_worker: FileWorkerClient | None
    ) -> "Glob":
        return type(self)(file_worker=file_worker)

    async def execute(self, params: Params) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(
        self, params: Params, context: ToolExecutionContext | None = None
    ) -> ToolResult:
        if self._file_worker is not None:
            if context is None:
                return ToolResult("Error: file worker requires an authorized execution context", True)
            return await self._file_worker.execute(self.name, params.model_dump(), context)
        base = context.resolve_path(params.path) if context else Path(params.path)
        if not base.exists():
            return ToolResult(output=f"Error: path not found: {params.path}", is_error=True)

        stats = WalkStats()
        try:
            regex = glob_regex(params.pattern)
            matches = sorted(
                relative
                for path, relative in walk_files(base, stats)
                if regex.match(relative) and path.is_file()
            )
        except Exception as e:
            return ToolResult(output=f"Error: {e}", is_error=True)

        if not matches:
            return ToolResult(output="No files matched the pattern." + ignored_note(stats))
        return ToolResult(output="\n".join(matches))
