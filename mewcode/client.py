from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from typing import Any, AsyncIterator

from anthropic import AsyncAnthropic
from anthropic import Timeout as AnthropicTimeout
import httpx
from openai import APIStatusError, AsyncOpenAI

from mewcode.config import ProviderConfig
from mewcode.conversation import ConversationManager
from mewcode.model_capabilities import anthropic_thinking_config
from mewcode.serialization import (
    build_anthropic_messages,
    build_chat_completion_messages,
    build_openai_input,
)
from mewcode.tools.base import (
    StreamEnd,
    StreamEvent,
    TextDelta,
    ThinkingComplete,
    ThinkingDelta,
    ToolCallComplete,
    ToolCallDelta,
    ToolCallStart,
)


# 限制自动拉取模型元数据的超时时间，防止慢响应或挂起的
# /v1/models 端点拖延启动。超时后降级为 None（即"未知"），
# 由下一层 context window 解析逻辑接管。
MODEL_FETCH_TIMEOUT = 3.0
INTERACTIVE_HTTP_TIMEOUT: Any = httpx.Timeout(
    connect=10.0,
    read=None,
    write=30.0,
    pool=30.0,
)
# Anthropic SDK 基于 httpx2，且不会像 OpenAI SDK 那样转换旧的 httpx.Timeout；
# 传入 httpx.Timeout 会让每个请求在建立连接时失败，因此使用 SDK 自己的类型。
ANTHROPIC_INTERACTIVE_HTTP_TIMEOUT: Any = AnthropicTimeout(
    connect=10.0,
    read=None,
    write=30.0,
    pool=30.0,
)


_EPHEMERAL = {"type": "ephemeral"}


def _mark_last_user_tail_for_cache(messages: list[dict[str, Any]]) -> None:
    """给最后一条 user 消息的最后一个 block 附加 cache_control。

    会原地修改 `messages`。Anthropic 会缓存到（且包含）这个 block 为止的前缀；
    后续请求只要前缀逐字节相同，缓存命中的 token 只需支付 10% 的费用。
    仅适用于 Anthropic 协议的消息。
    """
    if not messages:
        return
    # 从后往前找到最后一条 user 角色消息；assistant 尾部不能锚定 cache。
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            # 把字符串 content 升级为 block 形式，以便附加 cache_control。
            msg["content"] = [{
                "type": "text",
                "text": content,
                "cache_control": _EPHEMERAL,
            }]
        elif isinstance(content, list) and content:
            last = content[-1]
            if isinstance(last, dict):
                last["cache_control"] = _EPHEMERAL
        return


