from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from mewcode.tools.base import Tool, ToolResult

if TYPE_CHECKING:
    from mewcode.teams.manager import TeamManager


class TaskStopParams(BaseModel):
    agent_id: str = Field(
        min_length=1,
        description="Agent ID of the running or idle teammate to stop.",
    )


class TaskStopTool(Tool[TaskStopParams]):
    name = "TaskStop"
    description = (
        "Stop a team member by agent ID. The operation waits for the worker or "
        "terminal pane to terminate and reports an error if termination fails."
    )
    params_model = TaskStopParams
    category = "command"
    is_concurrency_safe = False

    def __init__(self, team_manager: TeamManager) -> None:
        self._team_manager = team_manager

    async def execute(self, params: BaseModel) -> ToolResult:
        from mewcode.teams.manager import TeamError

        values: TaskStopParams = params  # type: ignore[assignment]
        try:
            member = await self._team_manager.stop_teammate(values.agent_id)
        except TeamError as error:
            return ToolResult(output=str(error), is_error=True)
        except Exception as error:  # noqa: BLE001 - tool boundary returns failures
            return ToolResult(
                output=f"Failed to stop teammate: {error}", is_error=True
            )
        return ToolResult(
            output=f"Teammate '{member.name}' ({member.agent_id}) stopped."
        )
