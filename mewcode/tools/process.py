"""Inspect/stop shell processes without confusing them with team tasks."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from mewcode.runtime.process_tasks import ProcessTaskManager, ProcessTaskStatus
from mewcode.sandbox.policy import SandboxMode
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult


class ListParams(BaseModel):
    process_id: str | None = Field(default=None, description="Optional task/service ID to inspect; omit to list.")


class OutputParams(BaseModel):
    process_id: str = Field(min_length=1, description="Managed task or independent service ID.")
    stream: Literal["stdout", "stderr"] = Field(default="stdout", description="Output stream to read: stdout or stderr.")


class StopParams(BaseModel):
    process_id: str = Field(min_length=1, description="Managed task or independent service ID to stop.")


def records(manager: ProcessTaskManager) -> list[dict]:
    return [
        {
            "id": record.id, "name": record.name, "command": record.command,
            "cwd": record.cwd, "mode": "managed_background", "status": record.status.value,
            "returncode": record.returncode, "cleanup_error": record.cleanup_error,
            "stdout_log": record.stdout_log, "stderr_log": record.stderr_log,
            "logs_complete": record.logs_complete, "log_error": record.log_error,
        }
        for record in manager.list_tasks()
    ] + [{**record, "mode": "detached_background"} for record in manager.services.list()]


def permitted(record: dict, context: ToolExecutionContext | None) -> bool:
    if context is None:
        return True
    policy = context.sandbox_policy
    if policy is not None and policy.mode is SandboxMode.FULL_ACCESS:
        return True
    cwd = record.get("cwd")
    if not cwd:
        return False
    roots = policy.workspace_roots if policy is not None else (Path(context.working_directory),)
    return any(Path(cwd).resolve().is_relative_to(root.resolve()) for root in roots)


class ProcessList(Tool[ListParams]):
    name = "ProcessList"
    description = "List or inspect managed shell tasks and persistent independent services for this workspace."
    category = "read"
    params_model = ListParams
    is_concurrency_safe = True

    def __init__(self, manager: ProcessTaskManager) -> None:
        self.manager = manager

    async def execute(self, params: ListParams) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(self, params: ListParams, context: ToolExecutionContext | None = None) -> ToolResult:
        try:
            selected = [
                record for record in records(self.manager)
                if permitted(record, context) and (params.process_id is None or record["id"] == params.process_id)
            ]
            return ToolResult(output=json.dumps(selected, ensure_ascii=False, indent=2))
        except (OSError, ValueError) as exc:
            return ToolResult(output=f"Cannot inspect processes: {exc}", is_error=True)


class ProcessOutput(Tool[OutputParams]):
    name = "ProcessOutput"
    description = "Read the last 64 KiB of stdout or stderr for a managed task or independent service."
    category = "read"
    params_model = OutputParams
    is_concurrency_safe = True

    def __init__(self, manager: ProcessTaskManager) -> None:
        self.manager = manager

    async def execute(self, params: OutputParams) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(self, params: OutputParams, context: ToolExecutionContext | None = None) -> ToolResult:
        try:
            record = next((r for r in records(self.manager) if r["id"] == params.process_id), None)
            if record is None or not permitted(record, context):
                return ToolResult(output="Process not found in this workspace", is_error=True)
            managed = self.manager.get(params.process_id)
            output = getattr(managed, params.stream) if managed else self.manager.service_output(params.process_id, params.stream)
            detail = record.get("log_error") or record.get("cleanup_error")
            if detail:
                output += f"\n[Process diagnostic: {detail}]"
            return ToolResult(output=output or "(no output)")
        except (OSError, ValueError) as exc:
            return ToolResult(output=f"Cannot read process output: {exc}", is_error=True)


class ProcessStop(Tool[StopParams]):
    name = "ProcessStop"
    description = "Stop a managed shell task or independent service and confirm its owned processes exited."
    category = "command"
    params_model = StopParams
    is_concurrency_safe = False

    def __init__(self, manager: ProcessTaskManager) -> None:
        self.manager = manager

    async def execute(self, params: StopParams) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(self, params: StopParams, context: ToolExecutionContext | None = None) -> ToolResult:
        try:
            record = next((r for r in records(self.manager) if r["id"] == params.process_id), None)
            if record is None or not permitted(record, context):
                return ToolResult(output="Process not found in this workspace", is_error=True)
            managed = self.manager.get(params.process_id)
            if managed is not None:
                confirmed = managed.status is not ProcessTaskStatus.RUNNING or await self.manager.cancel(params.process_id)
            else:
                confirmed = await self.manager.stop_service(params.process_id)
            return ToolResult(
                output=("Owned processes stopped" if confirmed else "Process exit not confirmed; management record retained"),
                is_error=not confirmed,
            )
        except (OSError, ValueError) as exc:
            return ToolResult(output=f"Cannot stop process: {exc}", is_error=True)
