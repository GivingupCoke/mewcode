from __future__ import annotations

from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING

from mewcode.filehistory.history import Backup, Snapshot
from mewcode.tools.base import ToolExecutionContext

if TYPE_CHECKING:
    from mewcode.file_worker.client import FileWorkerClient


class RemoteFileHistory:
    def __init__(
        self,
        worker: FileWorkerClient,
        context_provider: Callable[[], ToolExecutionContext] | None = None,
    ) -> None:
        self._worker = worker
        self._context_provider = context_provider

    def configure(
        self,
        *,
        workspace_root: str | Path,
        session_id: str,
        storage_root: str | Path,
    ) -> None:
        self._worker.configure_history(
            workspace_root=workspace_root,
            session_id=session_id,
            storage_root=storage_root,
        )

    async def make_snapshot(
        self,
        message_index: int,
        user_text: str,
        context: ToolExecutionContext | None = None,
    ) -> None:
        context = self._context(context)
        await self._worker.request(
            "history.make_snapshot",
            {"message_index": message_index, "user_text": user_text},
            context,
        )

    async def get_snapshots(
        self, context: ToolExecutionContext | None = None
    ) -> list[Snapshot]:
        context = self._context(context)
        raw = await self._worker.request("history.get_snapshots", {}, context)
        snapshots: list[Snapshot] = []
        for item in raw:
            backups = {
                path: Backup(**backup) for path, backup in item["backups"].items()
            }
            snapshots.append(
                Snapshot(
                    message_index=item["message_index"],
                    user_text=item["user_text"],
                    backups=backups,
                    timestamp=item["timestamp"],
                )
            )
        return snapshots

    async def has_snapshots(
        self, context: ToolExecutionContext | None = None
    ) -> bool:
        context = self._context(context)
        return bool(await self._worker.request("history.has_snapshots", {}, context))

    async def rewind(
        self, index: int, context: ToolExecutionContext | None = None
    ) -> list[str]:
        context = self._context(context)
        result = await self._worker.request("history.rewind", {"index": index}, context)
        return [str(path) for path in result]

    def _context(
        self, context: ToolExecutionContext | None
    ) -> ToolExecutionContext:
        if context is not None:
            return context
        if self._context_provider is None:
            raise RuntimeError("remote file history requires an execution context")
        return self._context_provider()
