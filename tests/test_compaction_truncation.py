"""压缩摘要被截断时，客户端必须如实报告，压缩必须保留原历史。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from openai import AsyncOpenAI

from mewcode.client import OpenAIClient, OpenAICompatClient
from mewcode.config import ProviderConfig
from mewcode.context.manager import CompactEvent, auto_compact
from mewcode.conversation import ConversationManager, Message
from mewcode.tools.base import StreamEnd, TextDelta

_SUMMARY = "<analysis>草稿</analysis>\n<summary>1. 主要请求：重构登录"
_COMPLETE_SUMMARY = _SUMMARY + "\n2. 当前工作：写测试</summary>"


def _sse(events: list[dict[str, Any]]) -> str:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"


def _chat_chunk(**choice: Any) -> dict[str, Any]:
    return {
        "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
        "choices": [{"index": 0, **choice}],
    }


def _chat_usage() -> dict[str, Any]:
    return {
        "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
        "choices": [], "usage": {"prompt_tokens": 9000, "completion_tokens": 8192, "total_tokens": 17192},
    }


def _chat_stream(text: str, finish_reason: str, *, usage: bool = True) -> list[dict[str, Any]]:
    events = [
        _chat_chunk(delta={"role": "assistant", "content": text}, finish_reason=None),
        _chat_chunk(delta={}, finish_reason=finish_reason),
    ]
    return events + ([_chat_usage()] if usage else [])


def _response(status: str, reason: str | None = None) -> dict[str, Any]:
    return {
        "id": "r", "object": "response", "created_at": 0, "model": "m", "status": status,
        "output": [], "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
        "incomplete_details": {"reason": reason} if reason else None,
        "usage": {
            "input_tokens": 9000, "output_tokens": 8192, "total_tokens": 17192,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
    }


def _responses_stream(text: str, final_type: str, final: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"type": "response.output_text.delta", "item_id": "i", "output_index": 0,
         "content_index": 0, "delta": text, "sequence_number": 1, "logprobs": []},
        {"type": final_type, "response": final, "sequence_number": 2},
    ]


def _client(cls: type, events: list[dict[str, Any]]) -> Any:
    protocol = "openai-compat" if cls is OpenAICompatClient else "openai"
    client = cls(ProviderConfig(name="p", protocol=protocol, model="m", api_key="k", base_url="http://test/v1"))

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_sse(events), headers={"content-type": "text/event-stream"})

    client._client = AsyncOpenAI(
        api_key="k", base_url="http://test/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(serve)),
    )
    return client


async def _stream(client: Any) -> tuple[str, list[StreamEnd]]:
    conversation = ConversationManager()
    conversation.add_user_message("hi")
    text, ends = "", []
    async for event in client.stream(conversation):
        if isinstance(event, TextDelta):
            text += event.text
        elif isinstance(event, StreamEnd):
            ends.append(event)
    return text, ends


def _long_conversation() -> ConversationManager:
    conversation = ConversationManager()
    for index in range(40):
        conversation.add_user_message(f"请求 {index} " + "x" * 3000)
        conversation.history.append(Message(role="assistant", content=f"回答 {index} " + "y" * 3000))
    return conversation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "events", "expected"),
    [
        pytest.param(OpenAICompatClient, _chat_stream(_SUMMARY, "length"), "max_tokens", id="compat-length"),
        pytest.param(OpenAICompatClient, _chat_stream(_SUMMARY, "stop"), "end_turn", id="compat-stop"),
        pytest.param(
            OpenAICompatClient, _chat_stream(_SUMMARY, "stop", usage=False), "end_turn",
            id="compat-stop-without-usage",
        ),
        pytest.param(
            OpenAIClient,
            _responses_stream(_SUMMARY, "response.incomplete", _response("incomplete", "max_output_tokens")),
            "max_output_tokens", id="responses-incomplete",
        ),
        pytest.param(
            OpenAIClient, _responses_stream(_SUMMARY, "response.completed", _response("completed")),
            "end_turn", id="responses-completed",
        ),
    ],
)
async def test_stream_reports_the_real_stop_reason_once(
    cls: type, events: list[dict[str, Any]], expected: str
) -> None:
    text, ends = await _stream(_client(cls, events))

    assert text == _SUMMARY
    assert [end.stop_reason for end in ends] == [expected]


@pytest.mark.asyncio
async def test_compat_stream_keeps_usage_on_the_single_end_event() -> None:
    _, ends = await _stream(_client(OpenAICompatClient, _chat_stream(_SUMMARY, "stop")))

    assert (ends[0].input_tokens, ends[0].output_tokens) == (9000, 8192)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cls", "events"),
    [
        pytest.param(OpenAICompatClient, _chat_stream(_SUMMARY, "length"), id="compat"),
        pytest.param(
            OpenAIClient,
            _responses_stream(_SUMMARY, "response.incomplete", _response("incomplete", "max_output_tokens")),
            id="responses",
        ),
    ],
)
async def test_truncated_summary_keeps_the_original_history(
    tmp_path: Path, cls: type, events: list[dict[str, Any]]
) -> None:
    conversation = _long_conversation()
    original = list(conversation.history)

    result = await auto_compact(
        conversation, _client(cls, events), 200_000, tmp_path, protocol="openai", manual=True
    )

    assert result == "摘要生成失败：输出被截断，原历史已保留"
    assert conversation.history == original


@pytest.mark.asyncio
async def test_complete_compat_summary_without_usage_still_compacts(tmp_path: Path) -> None:
    conversation = _long_conversation()
    client = _client(OpenAICompatClient, _chat_stream(_COMPLETE_SUMMARY, "stop", usage=False))

    result = await auto_compact(conversation, client, 200_000, tmp_path, protocol="openai", manual=True)

    assert isinstance(result, CompactEvent)
    assert "当前工作：写测试" in conversation.history[0].content
    assert "<analysis>" not in conversation.history[0].content
