"""UI-facing events emitted by the MewCode runtime.

These values are transport objects only.  LangGraph checkpoints persist the
interrupt payload and graph state; asyncio primitives deliberately never cross
this boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, TypeAlias

from mewcode.context import CompactBoundary


@dataclass(frozen=True)
class StreamText:
    text: str


@dataclass(frozen=True)
class ThinkingText:
    text: str


@dataclass(frozen=True)
class RetryEvent:
    reason: str
    wait: float = 0.0


@dataclass(frozen=True)
class ToolUseEvent:
    tool_name: str
    tool_id: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolActivityEvent:
    tool_id: str
    message: str = ""


@dataclass(frozen=True)
class ToolResultEvent:
    tool_id: str
    tool_name: str
    output: str
    is_error: bool
    elapsed: float


@dataclass(frozen=True)
class TurnComplete:
    turn: int


@dataclass(frozen=True)
class LoopComplete:
    total_turns: int


@dataclass(frozen=True)
class UsageEvent:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ModelUsageEvent:
    """Usage of one model call.

    ``input_tokens`` excludes cached prompt tokens, as elsewhere in MewCode, so
    the full prompt is ``input_tokens + cache_read + cache_creation``.
    """

    input_tokens: int
    output_tokens: int
    cache_read: int = 0
    cache_creation: int = 0


@dataclass(frozen=True)
class ErrorEvent:
    message: str


@dataclass(frozen=True)
class CompactNotification:
    before_tokens: int
    message: str
    boundary: CompactBoundary | None = None


@dataclass(frozen=True)
class HookEvent:
    hook_id: str
    event: str
    output: str
    success: bool


class PermissionResponse(Enum):
    ALLOW = "allow"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"
    ALLOW_ALWAYS = "allow_always"


@dataclass(frozen=True)
class PermissionRequest:
    request_id: str
    tool_name: str
    description: str
    arguments: dict[str, Any]
    allow_session: bool = False
    allow_always: bool = True


@dataclass(frozen=True)
class AskUserEvent:
    request_id: str
    questions: list[dict[str, Any]]


@dataclass(frozen=True)
class PlanApprovalRequest:
    request_id: str
    plan_path: str
    plan_content: str


RuntimeEvent: TypeAlias = (
    StreamText
    | ThinkingText
    | RetryEvent
    | ToolUseEvent
    | ToolActivityEvent
    | ToolResultEvent
    | TurnComplete
    | LoopComplete
    | UsageEvent
    | ModelUsageEvent
    | ErrorEvent
    | PermissionRequest
    | AskUserEvent
    | PlanApprovalRequest
    | CompactNotification
    | HookEvent
)


__all__ = [
    "AskUserEvent",
    "CompactNotification",
    "ErrorEvent",
    "HookEvent",
    "LoopComplete",
    "ModelUsageEvent",
    "PermissionRequest",
    "PermissionResponse",
    "PlanApprovalRequest",
    "RetryEvent",
    "RuntimeEvent",
    "StreamText",
    "ThinkingText",
    "ToolActivityEvent",
    "ToolResultEvent",
    "ToolUseEvent",
    "TurnComplete",
    "UsageEvent",
]
