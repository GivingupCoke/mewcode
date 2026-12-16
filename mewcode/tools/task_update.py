from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from mewcode.runtime.tool_journal import (
    JournalUnavailableError,
    RecoveredResult,
    arguments_digest,
    current_idempotency_key,
    current_retry_ref,
    record_effect_ref,
)
from mewcode.runtime.turn_evidence import current_turn_evidence
from mewcode.teams.database import CommitError
from mewcode.teams.shared_task import (
    LEAD_ACTOR, VALID_STATUSES, SharedTask, TaskConflict, UpdateOperation, UpdateReceipt,
    evidence_label,
)
from mewcode.tools.base import Tool, ToolResult
from mewcode.tools.team_tool import TeamBinding, matches_task_retry

if TYPE_CHECKING:
    from mewcode.teams.manager import TeamManager


class TaskUpdateParams(BaseModel):
    task_id: str = Field(description="ID of the shared task to update.")
    expected_version: int | None = Field(
        default=None, ge=1, strict=True,
        description=(
            "Pass the version last read from TaskGet, TaskList, TaskClaim or TaskCreate "
            "to reject stale updates. Omit only for an unconditional update."
        ),
    )
    status: str | None = Field(
        default=None,
        description=(
            "New task status: 'pending', 'in_progress', 'completed', 'blocked', "
            "'failed' (give the reason in error), or 'cancelled' (no longer "
            "needed). Omit to leave the status unchanged."
        ),
    )
    assignee: str | None = Field(
        default=None,
        description=(
            "Assign the task to a teammate by name (they are notified once its "
            "prerequisites are completed), or use an empty string to unassign it; "
            "omit to leave the assignee unchanged. To take a task yourself use "
            "TaskClaim."
        ),
    )
    error: str | None = Field(
        default=None,
        description="Why the task failed. Used with status 'failed'.",
    )
    description: str | None = Field(
        default=None,
        description=(
            "Replacement task description. Use an empty string to clear it; omit "
            "to leave it unchanged."
        ),
    )
    add_blocks: list[str] | None = Field(
        default=None,
        description="Task IDs to add to the set of tasks blocked by this task.",
    )
    add_blocked_by: list[str] | None = Field(
        default=None,
        description="Task IDs to add as prerequisites that block this task.",
    )
    write_scopes: list[str] | None = Field(
        default=None,
        description=(
            "Files or directories (project-relative; end a directory with '/') this "
            "task will change; replaces the current list. Tasks that can run at the same time with "
            "overlapping scopes are flagged so you can merge them or order them."
        ),
    )