def _mark_last_tool_for_cache(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """返回一个浅拷贝的 tools 列表，并在最后一个 tool 上标记 cache_control。

    tool schema 在多轮对话之间是稳定的，因此标记列表尾部即可缓存整个 tool block。
    我们不直接修改调用方传入的列表，因为这些 tool schema 往往是注册表里的
    模块级单例。
    """
    if not tools:
        return tools
    marked = list(tools)
    last = dict(marked[-1])
    last["cache_control"] = _EPHEMERAL
    marked[-1] = last
    return marked


class LLMError(Exception):
    pass


class AuthenticationError(LLMError):
    pass


class RateLimitError(LLMError):


    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class NetworkError(LLMError):
    pass


class LLMClient(ABC):
    @abstractmethod
    async def stream(
        self,
        conversation: ConversationManager,
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        yield TextDelta("")

    def set_max_output_tokens(self, tokens: int) -> None:
        pass

    async def fetch_model_context_window(self) -> int | None:
        return None

    async def close(self) -> None:
        pass


def _metadata_context_window(info: Any) -> int | None:
    """只读取明确的上下文容量字段，不把输出 token 上限当成上下文容量。"""
    if not isinstance(info, dict):
        return None
    for field in ("context_window", "context_length", "max_input_tokens"):
        window = info.get(field)
        if type(window) is int and window > 0:
            return window
    return None


async def _fetch_openai_context_window(client: AsyncOpenAI, model: str) -> int | None:
    """查询详情；详情不可用或不含容量时，在模型列表中精确匹配 ID。"""
    metadata_client = client.with_options(max_retries=0, timeout=MODEL_FETCH_TIMEOUT)
    try:
        response = await metadata_client.models.with_raw_response.retrieve(model)
        # 原始 JSON 保留字段类型，避免 SDK 将 true 或字符串强制转成整数。
        info = response.http_response.json()
        if isinstance(info, dict) and info.get("id") == model:
            window = _metadata_context_window(info)
            if window is not None:
                return window
    except APIStatusError as exc:
        if exc.status_code not in (404, 405, 501):
            return None
    except Exception:
        return None

    try:
        response = await metadata_client.models.with_raw_response.list()
        listing = response.http_response.json()
        data = listing.get("data") if isinstance(listing, dict) else None
        if isinstance(data, list):
            for info in data:
                if isinstance(info, dict) and info.get("id") == model:
                    return _metadata_context_window(info)
    except Exception:
        return None
    return None


class AnthropicClient(LLMClient):
    def __init__(self, config: ProviderConfig) -> None:
        self.model = config.model
        self.thinking = config.thinking
        self.max_output_tokens = config.get_max_output_tokens()
        api_key = config.resolve_api_key()
        if not api_key:
            raise AuthenticationError(
                "Anthropic API key not found. "
                "Set it in ~/.mewcode/providers.yaml or via ANTHROPIC_API_KEY env var."
            )
        self._client = AsyncAnthropic(
            api_key=api_key,
            base_url=config.base_url,
            timeout=ANTHROPIC_INTERACTIVE_HTTP_TIMEOUT,
        )

    def set_max_output_tokens(self, tokens: int) -> None:
        self.max_output_tokens = tokens

    async def fetch_model_context_window(self) -> int | None:
        """查询 max_input_tokens；禁用重试，缺失或失败时回退。"""
        try:
            metadata_client = self._client.with_options(
                max_retries=0, timeout=MODEL_FETCH_TIMEOUT
            )
            response = await metadata_client.models.with_raw_response.retrieve(self.model)
            info = response.http_response.json()
            if not isinstance(info, dict) or info.get("id") != self.model:
                return None
            window = info.get("max_input_tokens")
            if type(window) is int and window > 0:
                return window
            return None
        except Exception:
            return None

    async def close(self) -> None:
        await self._client.close()

    async def stream(
        self,
        conversation: ConversationManager,
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        import anthropic as _anthropic

        messages = build_anthropic_messages(conversation.get_messages())

        # 在最长稳定前缀上标记 prompt cache 断点：system、tools
        # 以及最后一条 user 消息的尾部。Anthropic 会缓存到每个断点，
        # 并在下次请求时按字节比对——context.manager 中的
        # ContentReplacementState 保证断点之后的 tool_result 内容保持稳定。
        _mark_last_user_tail_for_cache(messages)

        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_output_tokens,
            "messages": messages,
        }
        if system:
            kwargs["system"] = [{
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},
            }]
        if tools:
            kwargs["tools"] = _mark_last_tool_for_cache(tools)

        thinking = anthropic_thinking_config(
            self.model,
            enabled=self.thinking,
            max_output_tokens=self.max_output_tokens,
        )
        if thinking is not None:
            kwargs["thinking"] = thinking

        current_tool_name = ""
        current_tool_id = ""
        json_accum = ""
        in_thinking = False
        thinking_accum = ""
        thinking_signature = ""

        try:
            async with self._client.messages.stream(**kwargs) as stream:
                async for event in stream:
                    if event.type == "content_block_start":
                        block = event.content_block
                        if block.type == "thinking":
                            in_thinking = True
                            thinking_accum = ""
                            thinking_signature = ""
                        elif block.type == "tool_use":
                            current_tool_name = block.name
                            current_tool_id = block.id
                            json_accum = ""
                            yield ToolCallStart(
                                tool_name=current_tool_name,
                                tool_id=current_tool_id,
                            )
                    elif event.type == "content_block_delta":
                        delta = event.delta
                        if delta.type == "text_delta":
                            yield TextDelta(text=delta.text)
                        elif delta.type == "thinking_delta":
                            thinking_accum += delta.thinking
                            yield ThinkingDelta(text=delta.thinking)
                        elif delta.type == "signature_delta":
                            thinking_signature = delta.signature
                        elif delta.type == "input_json_delta":
                            json_accum += delta.partial_json
                            yield ToolCallDelta(text=delta.partial_json)
                    elif event.type == "content_block_stop":
                        if in_thinking:
                            yield ThinkingComplete(
                                thinking=thinking_accum,
                                signature=thinking_signature,
                            )
                            in_thinking = False
                        if current_tool_name:
                            try:
                                args = json.loads(json_accum) if json_accum else {}
                            except json.JSONDecodeError:
                                args = {}
                            yield ToolCallComplete(
                                tool_id=current_tool_id,
                                tool_name=current_tool_name,
                                arguments=args,
                            )
                            current_tool_name = ""
                            current_tool_id = ""
                            json_accum = ""
                    elif event.type == "message_stop":
                        pass

                final = await stream.get_final_message()
                usage = final.usage
                yield StreamEnd(
                    stop_reason=final.stop_reason or "end_turn",
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read=getattr(usage, "cache_read_input_tokens", 0) or 0,
                    cache_creation=getattr(
                        usage, "cache_creation_input_tokens", 0
                    ) or 0,
                )

        except _anthropic.AuthenticationError as e:
            raise AuthenticationError(f"Invalid API key: {e}") from e
        except _anthropic.RateLimitError as e:
            retry = e.response.headers.get("retry-after") if e.response else None
            raise RateLimitError(
                f"Rate limited. {f'Retry after {retry}s.' if retry else 'Please wait.'}",
                retry_after=float(retry) if retry else None,
            ) from e
        except _anthropic.APIConnectionError as e:
            raise NetworkError(f"Network error: {e}") from e
        except _anthropic.APIStatusError as e:
            raise LLMError(f"API error ({e.status_code}): {e.message}") from e


class OpenAIClient(LLMClient):
    def __init__(self, config: ProviderConfig) -> None:
        self.model = config.model
        self.max_output_tokens = config.get_max_output_tokens()
        api_key = config.resolve_api_key()
        if not api_key:
            raise AuthenticationError(
                "OpenAI API key not found. "
                "Set it in ~/.mewcode/providers.yaml or via OPENAI_API_KEY env var."
            )
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=config.base_url,
            timeout=INTERACTIVE_HTTP_TIMEOUT,
        )

    def set_max_output_tokens(self, tokens: int) -> None:
        self.max_output_tokens = tokens

    async def fetch_model_context_window(self) -> int | None:
        return await _fetch_openai_context_window(self._client, self.model)

    async def close(self) -> None:
        await self._client.close()

    async def stream(
        self,
        conversation: ConversationManager,
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        import openai as _openai

        input_messages = build_openai_input(conversation.get_messages())

        kwargs: dict[str, Any] = {
            "model": self.model,
            "input": input_messages,
            "stream": True,
        }
        if system:
            kwargs["instructions"] = system
        if tools:
            kwargs["tools"] = tools

        current_tool_name = ""
        current_call_id = ""
        json_accum = ""

        try:
            response_stream = await self._client.responses.create(**kwargs)
            async for event in response_stream:
                if event.type == "response.output_text.delta":
                    yield TextDelta(text=event.delta)
                elif event.type == "response.function_call_arguments.delta":
                    if not current_tool_name:
                        current_tool_name = getattr(event, "name", "") or ""
                        current_call_id = getattr(event, "call_id", "") or ""
                        if current_tool_name:
                            yield ToolCallStart(
                                tool_name=current_tool_name,
                                tool_id=current_call_id,
                            )
                    json_accum += event.delta
                    yield ToolCallDelta(text=event.delta)
                elif event.type == "response.function_call_arguments.done":
                    if not current_tool_name:
                        current_tool_name = getattr(event, "name", "") or ""
                        current_call_id = getattr(event, "call_id", "") or ""
                    try:
                        args = json.loads(json_accum) if json_accum else {}
                    except json.JSONDecodeError:
                        args = {}
                    yield ToolCallComplete(
                        tool_id=current_call_id,
                        tool_name=current_tool_name,
                        arguments=args,
                    )
                    current_tool_name = ""
                    current_call_id = ""
                    json_accum = ""
                elif event.type == "response.output_item.added":
                    item = getattr(event, "item", None)
                    if item and getattr(item, "type", "") == "function_call":
                        current_tool_name = getattr(item, "name", "")
                        current_call_id = getattr(item, "call_id", "")
                        json_accum = ""
                        yield ToolCallStart(
                            tool_name=current_tool_name,
                            tool_id=current_call_id,
                        )
                elif event.type in ("response.completed", "response.incomplete"):
                    resp = getattr(event, "response", None)
                    usage = getattr(resp, "usage", None) if resp else None
                    # An incomplete response (for example max_output_tokens)
                    # must not be reported as a normal end of turn.
                    stop_reason = "end_turn"
                    if event.type == "response.incomplete":
                        details = getattr(resp, "incomplete_details", None)
                        stop_reason = getattr(details, "reason", None) or "incomplete"
                    # Responses API 通过 input_tokens_details.cached_tokens
                    # 暴露 cache 命中数，没有 creation 计数。注意这里的
                    # input_tokens *包含*了缓存 token，所以需要减去它们，
                    # 保持 input + cache_read 可加性，与 Anthropic 对齐。
                    details = getattr(usage, "input_tokens_details", None)
                    cache_read = getattr(details, "cached_tokens", 0) or 0
                    input_tokens = getattr(usage, "input_tokens", 0) or 0
                    yield StreamEnd(
                        stop_reason=stop_reason,
                        input_tokens=max(input_tokens - cache_read, 0),
                        output_tokens=getattr(usage, "output_tokens", 0) or 0,
                        cache_read=cache_read,
                        cache_creation=0,
                    )

        except _openai.AuthenticationError as e:
            raise AuthenticationError(f"Invalid API key: {e}") from e
        except _openai.RateLimitError as e:
            retry = None
            if hasattr(e, "response") and e.response is not None:
                retry = e.response.headers.get("retry-after")
            raise RateLimitError(
                f"Rate limited. {f'Retry after {retry}s.' if retry else 'Please wait.'}",
                retry_after=float(retry) if retry else None,
            ) from e
        except _openai.APIConnectionError as e:
            raise NetworkError(f"Network error: {e}") from e
        except _openai.APIStatusError as e:
            raise LLMError(f"API error ({e.status_code}): {e.message}") from e


# Chat Completions finish_reason -> 统一的 StreamEnd.stop_reason。
_CHAT_FINISH_REASONS = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
}


