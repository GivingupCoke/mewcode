from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from langchain.agents import create_agent

from mewcode.langgraph_runtime.state import MewCodeState
from mewcode.langgraph_runtime.tools import (
    CancellationReporter,
    ExecutionScopeInitializer,
    MewCodeApprovalMiddleware,
    MewCodeCompactionMiddleware,
    MewCodeLifecycleMiddleware,
    MewCodeModelCallLimitMiddleware,
    MewCodeNotificationMiddleware,
    MewCodeOutputLimitRecoveryMiddleware,
    MewCodeToolCallAdmissionMiddleware,
    MewCodeToolExecutionMiddleware,
    MewCodeToolPreparationMiddleware,
    ModelCompactionHandler,
    NotificationProvider,
    langchain_tools_from_registry,
)
from mewcode.permissions import PermissionChecker
from mewcode.tools import ToolRegistry


_OFFICIAL_ANTHROPIC_HOST = "api.anthropic.com"


def _prompt_cache_middleware(model: Any) -> tuple[Any, ...]:
    """Enable Anthropic prompt caching on the official API only.

    OpenAI and DeepSeek cache identical prefixes automatically; Anthropic only
    caches up to explicit ``cache_control`` breakpoints. The middleware also
    sends a top-level ``cache_control`` field that Anthropic-compatible third
    party endpoints may not accept, so custom base URLs are left unchanged.
    """
    from langchain_anthropic import ChatAnthropic

    if not isinstance(model, ChatAnthropic):
        return ()
    host = urlparse(str(model.anthropic_api_url or "")).hostname
    if host != _OFFICIAL_ANTHROPIC_HOST:
        return ()
    from langchain_anthropic.middleware import AnthropicPromptCachingMiddleware

    return (AnthropicPromptCachingMiddleware(unsupported_model_behavior="ignore"),)


def build_mewcode_graph(
    model: Any,
    registry: ToolRegistry,
    *,
    permission_checker: PermissionChecker | None = None,
    hook_engine: Any | None = None,
    system_prompt: str | None = None,
    checkpointer: Any | None = None,
    execution_scope_id: str | None = None,
    execution_scope_initializer: ExecutionScopeInitializer | None = None,
    plan_path_provider: Callable[[], str] | None = None,
    notification_provider: NotificationProvider | None = None,
    system_prompt_provider: Callable[[], str] | None = None,
    tool_result_session_dir: Path | None = None,
    compaction_handler: ModelCompactionHandler | None = None,
    max_model_calls: int = 50,
    cancellation_reporter: CancellationReporter | None = None,
) -> Any:
    """Build MewCode on LangChain's standard LangGraph-backed agent loop."""

    adapters = langchain_tools_from_registry(
        registry,
        permission_checker=permission_checker,
        hook_engine=hook_engine,
        execution_scope_id=execution_scope_id,
        execution_scope_initializer=execution_scope_initializer,
        include_deferred=True,
    )
    execution_contexts = {}
    approval = MewCodeApprovalMiddleware(
        registry,
        permission_checker=permission_checker,
    )
    preparation = MewCodeToolPreparationMiddleware(
        registry,
        permission_checker=permission_checker,
        hook_engine=hook_engine,
        execution_contexts=execution_contexts,
    )
    execution = MewCodeToolExecutionMiddleware(
        registry,
        adapters,
        permission_checker=permission_checker,
        hook_engine=hook_engine,
        execution_scope_id=execution_scope_id,
        execution_scope_initializer=execution_scope_initializer,
        plan_path_provider=plan_path_provider,
        system_prompt_provider=system_prompt_provider,
        execution_contexts=execution_contexts,
        tool_result_session_dir=tool_result_session_dir,
        cancellation_reporter=cancellation_reporter,
    )
    notifications = MewCodeNotificationMiddleware(notification_provider)
    lifecycle = MewCodeLifecycleMiddleware(hook_engine)
    compaction = MewCodeCompactionMiddleware(compaction_handler)
    model_call_limit = MewCodeModelCallLimitMiddleware(max_model_calls)
    return create_agent(
        model,
        adapters,
        system_prompt=system_prompt,
        middleware=(
            approval,
            preparation,
            notifications,
            compaction,
            lifecycle,
            model_call_limit,
            execution,
            MewCodeOutputLimitRecoveryMiddleware(),
            MewCodeToolCallAdmissionMiddleware(max_model_calls, hook_engine),
            # Innermost, so it marks the final system prompt that the
            # execution middleware installs for each call.
            *_prompt_cache_middleware(model),
        ),
        state_schema=MewCodeState,
        checkpointer=checkpointer,
        name="mewcode",
    )
