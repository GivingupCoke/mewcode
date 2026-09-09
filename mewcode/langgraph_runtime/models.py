"""LangChain chat-model construction from MewCode provider configuration."""

from __future__ import annotations

import re
from typing import Any

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI

from mewcode.config import ProviderConfig


class ModelConfigurationError(ValueError):
    """Raised when a provider cannot be represented by a LangChain model."""


_ANTHROPIC_MODEL_VERSION = re.compile(
    r"^claude-(?P<family>opus|sonnet)-(?P<major>\d+)"
    r"(?:-(?P<minor>\d+))?(?:-|$)"
)


def _supports_adaptive_thinking(model: str) -> bool:
    match = _ANTHROPIC_MODEL_VERSION.match(model.lower())
    if match is None:
        return False
    family = match.group("family")
    major = int(match.group("major"))
    if major >= 5:
        return True
    minor_text = match.group("minor")
    if family != "opus" or major != 4 or minor_text is None:
        return False
    # Anthropic date suffixes are also numeric (for example 20250514), so only
    # short version components may identify Opus 4.6+ here.
    minor = int(minor_text)
    return 6 <= minor < 100


def _anthropic_thinking(config: ProviderConfig) -> dict[str, Any] | None:
    if not config.thinking:
        return None
    if _supports_adaptive_thinking(config.model):
        return {"type": "adaptive"}

    max_tokens = config.get_max_output_tokens()
    if max_tokens <= 1024:
        raise ModelConfigurationError(
            "Anthropic max_output_tokens must be greater than 1024 when "
            "thinking is enabled for a model without adaptive thinking."
        )
    return {"type": "enabled", "budget_tokens": max_tokens - 1}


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
            ".mewcode/config.yaml or the provider environment variable."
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
        return ChatOpenAI(**common, use_responses_api=True)
    if config.protocol == "openai-compat":
        return ChatOpenAI(**common, use_responses_api=False)
    if config.protocol == "anthropic":
        return ChatAnthropic(**common, thinking=_anthropic_thinking(config))
    raise AssertionError("validated provider protocol was not handled")


__all__ = ["ModelConfigurationError", "create_langchain_chat_model"]
