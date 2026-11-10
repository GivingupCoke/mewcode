from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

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
        ),
        state_schema=MewCodeState,
        checkpointer=checkpointer,
        name="mewcode",
    )