class TaskUpdateTool(TeamBinding, Tool[TaskUpdateParams]):
    name = "TaskUpdate"
    description = (
        "Update a shared task's status, assignee, description, or dependencies. "
        "Use add_blocks/add_blocked_by to add dependency relations. Set status "
        "'failed' with an error when a task cannot be done, so others can see why. "
        "Taking a task yourself goes through the same check as TaskClaim, and a "
        "task cannot become in_progress before its prerequisites are completed. "
        "Completing a task notifies the owners of the tasks it unblocks."
    )
    params_model = TaskUpdateParams
    category = "command"
    is_concurrency_safe = True
    dispatch_hint = ""

    def __init__(self, team_manager: TeamManager, team_name: str, agent_name: str = "") -> None:
        super().__init__(team_manager, team_name)
        self._agent_name = agent_name

    async def execute(self, params: BaseModel) -> ToolResult:
        p: TaskUpdateParams = params  # type: ignore[assignment]

        if p.status and p.status not in VALID_STATUSES:
            return ToolResult(
                output=f"Invalid status '{p.status}'. Must be one of: {', '.join(sorted(VALID_STATUSES))}",
                is_error=True,
            )

        team_name = self._team(p)
        if isinstance(team_name, ToolResult):
            return team_name
        store = self._team_manager.get_task_store(team_name)
        if store is None:
            return ToolResult(output=f"Task store not found for team '{team_name}'", is_error=True)

        key = current_idempotency_key()
        operation = None
        if key:
            digest = arguments_digest([self._agent_name, team_name, p.model_dump()])
            try:
                operation = UpdateOperation(key, store.ensure_board_id(), digest)
                original = current_retry_ref()
                if original and not matches_task_retry(original, team_name, operation.board, digest):
                    return ToolResult("Cannot verify the original task board or caller. Task not updated.", True, outcome="unknown")
                if original == {} and store.update_receipt(operation) is None:
                    return ToolResult("Cannot verify the original task board.", True, outcome="unknown")
                record_effect_ref({"team": team_name, "board": operation.board, "digest": digest})
            except (OSError, sqlite3.Error, TaskConflict) as exc:
                return ToolResult(f"Task not updated: {exc}", True)
            except JournalUnavailableError as exc:
                return ToolResult(f"Task not updated: could not journal it ({exc}).", True)

        evidence_status = evidence_summary = None
        recorder = current_turn_evidence.get()
        if p.status == "completed" and recorder is not None and self._agent_name != LEAD_ACTOR:
            # The completing teammate's own turn record, not its description of it.
            evidence = await recorder.current()
            evidence_status, evidence_summary = evidence.status, evidence.summary()
        try:
            with store.db.transaction():
                result = store.apply_update(
                    operation=operation,
                    expected_version=p.expected_version,
                    task_id=p.task_id,
                    status=p.status,
                    assignee=p.assignee,
                    description=p.description,
                    add_blocks=p.add_blocks,
                    add_blocked_by=p.add_blocked_by,
                    error=p.error,
                    actor=self._agent_name,
                    write_scopes=p.write_scopes,
                    evidence_status=evidence_status,
                    evidence_summary=evidence_summary,
                )
                if result is None:
                    return ToolResult(output=f"Task '{p.task_id}' not found", is_error=True)
                if isinstance(result, UpdateReceipt):
                    return ToolResult(self._recorded_output(result))

                task, former = result
                output = self._report_update(team_name, p, task, former, key or "")
                if self.dispatch_hint and p.assignee and p.assignee != self._agent_name:
                    output += "\n" + self.dispatch_hint
                if operation is not None:
                    store.finish_update(operation, output)
                return ToolResult(output)
        except TaskConflict as exc:
            return ToolResult(output=str(exc), is_error=True)
        except CommitError as exc:
            return ToolResult(f"Task update could not be confirmed: {exc}", True, outcome="unknown")
        except (OSError, sqlite3.Error) as exc:
            return ToolResult(f"Task update rolled back: {exc}", True)

    @staticmethod
    def _recorded_output(receipt: UpdateReceipt) -> str:
        if receipt.output is not None:
            return receipt.output
        return (
            f"Task {receipt.task_id} updated (version {receipt.version}). "
            "Final result and any follow-up notifications not confirmed. "
            "Check the task and mailbox before "
            "sending any missing notifications. The update was not repeated."
        )

    async def recover_operation(
        self, idempotency_key: str, effect_ref: Mapping[str, Any] | None,
    ) -> RecoveredResult | None:
        if not effect_ref:
            return None
        team = effect_ref.get("team")
        board = effect_ref.get("board")
        digest = effect_ref.get("digest")
        if not isinstance(team, str) or not isinstance(board, str) or not isinstance(digest, str):
            return None
        store = self._team_manager.get_task_store(team)
        if store is None:
            return None
        try:
            receipt = store.update_receipt(UpdateOperation(idempotency_key, board, digest))
        except TaskConflict:
            # A replaced board cannot prove anything about the original operation.
            return None
        if receipt is None:
            return RecoveredResult(
                "TaskUpdate did not commit on this board. It was not run again.",
                True, "TaskUpdate · 更新未提交，未重试",
            )
        notice = f"TaskUpdate · 任务 [{receipt.task_id}] 已更新至版本 {receipt.version}"
        if receipt.output is None:
            notice += "，后续通知需核实"
        return RecoveredResult(self._recorded_output(receipt), False, notice)

    def _report_update(
        self, team_name: str, p: TaskUpdateParams, task: SharedTask, former: str, key: str,
    ) -> str:
        changes: list[str] = []
        if p.status:
            changes.append(f"status → {p.status}")
        if p.status == "completed":
            changes.append(f"evidence: {evidence_label(task)}")
        if task.status == "failed" and task.error:
            changes.append(f"error: {task.error}")
        if p.assignee is not None:
            changes.append(f"assignee → {p.assignee or '(unassigned)'}")
        if p.description is not None:
            changes.append("description updated")
        if p.add_blocks:
            changes.append(f"blocks += {', '.join(p.add_blocks)}")
        if p.add_blocked_by:
            changes.append(f"blocked_by += {', '.join(p.add_blocked_by)}")
        if p.write_scopes is not None:
            changes.append(f"writes → {', '.join(task.write_scopes) or '(none)'}")

        notes: list[str] = []
        if p.assignee is not None and former not in ("", task.assignee, self._agent_name):
            note = self._team_manager.notify_reassigned_away(
                team_name, task, former, self._agent_name, operation_key=key
            )
            if note:
                notes.append(note)
        if p.assignee:
            note = self._team_manager.notify_assignment(team_name, task, self._agent_name, operation_key=key)
            if note:
                notes.append(note)
        if p.status == "completed":
            released = self._team_manager.release_dependents(team_name, task.id, self._agent_name, operation_key=key)
            if released:
                notes.append(
                    "现在可以开始："
                    + "、".join(
                        f"[{t.id}] {t.title}" + (f"（{note}）" if note else "（还没有负责人）")
                        for t, note in released
                    )
                )

        output = f"Task {task.id} updated: {'; '.join(changes) if changes else 'no changes'} (version {task.version})"
        if notes:
            output += "\n" + "\n".join(notes)
        return output
