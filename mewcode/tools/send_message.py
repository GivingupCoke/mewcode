from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from mewcode.teams.database import CommitError
from mewcode.runtime.tool_journal import (
    JournalUnavailableError,
    RecoveredResult,
    arguments_digest,
    current_idempotency_key,
    current_retry_ref,
    record_effect_ref,
)
from mewcode.tools.base import Tool, ToolResult
from mewcode.tools.team_tool import TeamBinding

if TYPE_CHECKING:
    from mewcode.teams.mailbox import Mailbox, MailboxMessage
    from mewcode.teams.manager import TeamManager


class SendMessageParams(BaseModel):
    to: str = Field(
        description=(
            "Recipient teammate name or agent ID. Use '*' to broadcast to every "
            "other member of the current team."
        )
    )
    message: str = Field(description="Message content to deliver to the recipient.")
    summary: str = Field(
        default="",
        description=(
            "Short 5-10 word summary. Required when message_type is 'text'; "
            "optional for structured shutdown messages."
        ),
    )
    message_type: str = Field(
        default="text",
        description=(
            "Message kind: 'text', 'shutdown_request', or 'shutdown_response'."
        ),
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional structured metadata attached to the message, such as "
            "shutdown request or response details."
        ),
    )


VALID_MESSAGE_TYPES = {"text", "shutdown_request", "shutdown_response"}


