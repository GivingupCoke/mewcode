"""Test helpers for exercising the LangChain runtime with scripted clients."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
from mewcode.langgraph_runtime.streaming import langchain_messages_to_conversation
from mewcode.tools.base import StreamEnd, TextDelta, ThinkingDelta, ToolCallComplete


class ScriptedChatModel:
    """Expose an existing scripted ``LLMClient`` as a LangChain chat model."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.tools: list[dict[str, Any]] = []

    def bind(self, **kwargs: Any) -> ScriptedChatModel:
        del kwargs
        return self

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        del kwargs
        self.tools = [self._tool_schema(tool) for tool in tools]
        return self

    async def ainvoke(self, messages: Any, **kwargs: Any) -> AIMessage:
        del kwargs
        conversation, system = langchain_messages_to_conversation(list(messages))
        text: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        input_tokens = 0
        output_tokens = 0
        stop_reason = "end_turn"
        async for event in self.client.stream(
            conversation,
            system=system,
            tools=self.tools or None,
        ):
            if isinstance(event, (TextDelta, ThinkingDelta)):
                text.append(event.text)
            elif isinstance(event, ToolCallComplete):
                tool_calls.append(
                    {
                        "id": event.tool_id,
                        "name": event.tool_name,
                        "args": event.arguments,
                    }
                )
            elif isinstance(event, StreamEnd):
                input_tokens = event.input_tokens
                output_tokens = event.output_tokens
                stop_reason = event.stop_reason
        return AIMessage(
            content="".join(text),
            tool_calls=tool_calls,
            response_metadata={"stop_reason": stop_reason},
            usage_metadata={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            },
        )

    @staticmethod
    def _tool_schema(tool: Any) -> dict[str, Any]:
        if isinstance(tool, dict):
            return dict(tool)
        args_schema = getattr(tool, "args_schema", None)
        schema = (
            args_schema.model_json_schema()
            if args_schema is not None and hasattr(args_schema, "model_json_schema")
            else {"type": "object", "properties": {}}
        )
        return {
            "name": str(getattr(tool, "name", "")),
            "description": str(getattr(tool, "description", "")),
            "input_schema": schema,
        }


def Agent(
    client: Any = None,
    registry: Any = None,
    protocol: str = "anthropic",
    **kwargs: Any,
) -> LangChainRuntimeAgent:
    """Construct the production runtime around a scripted legacy client."""

    model = kwargs.pop("model", None) or ScriptedChatModel(client)
    checkpointer = kwargs.pop("checkpointer", None) or InMemorySaver()
    return LangChainRuntimeAgent(
        model=model,
        client=client,
        registry=registry,
        protocol=protocol,
        checkpointer=checkpointer,
        **kwargs,
    )


__all__ = ["Agent", "ScriptedChatModel"]