class OpenAICompatClient(LLMClient):
    """面向 OpenAI 兼容 provider 的客户端，使用 Chat Completions API。

    与面向较新的 Responses API（``/responses``）的 ``OpenAIClient`` 不同，
    本客户端使用受广泛支持的 Chat Completions 端点（``/chat/completions``），
    因此能兼容任何暴露 OpenAI 兼容接口的 provider（例如 vLLM、Ollama、
    Together、Azure OpenAI 等）。
    """

    def __init__(self, config: ProviderConfig) -> None:
        self.model = config.model
        self.max_output_tokens = config.get_max_output_tokens()
        api_key = config.resolve_api_key()
        if not api_key:
            raise AuthenticationError(
                "OpenAI-compatible API key not found. "
                "Set it in ~/.mewcode/providers.yaml or via OPENAI_API_KEY env var."
            )
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=config.base_url,
            timeout=INTERACTIVE_HTTP_TIMEOUT,
        )

    def set_max_output_tokens(self, tokens: int) -> None:
        self.max_output_tokens = tokens

    async def fetch_model_context_window(self) -> int | None:
        return await _fetch_openai_context_window(self._client, self.model)

    async def close(self) -> None:
        await self._client.close()

    @staticmethod
    def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把 tool schema 转换成 Chat Completions 格式。

        tool 注册表为 ``openai`` 系列输出的是 Responses API 风格的 dict::

            {"type": "function", "name": "...", "description": "...",
             "parameters": {...}}

        而 Chat Completions 要求把 name/description/parameters 嵌套在
        ``function`` 键下::

            {"type": "function", "function": {"name": "...",
             "description": "...", "parameters": {...}}}
        """
        converted: list[dict[str, Any]] = []
        for t in tools:
            converted.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters", t.get("input_schema", {})),
                },
            })
        return converted

    async def stream(
        self,
        conversation: ConversationManager,
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        import openai as _openai

        messages = build_chat_completion_messages(conversation.get_messages())

        # 如果有 system 消息则插入到消息列表头部。
        if system:
            messages = [{"role": "system", "content": system}] + messages

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_output_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            kwargs["tools"] = self._convert_tools(tools)

        # 用于累积 streaming tool call 的状态。Chat Completions 流按
        # tool_calls 列表中的位置索引下发 delta，我们按索引跟踪每个进行中的调用。
        active_calls: dict[int, dict[str, str]] = {}  # 索引 -> {id, name, args}
        finish_reason: str | None = None
        usage_input = usage_output = usage_cache_read = 0

        try:
            response = await self._client.chat.completions.create(**kwargs)
            async for chunk in response:
                if chunk.usage:
                    # 部分兼容 provider 通过 prompt_tokens_details.cached_tokens
                    # 上报 cache 命中数，大多数不上报（cache_read 保持 0）。
                    # prompt_tokens 包含了缓存 token，需要减去以保持
                    # input + cache_read 可加性。没有 provider 上报 creation 计数。
                    details = getattr(chunk.usage, "prompt_tokens_details", None)
                    usage_cache_read = getattr(details, "cached_tokens", 0) or 0
                    usage_input = max((chunk.usage.prompt_tokens or 0) - usage_cache_read, 0)
                    usage_output = chunk.usage.completion_tokens or 0
                if not chunk.choices:
                    # usage-only chunk（stream_options.include_usage）。
                    continue

                choice = chunk.choices[0]
                delta = choice.delta

                # --- 文本内容 ---
                if delta and delta.content:
                    yield TextDelta(text=delta.content)

                # --- tool call 增量 ---
                if delta and delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in active_calls:
                            active_calls[idx] = {"id": "", "name": "", "args": ""}
                        call = active_calls[idx]

                        if tc.id:
                            call["id"] = tc.id
                        if tc.function and tc.function.name:
                            call["name"] = tc.function.name
                            yield ToolCallStart(
                                tool_name=call["name"],
                                tool_id=call["id"],
                            )
                        if tc.function and tc.function.arguments:
                            call["args"] += tc.function.arguments
                            yield ToolCallDelta(text=tc.function.arguments)

                # --- 结束原因 ---
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
                if choice.finish_reason in ("tool_calls", "stop"):
                    if choice.finish_reason == "tool_calls":
                        for _idx, call in sorted(active_calls.items()):
                            try:
                                args = json.loads(call["args"]) if call["args"] else {}
                            except json.JSONDecodeError:
                                args = {}
                            yield ToolCallComplete(
                                tool_id=call["id"],
                                tool_name=call["name"],
                                arguments=args,
                            )
                        active_calls.clear()

            # 流正常结束后只发一次 StreamEnd。不依赖 usage chunk：不支持
            # stream_options 的 provider 不会发送它。finish_reason=length
            # 表示输出被截断，必须如实上报，不能报告为正常结束。
            if finish_reason is not None:
                yield StreamEnd(
                    stop_reason=_CHAT_FINISH_REASONS.get(finish_reason, finish_reason),
                    input_tokens=usage_input,
                    output_tokens=usage_output,
                    cache_read=usage_cache_read,
                    cache_creation=0,
                )

        except _openai.AuthenticationError as e:
            raise AuthenticationError(f"Invalid API key: {e}") from e
        except _openai.RateLimitError as e:
            retry = None
            if hasattr(e, "response") and e.response is not None:
                retry = e.response.headers.get("retry-after")
            raise RateLimitError(
                f"Rate limited. {f'Retry after {retry}s.' if retry else 'Please wait.'}",
                retry_after=float(retry) if retry else None,
            ) from e
        except _openai.APIConnectionError as e:
            raise NetworkError(f"Network error: {e}") from e
        except _openai.APIStatusError as e:
            raise LLMError(f"API error ({e.status_code}): {e.message}") from e


def create_client(config: ProviderConfig) -> LLMClient:
    if config.protocol == "anthropic":
        return AnthropicClient(config)
    elif config.protocol == "openai":
        return OpenAIClient(config)
    elif config.protocol == "openai-compat":
        return OpenAICompatClient(config)
    raise ValueError(f"Unknown protocol: {config.protocol}")


async def resolve_context_window(config: ProviderConfig) -> None:
    """三种协议均尝试查询服务端容量，成功后缓存到当前 provider。

    查询整体限时 MODEL_FETCH_TIMEOUT，失败时回退到内置映射 / 默认值。
    手动配置优先，查询用的临时客户端总会关闭；任务取消仍正常传播。
    """
    # 配置中显式指定的 window 在 get_context_window() 中优先级最高，
    # 上次调用已缓存的值也不需要重新拉取——直接跳过网络请求。
    if config.context_window > 0 or config._fetched_context_window > 0:
        return
    try:
        client = create_client(config)
    except Exception:
        return
    try:
        window = await asyncio.wait_for(
            client.fetch_model_context_window(), timeout=MODEL_FETCH_TIMEOUT
        )
        if window is not None:
            config.set_fetched_context_window(window)
    except Exception:
        pass
    finally:
        try:
            await client.close()
        except Exception:
            pass
