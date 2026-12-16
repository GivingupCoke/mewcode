from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from mewcode.teams.shared_task import TaskConflict
from mewcode.tools.base import Tool, ToolResult
from mewcode.tools.team_tool import TeamBinding

if TYPE_CHECKING:
    from mewcode.teams.manager import TeamManager


class TaskClaimParams(BaseModel):
    task_id: str = Field(description="ID of the shared task to take on.")


class TaskClaimTool(TeamBinding, Tool[TaskClaimParams]):
    name = "TaskClaim"
    description = (
        "Claim a shared task for yourself before working on it: it becomes "
        "in_progress with you as assignee. The check and the write happen "
        "atomically, so two teammates cannot both own a task. Only a pending "
        "task that is unassigned (or already assigned to you), or a failed task, "
        "can be claimed, and only once all its prerequisites are completed; "
        "otherwise the result names the current owner or the prerequisite it "
        "waits for, and you should pick another task. Use TaskUpdate to assign "
        "a task to someone else."
    )
    params_model = TaskClaimParams
    category = "command"
    is_concurrency_safe = True

    def __init__(self, team_manager: TeamManager, team_name: str, agent_name: str) -> None:
        super().__init__(team_manager, team_name)
        self._agent_name = agent_name

    async def execute(self, params: BaseModel) -> ToolResult:
        p: TaskClaimParams = params  # type: ignore[assignment]
        team_name = self._team(p)
        if isinstance(team_name, ToolResult):
            return team_name
        store = self._team_manager.get_task_store(team_name)
        if store is None:
            return ToolResult(output=f"Task store not found for team '{team_name}'", is_error=True)
        try:
            task = store.claim(p.task_id, self._agent_name)
        except (TaskConflict, OSError) as exc:
            return ToolResult(output=str(exc), is_error=True)
        if task is None:
            return ToolResult(output=f"Task '{p.task_id}' not found", is_error=True)
        output = f"Task {task.id} claimed: {task.title} (in_progress, assignee {task.assignee}) (version {task.version})"
        if task.handoff_from:
            output += (
                f"\n这个任务之前由 {task.handoff_from} 负责，失败原因：{task.handoff_error or '（未写明）'}。"
                "开始前先核对实际的文件改动和测试结果，不要直接相信之前对进度的描述。"
            )
        return ToolResult(output=output)
