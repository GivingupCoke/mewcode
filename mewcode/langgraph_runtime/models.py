"""LangChain chat-model construction from MewCode provider configuration."""

from __future__ import annotations

from functools import cached_property
from typing import Any

import anthropic
import httpx
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI

from mewcode.config import ProviderConfig
from mewcode.model_capabilities import (
    AnthropicThinkingConfigurationError,
    anthropic_thinking_config,
)


class ModelConfigurationError(ValueError):
    """Raised when a provider cannot be represented by a LangChain model."""


class _HashableTimeout(anthropic.Timeout):
    """The Anthropic SDK's own timeout type, usable as an ``lru_cache`` key.

    The Anthropic SDK is built on ``httpx2`` and does not convert the legacy
    ``httpx.Timeout`` (the OpenAI SDK does), so passing one breaks every
    request. langchain-anthropic also builds its HTTP clients through
    ``functools.lru_cache`` factories, which require a hashable ``timeout``;
    the SDK ``Timeout`` defines ``__eq__`` without ``__hash__``.
    """

    def __hash__(self) -> int:
        return hash((self.connect, self.read, self.write, self.pool))


class _InteractiveChatAnthropic(ChatAnthropic):
    """Use per-phase HTTP deadlines without a total streaming deadline."""

    @cached_property
    def _client_params(self) -> dict[str, Any]:
        params = dict(super()._client_params)
        params["timeout"] = _HashableTimeout(
            connect=10.0,
            read=None,
            write=30.0,
            pool=30.0,
        )
        return params


def _anthropic_thinking(config: ProviderConfig) -> dict[str, Any] | None:
    try:
        return anthropic_thinking_config(
            config.model,
            enabled=config.thinking,
            max_output_tokens=config.get_max_output_tokens(),
        )
    except AnthropicThinkingConfigurationError as error:
        raise ModelConfigurationError(str(error)) from error


def create_langchain_chat_model(config: ProviderConfig) -> BaseChatModel:
    """Build the official LangChain integration for a MewCode provider.

    Official OpenAI providers keep the Responses API used by MewCode's current
    client. OpenAI-compatible endpoints are pinned to Chat Completions because
    they do not necessarily implement the OpenAI Responses API.
    """

    if config.protocol not in {"anthropic", "openai", "openai-compat"}:
        raise ModelConfigurationError(f"Unsupported protocol: {config.protocol}")

    api_key = config.resolve_api_key()
    if not api_key:
        raise ModelConfigurationError(
            f"{config.protocol} API key not found. Set it in "
            "~/.mewcode/providers.yaml or the provider environment variable."
        )

    common: dict[str, Any] = {
        "model": config.model,
        "api_key": api_key,
        "base_url": config.base_url or None,
        "max_tokens": config.get_max_output_tokens(),
        "streaming": True,
        "stream_usage": True,
    }
    if config.protocol == "openai":
        return ChatOpenAI(
            **common,
            timeout=httpx.Timeout(
                connect=10.0, read=None, write=30.0, pool=30.0
            ),
            use_responses_api=True,
        )
    if config.protocol == "openai-compat":
        return ChatOpenAI(
            **common,
            timeout=httpx.Timeout(
                connect=10.0, read=None, write=30.0, pool=30.0
            ),
            use_responses_api=False,
        )
    if config.protocol == "anthropic":
        return _InteractiveChatAnthropic(
            **common,
            thinking=_anthropic_thinking(config),
        )
    raise AssertionError("validated provider protocol was not handled")


__all__ = ["ModelConfigurationError", "create_langchain_chat_model"]
