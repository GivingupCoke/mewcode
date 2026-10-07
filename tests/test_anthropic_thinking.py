from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from mewcode.client import AnthropicClient
from mewcode.conversation import ConversationManager


class _EmptyStream:
    async def __aenter__(self) -> _EmptyStream:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    def __aiter__(self) -> _EmptyStream:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration

    async def get_final_message(self) -> Any:
        return SimpleNamespace(
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
        )


@pytest.mark.asyncio
async def test_direct_anthropic_client_uses_adaptive_thinking_for_sonnet_46(
) -> None:
    captured: dict[str, Any] = {}

    class _Messages:
        def stream(self, **kwargs: Any) -> _EmptyStream:
            captured.update(kwargs)
            return _EmptyStream()

    client = object.__new__(AnthropicClient)
    client.model = "claude-sonnet-4-6"
    client.thinking = True
    client.max_output_tokens = 8192
    cast(Any, client)._client = SimpleNamespace(messages=_Messages())

    conversation = ConversationManager()
    conversation.add_user_message("inspect")
    _events = [event async for event in client.stream(conversation)]

    assert captured["thinking"] == {"type": "adaptive"}
