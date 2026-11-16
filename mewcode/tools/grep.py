from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from mewcode.permissions.sandbox import PathAccessPolicy
from mewcode.sandbox.policy import SandboxMode
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult
from mewcode.tools.file_search import WalkStats, glob_regex, ignored_note, walk_files

if TYPE_CHECKING:
    from mewcode.file_worker import FileWorkerClient


class Params(BaseModel):
    pattern: str = Field(description="Regex pattern to search for")
    path: str = Field(default=".", description="Base directory to search from")
    include: str = Field(default="", description="Glob filter for filenames (e.g. '*.py')")


class Grep(Tool[Params]):
    name = "Grep"
    description = (
        "Search file contents using a regex pattern, returning file:line:content matches. "
        "Files ignored by .gitignore are skipped unless path names an ignored directory."
    )
    params_model = Params
    category = "read"
    is_concurrency_safe = True

    def __init__(self, file_worker: FileWorkerClient | None = None) -> None:
        self._file_worker = file_worker

    def clone_with_file_worker(
        self, file_worker: FileWorkerClient | None
    ) -> "Grep":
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

        try:
            regex = re.compile(params.pattern)
        except re.error as e:
            return ToolResult(output=f"Error: invalid regex: {e}", is_error=True)

        glob_pattern = params.include if params.include else "**/*"
        if not glob_pattern.startswith("**/"):
            glob_pattern = "**/" + glob_pattern
        try:
            include = glob_regex(glob_pattern)
        except ValueError as e:
            return ToolResult(output=f"Error: invalid include: {e}", is_error=True)
        stats = WalkStats()

        results: list[tuple[str, int, str]] = []
        for file_path, relative in walk_files(base, stats):
            if not include.match(relative) or not file_path.is_file():
                continue
            if context is not None and not self._may_read(file_path, context):
                continue
            try:
                text = file_path.read_text(encoding="utf-8", errors="ignore")
            except (OSError, UnicodeDecodeError):
                continue
            for line_num, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    results.append((relative, line_num, line))

        if not results:
            return ToolResult(output="No matches found." + ignored_note(stats))
        results.sort(key=lambda item: (item[0], item[1]))
        return ToolResult(output="\n".join(f"{rel}:{num}:{line}" for rel, num, line in results))

    @staticmethod
    def _may_read(file_path: Path, context: ToolExecutionContext) -> bool:
        policy = context.sandbox_policy
        if policy is None or policy.mode is SandboxMode.FULL_ACCESS:
            return True
        try:
            resolved = file_path.resolve(strict=True)
        except OSError:
            return False
        if not any(
            resolved == root or resolved.is_relative_to(root)
            for root in policy.workspace_roots
        ):
            return False
        if any(
            resolved == denied or resolved.is_relative_to(denied)
            for denied in policy.deny_read
        ):
            return False
        project_root = policy.workspace_roots[0]
        return not PathAccessPolicy(str(project_root)).is_sensitive(str(resolved))
