from __future__ import annotations

import pytest
from langchain_anthropic import ChatAnthropic
from langchain_openai import ChatOpenAI

from mewcode.config import ProviderConfig
from mewcode.langgraph_runtime import build_mewcode_graph
from mewcode.langgraph_runtime.models import (
    ModelConfigurationError,
    create_langchain_chat_model,
)
from mewcode.tools import ToolRegistry


def _provider(
    protocol: str,
    *,
    model: str = "test-model",
    base_url: str = "https://provider.example/v1",
    api_key: str = "secret-test-key",
    thinking: bool = False,
    max_output_tokens: int = 4096,
) -> ProviderConfig:
    return ProviderConfig(
        name="test",
        protocol=protocol,
        base_url=base_url,
        model=model,
        api_key=api_key,
        thinking=thinking,
        max_output_tokens=max_output_tokens,
    )


def test_official_openai_uses_responses_api() -> None:
    chat_model = create_langchain_chat_model(_provider("openai", model="gpt-5"))

    assert isinstance(chat_model, ChatOpenAI)
    assert chat_model.model_name == "gpt-5"
    assert chat_model.openai_api_base == "https://provider.example/v1"
    assert chat_model.max_tokens == 4096
    assert chat_model.streaming is True
    assert chat_model.stream_usage is True
    assert chat_model.use_responses_api is True


def test_openai_compatible_endpoint_disables_responses_api() -> None:
    chat_model = create_langchain_chat_model(
        _provider("openai-compat", model="vendor-chat")
    )

    assert isinstance(chat_model, ChatOpenAI)
    assert chat_model.model_name == "vendor-chat"
    assert chat_model.use_responses_api is False


def test_anthropic_maps_provider_fields() -> None:
    chat_model = create_langchain_chat_model(
        _provider("anthropic", model="claude-sonnet-4-5-20250929")
    )

    assert isinstance(chat_model, ChatAnthropic)
    assert chat_model.model == "claude-sonnet-4-5-20250929"
    assert chat_model.anthropic_api_url == "https://provider.example/v1"
    assert chat_model.max_tokens == 4096
    assert chat_model.streaming is True
    assert chat_model.stream_usage is True
    assert chat_model.thinking is None


def test_anthropic_opus_46_uses_adaptive_thinking() -> None:
    chat_model = create_langchain_chat_model(
        _provider(
            "anthropic",
            model="claude-opus-4-6",
            thinking=True,
            max_output_tokens=8192,
        )
    )

    assert isinstance(chat_model, ChatAnthropic)
    assert chat_model.thinking == {"type": "adaptive"}


def test_anthropic_sonnet_46_keeps_explicit_thinking_budget() -> None:
    chat_model = create_langchain_chat_model(
        _provider(
            "anthropic",
            model="claude-sonnet-4-6",
            thinking=True,
            max_output_tokens=8192,
        )
    )

    assert isinstance(chat_model, ChatAnthropic)
    assert chat_model.thinking == {"type": "enabled", "budget_tokens": 8191}


def test_older_anthropic_models_use_bounded_thinking_budget() -> None:
    chat_model = create_langchain_chat_model(
        _provider(
            "anthropic",
            model="claude-sonnet-4-5-20250929",
            thinking=True,
            max_output_tokens=4096,
        )
    )

    assert isinstance(chat_model, ChatAnthropic)
    assert chat_model.thinking == {"type": "enabled", "budget_tokens": 4095}


def test_anthropic_thinking_rejects_too_small_output_budget() -> None:
    with pytest.raises(ModelConfigurationError, match="greater than 1024"):
        create_langchain_chat_model(
            _provider(
                "anthropic",
                model="claude-sonnet-4-5-20250929",
                thinking=True,
                max_output_tokens=1024,
            )
        )


@pytest.mark.parametrize(
    ("protocol", "environment_name"),
    [
        ("openai", "OPENAI_API_KEY"),
        ("openai-compat", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
    ],
)
def test_api_key_can_be_resolved_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    environment_name: str,
) -> None:
    monkeypatch.setenv(environment_name, "environment-secret")

    chat_model = create_langchain_chat_model(_provider(protocol, api_key=""))

    secret = (
        chat_model.anthropic_api_key
        if isinstance(chat_model, ChatAnthropic)
        else chat_model.openai_api_key
    )
    assert secret.get_secret_value() == "environment-secret"
    assert "environment-secret" not in repr(chat_model)


@pytest.mark.parametrize(
    ("protocol", "environment_name"),
    [
        ("openai", "OPENAI_API_KEY"),
        ("openai-compat", "OPENAI_API_KEY"),
        ("anthropic", "ANTHROPIC_API_KEY"),
    ],
)
def test_missing_api_key_fails_before_client_creation(
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
    environment_name: str,
) -> None:
    monkeypatch.delenv(environment_name, raising=False)

    with pytest.raises(ModelConfigurationError, match="API key not found"):
        create_langchain_chat_model(_provider(protocol, api_key=""))


def test_unknown_protocol_is_rejected() -> None:
    with pytest.raises(ModelConfigurationError, match="Unsupported protocol"):
        create_langchain_chat_model(_provider("unknown", api_key=""))


def test_factory_model_can_compile_the_mewcode_graph() -> None:
    registry = ToolRegistry()
    graph = build_mewcode_graph(
        create_langchain_chat_model(_provider("openai")),
        registry,
    )

    assert {"__end__", "__start__", "model", "tools"}.issubset(
        graph.get_graph().nodes
    )
