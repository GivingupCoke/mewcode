from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, NotRequired, TypedDict

from langchain.agents.middleware import AgentState

RUNTIME_NOTIFICATION_MESSAGE_KEY = "mewcode_runtime_notification"


class ToolExecutionEvent(TypedDict):
    """Checkpoint-safe summary of one MewCode tool execution."""

    tool_call_id: str
    tool_name: str
    output_preview: str
    is_error: bool
    elapsed: float
    phase: Literal["rejected", "completed"]


class PreparedToolCall(TypedDict):
    """Checkpoint-safe result of validation, Hooks, and policy evaluation."""

    tool_call_id: str
    internal_call_id: NotRequired[str]
    call_index: NotRequired[int]
    tool_name: str
    arguments: dict[str, Any]
    status: Literal["ready", "approval", "input", "plan", "rejected"]
    reason: str
    description: str
    allow_session: bool
    allow_always: bool
    input_payload: dict[str, Any]
    batch_index: int
    execution_context: dict[str, Any] | None


class MewCodeState(AgentState[Any]):
    """Persistent state owned by the LangGraph runtime."""

    model_call_count: int
    tool_events: Annotated[list[ToolExecutionEvent], operator.add]
    prepared_calls: dict[str, PreparedToolCall]
    prepared_batch_id: str
    interrupt_responses: dict[str, Any]
