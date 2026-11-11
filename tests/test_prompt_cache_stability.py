"""The system prompt must stay byte-identical between model calls of one run.

Providers such as DeepSeek, OpenAI and Anthropic only reuse cached prompt
tokens for an identical prefix.  The system message is the start of every
request, so anything in it that changes per call (for example a clock with
seconds) makes the tool schemas and the whole conversation history after it
miss the cache on every call.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from langchain_core.messages import AIMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel

import mewcode.prompts as prompts
from mewcode.conversation import ConversationManager
from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
from mewcode.permissions import Decision
from mewcode.prompts import build_environment_context, build_system_prompt
from mewcode.tools import ToolRegistry
from mewcode.tools.base import Tool, ToolResult


class _TickingClock(datetime):
    """``datetime`` whose ``now()`` moves forward one second per call, same day."""

    _current = datetime(2026, 11, 3, 10, 0, 0)

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206 - mirrors datetime.now
        del tz
        value = cls._current
        cls._current = value + timedelta(seconds=1)
        return value


@pytest.fixture
def ticking_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    _TickingClock._current = datetime(2026, 11, 3, 10, 0, 0)
    monkeypatch.setattr(prompts, "datetime", _TickingClock)


class _Params(BaseModel):
    value: int


class _ReadTool(Tool):
    name = "Read"
    description = "read"
    params_model = _Params
    category = "read"

    async def execute(self, params: _Params) -> ToolResult:
        return ToolResult(f"read:{params.value}")


class _AllowAll:
    mode = "default"
    plan_file_path = ""

    def check(self, tool: Tool, arguments: dict[str, Any]) -> Decision:
        del tool, arguments
        return Decision("allow", "test")


class _RecordingModel:
    """First call requests a tool, second call answers; records each request."""

    def __init__(self) -> None:
        self.requests: list[list[Any]] = []

    def bind(self, **kwargs):
        del kwargs
        return self

    def bind_tools(self, tools, **kwargs):
        del tools, kwargs
        return self

    async def ainvoke(self, messages, **kwargs):
        del kwargs
        self.requests.append(list(messages))
        if len(self.requests) == 1:
            return AIMessage(
                content="",
                tool_calls=[{"id": "call-1", "name": "Read", "args": {"value": 1}}],
            )
        return AIMessage(content="done")


def _system_text(request: list[Any]) -> str:
    systems = [message for message in request if isinstance(message, SystemMessage)]
    assert len(systems) == 1
    return str(systems[0].content)


def test_environment_context_does_not_change_within_a_day(ticking_clock: None) -> None:
    first = build_environment_context("/work")
    second = build_environment_context("/work")

    assert first == second
    assert "/work" in first


def test_system_prompt_does_not_change_within_a_day(ticking_clock: None) -> None:
    first = build_system_prompt(work_dir="/work")

    assert build_system_prompt(work_dir="/work") == first
    assert "Date: 2026-11-03" in first


@pytest.mark.asyncio
async def test_consecutive_model_calls_send_identical_system_prompt(
    ticking_clock: None,
) -> None:
    registry = ToolRegistry()
    registry.register(_ReadTool())
    model = _RecordingModel()
    runtime = LangChainRuntimeAgent(
        model=model,
        registry=registry,
        protocol="openai",
        permission_checker=_AllowAll(),  # type: ignore[arg-type]
        checkpointer=InMemorySaver(),
        session_id="prompt-cache-stability",
    )
    conversation = ConversationManager()
    conversation.add_user_message("read")

    [event async for event in runtime.run(conversation)]

    assert len(model.requests) == 2
    assert _system_text(model.requests[0]) == _system_text(model.requests[1])