class SendMessageTool(TeamBinding, Tool[SendMessageParams]):
    name = "SendMessage"
    description = (
        "Send a message to a teammate by name or agent ID. "
        "Use to='*' to broadcast to all teammates. "
        "For text messages, include a short summary (5-10 words). "
        "Supports structured types: shutdown_request, shutdown_response."
    )
    params_model = SendMessageParams
    category = "command"
    is_concurrency_safe = True

    def __init__(
        self,
        team_manager: TeamManager,
        team_name: str,
        from_agent_id: str,
        from_agent_name: str = "",
    ) -> None:
        super().__init__(team_manager, team_name)
        self._from_agent_id = from_agent_id
        self._from_agent_name = from_agent_name

    def _sender(self, team: Any) -> tuple[str, str]:
        return self._from_agent_id, self._from_agent_name

    async def execute(self, params: BaseModel) -> ToolResult:
        p: SendMessageParams = params  # type: ignore[assignment]

        if p.message_type not in VALID_MESSAGE_TYPES:
            return ToolResult(
                output=f"Invalid message_type '{p.message_type}'. Must be one of: {', '.join(sorted(VALID_MESSAGE_TYPES))}",
                is_error=True,
            )

        if p.message_type == "text" and not p.summary:
            return ToolResult(
                output="Text messages require a 'summary' field (5-10 words).",
                is_error=True,
            )

        manager = getattr(self, "_task_manager", None)
        background = manager.resolve(p.to) if manager is not None else None
        selected_team = self._team(p)
        if self._team_name and isinstance(selected_team, ToolResult):
            return selected_team
        teammate = (self._team_manager.resolve_recipient(selected_team, p.to)
                    if isinstance(selected_team, str) else None)
        if background is not None and not background.agent.team_name and teammate is None:
            if current_retry_ref() is not None:
                return _uncertain_delivery()
            if p.message_type != "text":
                return ToolResult("Background agents accept text messages; use TaskStop to interrupt.", is_error=True)
            try:
                await manager.send(p.to, f"[Message from parent agent]\n{p.message}")
            except ValueError as exc:
                return ToolResult(str(exc), is_error=True)
            return ToolResult(f"Message sent to background agent '{p.to}'.")

        from mewcode.teams.mailbox import create_message

        team_name = selected_team
        if isinstance(team_name, ToolResult):
            return team_name
        team = self._team_manager.get_team(team_name)
        if team is None:
            return ToolResult(output=f"Team '{team_name}' not found", is_error=True)

        mailbox = self._team_manager.get_mailbox(team_name)
        if mailbox is None:
            return ToolResult(output=f"Mailbox not found for team '{team_name}'", is_error=True)

        from_agent_id, from_agent_name = self._sender(team)
        key = current_idempotency_key()
        from mewcode.teams.mailbox import operation_message_id

        msg = create_message(
            from_agent=from_agent_name or from_agent_id,
            to_agent=p.to,
            content=p.message,
            summary=p.summary,
            message_type=p.message_type,
            metadata=p.metadata,
            message_id=operation_message_id(key, "send") if key else None,
            operation_key=key or "",
        )

        # A completed operation remains successful if the recipient later went
        # offline. Check the receipt before rejecting a new delivery.
        unavailable = ""
        if p.to == "*":
            member_ids = [
                m.agent_id for m in team.members
                if m.agent_id != from_agent_id and m.is_reachable
            ]
            if team.lead_agent_id != from_agent_id:
                member_ids.append(team.lead_agent_id)
        else:
            target_id = self._team_manager.resolve_recipient(team_name, p.to)
            member_ids = [target_id] if target_id is not None else []
            if target_id is None:
                unavailable = f"Cannot resolve recipient '{p.to}'. Check the name or agent ID."
            else:
                member = team.get_member(target_id)
                if member is not None and not member.is_reachable:
                    unavailable = f"Cannot send message to '{p.to}': teammate is {member.state.value}."

        digest = arguments_digest([team_name, from_agent_id, p.model_dump()])
        try:
            with mailbox.db.transaction():
                if key:
                    targets = self._delivery_targets(mailbox, team_name, msg, digest, member_ids, unavailable)
                    if isinstance(targets, ToolResult):
                        return targets
                    member_ids = targets
                elif unavailable:
                    return ToolResult(unavailable, True)
                sent = [recipient for recipient in member_ids if mailbox.write(recipient, msg)]
                output = (
                    f"Message broadcast to {len(member_ids)} teammates."
                    if p.to == "*" else f"Message sent to '{p.to}'."
                ) + _repeat_note(len(member_ids) - len(sent))
                if key:
                    mailbox.db.record_result(self.name, key, digest, output)
                for recipient in sent:
                    mailbox.db.after_commit(lambda agent=recipient: self._team_manager.wake_member(agent))
        except JournalUnavailableError as exc:
            return ToolResult(f"Message not sent: MewCode could not journal it ({exc}).", True)
        except CommitError as exc:
            return ToolResult(f"Message delivery not confirmed: {exc}", True, outcome="unknown")
        except (OSError, sqlite3.Error, ValueError) as exc:
            return ToolResult(f"Message delivery failed: {exc}", True)
        return ToolResult(output)

    def _delivery_targets(
        self, mailbox: Mailbox, team_name: str, msg: MailboxMessage,
        digest: str, member_ids: list[str], unavailable: str,
    ) -> list[str] | ToolResult:
        """Resolve the original recipients within the same transaction as delivery."""
        board = mailbox.db.board_id()
        original = current_retry_ref()
        delivered = mailbox.delivery_recipients(msg.id)
        if original:
            if (original.get("team") != team_name
                    or original.get("message") != msg.id
                    or original.get("board", board) != board
                    or original.get("digest", digest) != digest):
                return _uncertain_delivery()
            targets = original.get("recipients")
            if not isinstance(targets, list) or not all(isinstance(r, str) for r in targets):
                return _uncertain_delivery()
        elif delivered or original is not None:
            # Individual receipts prove only a lower bound on the original roster.
            targets = sorted(delivered)
        else:
            targets = member_ids
        record_effect_ref({
            "team": team_name, "message": msg.id, "recipients": targets,
            "board": board, "digest": digest,
            "prior_delivery": bool(delivered or original is not None),
        })
        previous = mailbox.db.result(self.name, msg.operation_key, digest)
        if previous is not None:
            return ToolResult(previous + " Earlier recipients did not get it twice.")
        if original is not None or delivered:
            if not original or not delivered.issubset(targets):
                return _uncertain_delivery()
            # Pre-SQLite senders recorded no board. Require evidence
            # linking their message to this team before filling gaps.
            if "board" not in original and not delivered:
                return _uncertain_delivery()
            missing = set(targets) - delivered
            if missing and (unavailable or not missing.issubset(member_ids)):
                return _uncertain_delivery()
            return targets
        return ToolResult(unavailable, True) if unavailable else member_ids

    async def recover_operation(
        self,
        idempotency_key: str,
        effect_ref: Mapping[str, Any] | None,
    ) -> RecoveredResult | None:
        """Read a committed result, or check each delivery for a legacy call."""

        if not effect_ref:
            return None
        team_name = effect_ref.get("team")
        message_id = effect_ref.get("message")
        recipients = effect_ref.get("recipients")
        if (
            not isinstance(team_name, str)
            or not isinstance(message_id, str)
            or not isinstance(recipients, list)
            or not all(isinstance(r, str) for r in recipients)
        ):
            return None
        mailbox = self._team_manager.get_mailbox(team_name)
        if mailbox is None:
            return None
        board, digest = effect_ref.get("board"), effect_ref.get("digest")
        if isinstance(board, str) and isinstance(digest, str):
            with mailbox.db.transaction(write=False):
                if mailbox.db.board_id() != board:
                    return None
                output = mailbox.db.result(self.name, idempotency_key, digest)
                if output is not None:
                    return RecoveredResult(output, False, "SendMessage · 已恢复投递结果")
                if effect_ref.get("prior_delivery"):
                    return None
                return RecoveredResult("Message delivery did not commit. It was not sent again.",
                                       True, "SendMessage · 未提交，未重试")
        # Legacy senders could publish only part of a broadcast.
        found: dict[str, bool | None] = {}
        for recipient in recipients:
            try:
                found[recipient] = mailbox.delivered(recipient, message_id)
            except (OSError, ValueError):
                found[recipient] = None
        delivered = [r for r, ok in found.items() if ok is True]
        missing = [r for r, ok in found.items() if ok is False]
        unknown = [r for r, ok in found.items() if ok is None]
        if len(delivered) == len(recipients):
            return RecoveredResult(
                content=(
                    "[Recovered from the team mailbox: this message had been "
                    f"delivered to all {len(recipients)} recipient(s) before MewCode "
                    "was interrupted. It was not sent again.]"
                ),
                is_error=False,
                notice=f"SendMessage · 中断前已送达 {len(recipients)} 个收件人",
            )
        if len(missing) == len(recipients):
            return RecoveredResult(
                content=(
                    "MewCode was interrupted while SendMessage ran. No recipient's "
                    "mailbox has the message, so it was not delivered and was not "
                    "sent again; send it again if it is still needed."
                ),
                is_error=True,
                notice="SendMessage · 中断前未送达",
            )
        parts = []
        if delivered:
            parts.append(f"delivered to {', '.join(delivered)}")
        if missing:
            parts.append(f"not delivered to {', '.join(missing)}")
        if unknown:
            parts.append(f"unknown for {', '.join(unknown)} (no mailbox to check)")
        return RecoveredResult(
            content=(
                "MewCode was interrupted while SendMessage ran; the message was "
                + "; ".join(parts)
                + ". It was not sent again. Repeating this exact call reuses the "
                "same message id, so recipients that already have it do not get it "
                "twice."
            ),
            is_error=True,
            notice="SendMessage · 中断前只送达了部分收件人",
            outcome="unknown",
        )


def _uncertain_delivery() -> ToolResult:
    return ToolResult(
        "Cannot verify the original recipients. No new messages were sent. "
        "Check the original delivery before sending again.",
        True, outcome="unknown",
    )


def _repeat_note(already: int) -> str:
    if not already:
        return ""
    return (
        f" {already} recipient(s) already had it from an earlier attempt of this "
        "operation and did not get it twice."
    )
