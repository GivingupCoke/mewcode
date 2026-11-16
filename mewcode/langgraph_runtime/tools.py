from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ToolCallRequest
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool, StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.config import get_stream_writer
from langgraph.errors import GraphInterrupt
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command, interrupt
from pydantic import BaseModel, ValidationError

from mewcode.context import apply_tool_result_budget, create_replacement_state
from mewcode.hooks import HookContext
from mewcode.langgraph_runtime.state import (
    MewCodeState,
    PreparedToolCall,
    ToolExecutionEvent,
)
from mewcode.langgraph_runtime.state import RUNTIME_NOTIFICATION_MESSAGE_KEY
from mewcode.langgraph_runtime.streaming import (
    _stop_reason_from_metadata,
    langchain_messages_to_conversation,
)
from mewcode.path_security import absolute_path, secure_read_text
from mewcode.permissions import Decision, PermissionChecker
from mewcode.permissions.rules import Rule, build_shell_prefix_rule, extract_content
from mewcode.runtime.cancellation import CancellationResult, CancellationStatus
from mewcode.runtime.events import (
    CompactNotification,
    ErrorEvent,
    RetryEvent,
    ToolActivityEvent,
)
from mewcode.sandbox import SandboxMode, SandboxPolicy
from mewcode.tools import ToolRegistry
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult

log = logging.getLogger(__name__)

ApprovalResponse = Literal["allow", "allow_session", "allow_always", "deny"]
MAX_EVENT_OUTPUT_CHARS = 1000
OUTPUT_LIMIT_RECOVERY_TOKENS = 64_000
OUTPUT_LIMIT_CONTINUATION = (
    "Output token limit hit. Resume directly from where you stopped. "
    "Do not apologize or repeat previous content."
)
_TRUNCATED_TOOL_CALL_REASON = (
    "Not executed: the model response stopped at the output token limit, so "
    "this tool call's arguments may be incomplete (for example truncated file "
    "content or a cut-off command). Reissue it with complete arguments and keep "
    "each call well within the output limit, e.g. write a large file in several "
    "smaller edits."
)


def _response_hit_output_limit(message: BaseMessage) -> bool:
    """Whether the provider stopped this response at its output token limit."""
    return (
        isinstance(message, AIMessage)
        and _stop_reason_from_metadata(message.response_metadata) == "max_tokens"
    )


def _needs_output_limit_recovery(messages: Sequence[BaseMessage]) -> bool:
    """Raise the limit only for the request that recovers the truncated output.

    The latest model response must have been truncated, and everything after
    it must be runtime-generated: tool results (including rejected truncated
    calls), notifications, or the continuation prompt. A new user message
    starts a new request with the configured limit.
    """
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return _response_hit_output_limit(message)
        if isinstance(message, ToolMessage):
            continue
        if isinstance(message, HumanMessage) and (
            message.additional_kwargs.get(RUNTIME_NOTIFICATION_MESSAGE_KEY)
            or str(message.content).startswith(OUTPUT_LIMIT_CONTINUATION)
        ):
            continue
        return False
    return False


def _output_limit_settings(model: Any, tokens: int) -> dict[str, int]:
    """Per-call settings that raise the output limit without mutating ``model``."""
    current = getattr(model, "max_tokens", None)
    if isinstance(current, int) and current >= tokens:
        return {}
    # langchain-openai maps max_completion_tokens to both Chat Completions and
    # the Responses API max_output_tokens; a per-call max_tokens is dropped by
    # the Responses API payload builder.
    key = "max_completion_tokens" if isinstance(model, ChatOpenAI) else "max_tokens"
    return {key: tokens}


def _canonical_arguments(tool: Tool, params: BaseModel) -> dict[str, Any]:
    """Serialize validated arguments without inventing omitted MCP fields."""
    if getattr(tool, "authorization_kind", "generic") == "mcp":
        return params.model_dump(mode="python", exclude_unset=True)
    return params.model_dump(mode="python")


@dataclass(frozen=True)
class ToolApprovalRequest:
    tool_call_id: str
    tool_name: str
    description: str
    arguments: Mapping[str, Any]
    allow_session: bool = False
    allow_always: bool = True


ApprovalHandler = Callable[
    [ToolApprovalRequest], ApprovalResponse | Awaitable[ApprovalResponse]
]
ExecutionScopeInitializer = Callable[
    [Tool, ToolExecutionContext | None], None | Awaitable[None]
]


@dataclass(frozen=True)
class ModelCompaction:
    """A checkpoint update and its UI-only notification."""

    messages: list[BaseMessage] | None
    event: CompactNotification | ErrorEvent


ModelCompactionHandler = Callable[
    [Sequence[BaseMessage]], Awaitable[ModelCompaction | None]
]
NotificationProvider = Callable[[], Sequence[BaseMessage]]
CancellationReporter = Callable[[str, str, CancellationResult], None]


_PLAN_APPROVED = (
    "Plan approved. Continue with implementation. If the work has several steps, "
    "first record them with TodoWrite and keep their status updated as you go."
)
_PLAN_FEEDBACK = (
    "The user did not approve the plan yet and stays in plan mode. Their feedback:\n"
    "{feedback}\n"
    "Revise the plan file to address it. If something is still unclear, ask with "
    "AskUserQuestion. When the plan is ready, call ExitPlanMode again."
)
_PLAN_KEEP_PLANNING = (
    "The user chose to keep planning and has not given feedback yet; plan mode "
    "stays active. Do not call any more tools: end your turn and wait for the "
    "user's next message."
)

class ModelCallLimitExceeded(RuntimeError):
    """Raised before a primary model call would exceed the product limit."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Agent reached maximum iterations ({limit} model calls)")


class InvalidToolCallResponse(ValueError):
    """A complete model batch cannot be safely correlated with its results."""


def _validate_tool_call_ids(message: AIMessage) -> tuple[str, ...]:
    ids: list[str] = []
    seen: set[str] = set()
    # Invalid argument JSON moves calls to a separate LangChain list, but their
    # IDs still participate in the same provider response and wire correlation.
    for call in [*message.tool_calls, *message.invalid_tool_calls]:
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise InvalidToolCallResponse(
                "模型响应的工具调用 ID 缺失或为空 (missing ID)，本批工具未执行"
            )
        if call_id in seen:
            raise InvalidToolCallResponse(
                "模型响应包含重复工具调用 ID (duplicate ID)，本批工具未执行"
            )
        seen.add(call_id)
        ids.append(call_id)
    return tuple(ids[: len(message.tool_calls)])


class MewCodeToolCallAdmissionMiddleware(AgentMiddleware[MewCodeState, None]):
    """Validate complete batches before commit; retry once without tool effects."""

    state_schema = MewCodeState

    def __init__(self, max_model_calls: int, hook_engine: Any | None = None) -> None:
        self.max_model_calls = max(0, max_model_calls)
        self.hook_engine = hook_engine

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        for attempt in range(2):
            response = await handler(request)
            try:
                for message in response.result:
                    if isinstance(message, AIMessage):
                        _validate_tool_call_ids(message)
            except InvalidToolCallResponse as exc:
                log.warning("Rejected malformed tool-call identity batch: %s", exc)
                if self.hook_engine is not None:
                    for message in response.result:
                        if isinstance(message, AIMessage):
                            await self.hook_engine.run_hooks(
                                "post_receive",
                                HookContext(
                                    event_name="post_receive",
                                    message=str(message.content),
                                ),
                            )
                if attempt:
                    raise InvalidToolCallResponse(f"自动重试后仍收到异常响应：{exc}") from exc
                if int(request.state.get("model_call_count", 0)) >= self.max_model_calls:
                    raise ModelCallLimitExceeded(self.max_model_calls) from exc
                get_stream_writer()(RetryEvent("模型响应的工具编号异常，正在自动重试一次"))
                if self.hook_engine is not None:
                    await self.hook_engine.run_hooks(
                        "pre_send", HookContext(event_name="pre_send")
                    )
                continue
            if attempt:
                # Retry counts toward the existing model-call budget. Failed
                # batches never enter messages, preparation, or checkpoints.
                return ExtendedModelResponse(
                    model_response=response,
                    command=Command(
                        update={
                            "model_call_count": int(request.state.get("model_call_count", 0)) + 1
                        }
                    ),
                )
            return response
        raise AssertionError("bounded admission retry exhausted")


@dataclass
class _ToolCall:
    tool_call_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass
class _PreparedCall:
    call: _ToolCall
    tool: Tool | None = None
    params: BaseModel | None = None
    execution_context: ToolExecutionContext | None = None
    terminal_result: ToolResult | None = None
    approval_granted: bool = False


@dataclass
class _ExecutedCall:
    call: _ToolCall
    result: ToolResult
    elapsed: float
    executed: bool


def snapshot_permission_checker(
    checker: PermissionChecker | Any | None,
) -> PermissionChecker | Any | None:
    """Freeze the user-selected permission mode for one agent run.

    Mutable policies remain shared so revocations and other hard safety changes
    can still be observed by the execution-time recheck.
    """

    if checker is None:
        return None
    mode = getattr(checker, "mode", None)
    if isinstance(checker, PermissionChecker):
        snapshot = checker.derive(mode=mode)
    else:
        snapshot = copy.copy(checker)
    snapshot = cast(Any, snapshot)
    if hasattr(checker, "plan_file_path"):
        snapshot.plan_file_path = checker.plan_file_path
    return snapshot


def _permission_check_failed(tool: Tool, exc: Exception) -> Decision:
    # 权限检查本身出错时只拒绝这一次调用：异常若继续上抛，本轮会中断，
    # 检查点里会留下没有工具结果的 tool_call，后续每次模型请求都无法通过校验。
    log.warning("Permission check for %s raised; rejecting the call", tool.name, exc_info=True)
    return Decision(
        "deny",
        f"permission check failed: {type(exc).__name__}: {exc}",
        persistence_allowed=False,
    )


def _check_permission(
    checker: PermissionChecker | Any,
    tool: Tool,
    arguments: dict[str, Any],
) -> Decision:
    try:
        return checker.check(tool, arguments)
    except Exception as exc:  # noqa: BLE001 - permission errors must fail closed
        return _permission_check_failed(tool, exc)


def _recheck_permission(
    checker: PermissionChecker | Any,
    tool: Tool,
    arguments: dict[str, Any],
    execution_context: ToolExecutionContext | None,
) -> Decision:
    """Use an explicitly implemented recheck, not a mock's dynamic attribute."""

    try:
        if callable(getattr(type(checker), "recheck", None)):
            recheck_call = cast(
                Callable[[Tool, dict[str, Any], ToolExecutionContext | None], Decision],
                checker.recheck,
            )
            return recheck_call(tool, arguments, execution_context)
        check_call = cast(Callable[[Tool, dict[str, Any]], Decision], checker.check)
        return check_call(tool, arguments)
    except Exception as exc:  # noqa: BLE001 - permission errors must fail closed
        return _permission_check_failed(tool, exc)


def _serialize_execution_context(
    context: ToolExecutionContext | None,
) -> dict[str, Any] | None:
    if context is None:
        return None
    policy = context.sandbox_policy
    policy_data: dict[str, Any] | None = None
    if policy is not None:
        policy_data = {
            "workspace_roots": [str(path) for path in policy.workspace_roots],
            "session_tmp": str(policy.session_tmp),
            "protected_paths": [str(path) for path in policy.protected_paths],
            "protected_directories": [
                str(path) for path in policy.protected_directories
            ],
            "deny_read": [str(path) for path in policy.deny_read],
            "git_readable_paths": [
                str(path) for path in policy.git_readable_paths
            ],
            "git_writable_paths": [
                str(path) for path in policy.git_writable_paths
            ],
            "git_maintenance_disabled": policy.git_maintenance_disabled,
            "additional_writable_paths": [
                str(path) for path in policy.additional_writable_paths
            ],
            "network_access": policy.network_access,
            "mode": policy.mode.value,
        }
    return {
        "environment_names": [name for name, _ in context.environment],
        "working_directory": context.working_directory,
        "sandbox_policy": policy_data,
        "execution_scope_id": context.execution_scope_id,
        "authorized_paths": [list(row) for row in context.authorized_paths],
    }


def _deserialize_execution_context(
    data: Mapping[str, Any] | None,
) -> ToolExecutionContext | None:
    if data is None:
        return None
    policy_data = data.get("sandbox_policy")
    policy = None
    if isinstance(policy_data, Mapping):
        policy = SandboxPolicy(
            workspace_roots=tuple(
                Path(path) for path in policy_data.get("workspace_roots", [])
            ),
            session_tmp=Path(str(policy_data.get("session_tmp", ""))),
            protected_paths=tuple(
                Path(path) for path in policy_data.get("protected_paths", [])
            ),
            protected_directories=tuple(
                Path(path)
                for path in policy_data.get("protected_directories", [])
            ),
            deny_read=tuple(Path(path) for path in policy_data.get("deny_read", [])),
            git_readable_paths=tuple(
                Path(path) for path in policy_data.get("git_readable_paths", [])
            ),
            git_writable_paths=tuple(
                Path(path) for path in policy_data.get("git_writable_paths", [])
            ),
            git_maintenance_disabled=bool(
                policy_data.get("git_maintenance_disabled", False)
            ),
            additional_writable_paths=tuple(
                Path(path)
                for path in policy_data.get("additional_writable_paths", [])
            ),
            network_access=bool(policy_data.get("network_access", False)),
            mode=SandboxMode(str(policy_data.get("mode", SandboxMode.WORKSPACE_WRITE.value))),
        )
    return ToolExecutionContext(
        environment=(),
        working_directory=str(data.get("working_directory", "")),
        sandbox_policy=policy,
        execution_scope_id=(
            str(data["execution_scope_id"])
            if data.get("execution_scope_id") is not None
            else None
        ),
    ).with_path_bindings(data.get("authorized_paths", []))


def langchain_tools_from_registry(
    registry: ToolRegistry,
    *,
    permission_checker: PermissionChecker | None = None,
    hook_engine: Any | None = None,
    approval_handler: ApprovalHandler | None = None,
    execution_scope_id: str | None = None,
    execution_scope_initializer: ExecutionScopeInitializer | None = None,
    include_deferred: bool = False,
) -> list[BaseTool]:
    """Wrap MewCode tools as executable LangChain tools.

    Direct invocation still goes through the same validation, Hook, permission,
    sandbox-context, and post-Hook lifecycle used by the agent middleware.
    Calls requiring approval fail closed unless an approval handler is supplied.
    """

    adapters: list[BaseTool] = []
    secure_node = MewCodeSecureToolNode(
        registry,
        permission_checker=permission_checker,
        hook_engine=hook_engine,
        approval_handler=approval_handler,
        execution_scope_id=execution_scope_id,
        execution_scope_initializer=execution_scope_initializer,
    )
    for tool in registry.list_tools():
        if not registry.is_enabled(tool.name):
            continue
        if (
            not include_deferred
            and getattr(tool, "should_defer", False)
            and not registry.is_discovered(tool.name)
        ):
            continue

        async def execute_adapter(
            _tool_name: str = tool.name,
            **arguments: Any,
        ) -> str:
            tool_call_id = f"direct-{uuid.uuid4().hex}"
            update = await secure_node(
                {
                    "messages": [
                        AIMessage(
                            content="",
                            tool_calls=[
                                {
                                    "id": tool_call_id,
                                    "name": _tool_name,
                                    "args": arguments,
                                }
                            ],
                        )
                    ]
                }
            )
            return cast(str, update["messages"][0].content)

        adapters.append(
            StructuredTool.from_function(
                coroutine=execute_adapter,
                name=tool.name,
                description=tool.description,
                args_schema=tool.params_model,
                infer_schema=False,
            )
        )
    return adapters


class MewCodeToolPreparationMiddleware(AgentMiddleware[MewCodeState, None]):
    """Validate calls and run pre-tool Hooks before any approval interrupt."""

    state_schema = MewCodeState

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        permission_checker: PermissionChecker | None = None,
        hook_engine: Any | None = None,
        execution_contexts: dict[str, ToolExecutionContext] | None = None,
    ) -> None:
        self.registry = registry
        self.permission_checker = permission_checker
        self.hook_engine = hook_engine
        self.execution_contexts = (
            execution_contexts if execution_contexts is not None else {}
        )

    async def aafter_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del runtime
        messages = state.get("messages", [])
        if not messages or not isinstance(messages[-1], AIMessage):
            return {"prepared_calls": {}, "interrupt_responses": {}}

        _validate_tool_call_ids(messages[-1])
        # 输出因上限被截断时，LangChain 会把不完整的参数 JSON 宽松补全成合法
        # 调用。整批调用都不能证明完整，必须在 Hook、权限和执行之前拒绝。
        truncated = _response_hit_output_limit(messages[-1])
        batch_id = uuid.uuid4().hex
        prepared: dict[str, PreparedToolCall] = {}
        for call_index, raw in enumerate(messages[-1].tool_calls):
            call_id = str(raw["id"])
            name = str(raw["name"])
            arguments = dict(raw.get("args") or {})
            if truncated:
                prepared[call_id] = self._rejected(
                    call_id, name, arguments, _TRUNCATED_TOOL_CALL_REASON
                )
                continue
            tool = self.registry.get(name)
            if tool is None or not self.registry.is_enabled(name):
                prepared[call_id] = self._rejected(
                    call_id, name, arguments, f"Error: unavailable tool '{name}'"
                )
                continue
            try:
                params = tool.params_model.model_validate(arguments)
            except ValidationError as exc:
                prepared[call_id] = self._rejected(
                    call_id,
                    name,
                    arguments,
                    f"Parameter validation error: {exc}",
                )
                continue
            canonical = _canonical_arguments(tool, params)
            call = _ToolCall(call_id, name, canonical)
            if self.hook_engine is not None:
                rejection = await self.hook_engine.run_pre_tool_hooks(
                    MewCodeSecureToolNode._hook_context("pre_tool_use", call)
                )
                if rejection is not None:
                    prepared[call_id] = self._rejected(
                        call_id,
                        name,
                        canonical,
                        f"Hook rejected: {rejection.reason}",
                    )
                    continue

            decision = (
                _check_permission(self.permission_checker, tool, canonical)
                if self.permission_checker is not None
                else Decision("allow", "no permission checker")
            )
            status: Literal["ready", "approval", "input", "plan", "rejected"]
            if decision.effect == "deny":
                prepared[call_id] = self._rejected(
                    call_id,
                    name,
                    canonical,
                    f"Permission denied: {decision.reason}",
                )
                continue
            if name == "AskUserQuestion":
                status = "input"
            elif name == "ExitPlanMode":
                status = "plan"
            elif decision.effect == "ask":
                status = "approval"
            else:
                status = "ready"
            is_mcp = getattr(tool, "authorization_kind", "generic") == "mcp"
            prepared_call: PreparedToolCall = {
                "tool_call_id": call_id,
                "tool_name": name,
                "arguments": canonical,
                "status": status,
                "reason": decision.reason,
                "description": MewCodeSecureToolNode(
                    self.registry,
                    permission_checker=self.permission_checker,
                )._permission_description(call, tool, decision.execution_context),
                "allow_session": is_mcp and decision.persistence_allowed,
                "allow_always": not is_mcp or decision.persistence_allowed,
                "input_payload": {"questions": canonical.get("questions", [])},
                "batch_index": 0,
                "execution_context": _serialize_execution_context(
                    decision.execution_context
                ),
            }
            prepared[call_id] = prepared_call
            if decision.execution_context is not None:
                self.execution_contexts[f"{batch_id}:{call_index}"] = (
                    decision.execution_context
                )
        batch_index = -1
        previous_safe = False
        for call_index, raw in enumerate(messages[-1].tool_calls):
            call_id = str(raw["id"])
            prepared[call_id]["internal_call_id"] = f"{batch_id}:{call_index}"
            prepared[call_id]["call_index"] = call_index
            tool = self.registry.get(str(raw["name"]))
            safe = bool(
                tool is not None
                and tool.is_concurrency_safe
                and self.registry.is_enabled(tool.name)
            )
            if not (safe and previous_safe):
                batch_index += 1
            prepared[call_id]["batch_index"] = batch_index
            previous_safe = safe
        return {
            "prepared_calls": prepared,
            "prepared_batch_id": batch_id,
            "interrupt_responses": {},
        }

    @staticmethod
    def _rejected(
        call_id: str,
        name: str,
        arguments: dict[str, Any],
        reason: str,
    ) -> PreparedToolCall:
        return {
            "tool_call_id": call_id,
            "tool_name": name,
            "arguments": arguments,
            "status": "rejected",
            "reason": reason,
            "description": reason,
            "allow_session": False,
            "allow_always": False,
            "input_payload": {},
            "batch_index": 0,
            "execution_context": None,
        }


@dataclass
class _BatchRun:
    events: list[asyncio.Event]
    remaining: list[int]
    interrupt_event: asyncio.Event
    interrupted_batch: int | None = None


class _OrderedBatchScheduler:
    """Restore MewCode's ordered batches over ToolNode's eager parallelism."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._runs: dict[tuple[str, ...], _BatchRun] = {}

    async def enter(
        self, state: Mapping[str, Any], call_id: str, *, resuming: bool = False
    ) -> tuple[tuple[str, ...], int]:
        prepared = state.get("prepared_calls", {})
        message = next(
            (m for m in reversed(state.get("messages", [])) if isinstance(m, AIMessage)),
            None,
        )
        if message is None:
            raise InvalidToolCallResponse("tool scheduling requires a current model batch")
        current_ids = _validate_tool_call_ids(message)
        if set(current_ids) != set(prepared) or call_id not in prepared:
            raise InvalidToolCallResponse("tool scheduling records do not match the current model batch")
        internal_ids = [item.get("internal_call_id", key) for key, item in prepared.items()]
        if (
            any(not isinstance(key, str) or not key for key in internal_ids)
            or len(set(internal_ids)) != len(internal_ids)
        ):
            raise InvalidToolCallResponse("duplicate internal tool-call identity")
        indices = [item.get("batch_index", 0) for item in prepared.values()]
        if any(
            not isinstance(index, int) or index < 0 or index >= len(prepared)
            for index in indices
        ):
            raise InvalidToolCallResponse("invalid tool scheduling batch index")
        if set(indices) != set(range(max(indices) + 1)):
            raise InvalidToolCallResponse("tool scheduling batches contain an empty barrier")
        # Persisted batch identity survives approval/resume. Historical model
        # IDs do not participate in the active scheduler key.
        batch_id = state.get("prepared_batch_id") or message.id
        ordered_ids = (str(batch_id),) if batch_id else current_ids
        batch_index = int(prepared.get(call_id, {}).get("batch_index", 0))
        async with self._lock:
            run = self._runs.get(ordered_ids)
            if run is None:
                max_batch = max(
                    (int(item.get("batch_index", 0)) for item in prepared.values()),
                    default=0,
                )
                events = [asyncio.Event() for _ in range(max_batch + 1)]
                events[0].set()
                remaining = [0] * (max_batch + 1)
                for item in prepared.values():
                    remaining[int(item.get("batch_index", 0))] += 1
                run = _BatchRun(events, remaining, asyncio.Event())
                if resuming:
                    for completed_batch in range(batch_index):
                        run.remaining[completed_batch] = 0
                        run.events[completed_batch].set()
                    run.events[batch_index].set()
                self._runs[ordered_ids] = run
            elif resuming and run.interrupted_batch == batch_index:
                run.interrupted_batch = None
                run.interrupt_event.clear()
            event = run.events[batch_index]
            interrupt_event = run.interrupt_event
        token = ordered_ids, batch_index
        try:
            if resuming or event.is_set():
                await event.wait()
            else:
                event_waiter = asyncio.create_task(event.wait())
                interrupt_waiter = asyncio.create_task(interrupt_event.wait())
                try:
                    await asyncio.wait(
                        {event_waiter, interrupt_waiter},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for waiter in (event_waiter, interrupt_waiter):
                        if not waiter.done():
                            waiter.cancel()
                    await asyncio.gather(
                        event_waiter, interrupt_waiter, return_exceptions=True
                    )
                async with self._lock:
                    current = self._runs.get(ordered_ids)
                    if (
                        current is not None
                        and current.interrupted_batch is not None
                        and current.interrupted_batch < batch_index
                    ):
                        # Keep this later call pending without copying the earlier
                        # call's user-visible approval request.
                        raise GraphInterrupt(())
                await event.wait()
        except GraphInterrupt:
            # The interrupted call and later waiting calls must keep their slots
            # and authorization contexts for the resumed ToolNode execution.
            raise
        except BaseException:
            # Waiting calls already occupy a slot in the batch's remaining count.
            await self.leave(token)
            raise
        return token

    async def interrupt(
        self,
        token: tuple[tuple[str, ...], int],
    ) -> None:
        key, batch_index = token
        async with self._lock:
            run = self._runs.get(key)
            if run is None or run.interrupted_batch is not None:
                return
            run.interrupted_batch = batch_index
            run.interrupt_event.set()

    async def leave(self, token: tuple[tuple[str, ...], int]) -> None:
        key, batch_index = token
        async with self._lock:
            run = self._runs.get(key)
            if run is None:
                return
            run.remaining[batch_index] -= 1
            if run.remaining[batch_index] == 0:
                next_batch = batch_index + 1
                if next_batch < len(run.events):
                    run.events[next_batch].set()
            if all(remaining == 0 for remaining in run.remaining):
                self._runs.pop(key, None)


class MewCodeApprovalMiddleware(AgentMiddleware[MewCodeState, None]):
    """Turn prepared permission decisions into durable LangGraph interrupts."""

    state_schema = MewCodeState

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        permission_checker: PermissionChecker | None = None,
    ) -> None:
        self.registry = registry
        self.permission_checker = permission_checker

    async def aafter_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del runtime
        responses: dict[str, Any] = {}
        for call_id, prepared in state.get("prepared_calls", {}).items():
            if prepared["status"] != "approval":
                continue
            payload: dict[str, Any] = {
                "request_id": call_id,
                "kind": "permission",
                "tool_name": prepared["tool_name"],
                "arguments": prepared["arguments"],
                "description": prepared["description"],
                "allow_session": prepared["allow_session"],
                "allow_always": prepared["allow_always"],
            }
            response = interrupt(payload)
            responses[call_id] = response
            self._persist_approval(prepared, response)
        return {"interrupt_responses": responses}

    def _persist_approval(self, prepared: PreparedToolCall, response: Any) -> None:
        normalized = getattr(response, "value", response)
        if normalized not in {"allow_session", "allow_always"}:
            return
        if normalized == "allow_session" and not prepared["allow_session"]:
            return
        if normalized == "allow_always" and not prepared["allow_always"]:
            return
        tool = self.registry.get(prepared["tool_name"])
        if tool is None or self.permission_checker is None:
            return
        node = MewCodeSecureToolNode(
            self.registry, permission_checker=self.permission_checker
        )
        node._persist_approval(
            tool,
            _ToolCall(
                prepared["tool_call_id"],
                prepared["tool_name"],
                prepared["arguments"],
            ),
            cast(ApprovalResponse, normalized),
            self.permission_checker,
        )

class MewCodeToolExecutionMiddleware(AgentMiddleware[MewCodeState, None]):
    """Execute only calls authorized by the preparation and approval nodes."""

    state_schema = MewCodeState

    def __init__(
        self,
        registry: ToolRegistry,
        adapters: list[BaseTool],
        *,
        permission_checker: PermissionChecker | None = None,
        hook_engine: Any | None = None,
        execution_scope_id: str | None = None,
        execution_scope_initializer: ExecutionScopeInitializer | None = None,
        plan_path_provider: Callable[[], str] | None = None,
        system_prompt_provider: Callable[[], str] | None = None,
        execution_contexts: dict[str, ToolExecutionContext] | None = None,
        tool_result_session_dir: Path | None = None,
        cancellation_reporter: CancellationReporter | None = None,
    ) -> None:
        self.registry = registry
        self.adapters = adapters
        self.permission_checker = permission_checker
        self.hook_engine = hook_engine
        self.execution_scope_id = execution_scope_id
        self.execution_scope_initializer = execution_scope_initializer
        self.plan_path_provider = plan_path_provider
        self.system_prompt_provider = system_prompt_provider
        self.execution_contexts = (
            execution_contexts if execution_contexts is not None else {}
        )
        self.tool_result_session_dir = tool_result_session_dir
        self.cancellation_reporter = cancellation_reporter
        self._replacement_state = create_replacement_state()
        self._scheduler = _OrderedBatchScheduler()

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        adapters = langchain_tools_from_registry(
            self.registry,
            permission_checker=self.permission_checker,
            hook_engine=self.hook_engine,
            execution_scope_id=self.execution_scope_id,
            execution_scope_initializer=self.execution_scope_initializer,
            include_deferred=True,
        )
        enabled_names = {
            tool.name
            for tool in self.registry.list_tools()
            if self.registry.is_enabled(tool.name)
            and (
                not getattr(tool, "should_defer", False)
                or self.registry.is_discovered(tool.name)
            )
        }
        tools = [tool for tool in adapters if getattr(tool, "name", None) in enabled_names]
        overrides: dict[str, Any] = {"tools": tools}
        if self.tool_result_session_dir is not None:
            conversation, _ = langchain_messages_to_conversation(request.messages)
            model_conversation, _ = apply_tool_result_budget(
                conversation,
                self.tool_result_session_dir,
                self._replacement_state,
            )
            replacements = {
                result.tool_use_id: result.content
                for message in model_conversation.history
                for result in message.tool_results
            }
            overrides["messages"] = [
                message.model_copy(
                    update={"content": replacements[str(message.tool_call_id)]}
                )
                if isinstance(message, ToolMessage)
                and str(message.tool_call_id) in replacements
                else message
                for message in request.messages
            ]
        if self.system_prompt_provider is not None:
            overrides["system_message"] = SystemMessage(
                content=self.system_prompt_provider()
            )
        return await handler(request.override(**overrides))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Any,
    ) -> ToolMessage | Command[Any]:
        del handler
        call_id = str(request.tool_call["id"])
        context_id = (
            request.state.get("prepared_calls", {})
            .get(call_id, {})
            .get("internal_call_id", call_id)
        )
        configurable = request.runtime.config.get("configurable", {})
        resuming = bool(configurable.get("__pregel_resuming", False))
        token = None
        interrupted = False
        try:
            token = await self._scheduler.enter(
                request.state, call_id, resuming=resuming
            )
            return await self._execute_prepared(request, resuming=resuming)
        except GraphInterrupt:
            # Paused calls retain their context and batch slot until resumed.
            if token is not None:
                await self._scheduler.interrupt(token)
            interrupted = True
            raise
        finally:
            if not interrupted:
                self.execution_contexts.pop(context_id, None)
                if token is not None:
                    await self._scheduler.leave(token)

    async def _execute_prepared(
        self, request: ToolCallRequest, *, resuming: bool = False
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call["id"])
        prepared = request.state.get("prepared_calls", {}).get(call_id)
        if prepared is None:
            return self._message(
                request, "Permission denied: tool call was not prepared", True, 0.0
            )
        if prepared["status"] == "rejected":
            return self._message(request, prepared["reason"], True, 0.0)

        response = request.state.get("interrupt_responses", {}).get(call_id)
        approval_granted = False
        if prepared["status"] == "approval":
            normalized = getattr(response, "value", response)
            if normalized not in {"allow", "allow_session", "allow_always"}:
                return self._message(
                    request,
                    "Permission denied: tool call cancelled by user before execution",
                    True,
                    0.0,
                )
            approval_granted = True

        tool = self.registry.get(prepared["tool_name"])
        if tool is None or not self.registry.is_enabled(prepared["tool_name"]):
            return self._message(request, "Error: tool is unavailable", True, 0.0)
        params = tool.params_model.model_validate(prepared["arguments"])
        serialized_context = prepared.get("execution_context")
        execution_context = self.execution_contexts.get(
            prepared.get("internal_call_id", call_id)
        )
        if execution_context is None:
            environment_names = (
                serialized_context.get("environment_names", [])
                if isinstance(serialized_context, Mapping)
                else []
            )
            if environment_names:
                return self._message(
                    request,
                    "Permission denied: environment authorization expired; retry the tool call",
                    True,
                    0.0,
                )
            execution_context = _deserialize_execution_context(serialized_context)
        if self.permission_checker is not None:
            decision = _recheck_permission(
                self.permission_checker,
                tool,
                prepared["arguments"],
                execution_context,
            )
            if decision.effect == "deny":
                return self._message(
                    request,
                    f"Permission denied after revalidation: {decision.reason}",
                    True,
                    0.0,
                )
            if decision.effect == "ask" and not approval_granted:
                return self._message(
                    request,
                    "Permission denied: current policy requires new approval",
                    True,
                    0.0,
                )
            execution_context = decision.execution_context
        node = MewCodeSecureToolNode(
            self.registry,
            permission_checker=self.permission_checker,
            hook_engine=self.hook_engine,
            execution_scope_id=self.execution_scope_id,
            execution_scope_initializer=self.execution_scope_initializer,
        )
        execution_context = node._bind_execution_scope(execution_context)
        if node._tool_uses_file_worker(tool):
            if self.execution_scope_initializer is None:
                return self._message(
                    request,
                    "Execution scope initialization failed: no execution scope initializer is configured",
                    True,
                    0.0,
                )
            try:
                initialized = self.execution_scope_initializer(tool, execution_context)
                if inspect.isawaitable(initialized):
                    await initialized
            except GraphInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - initialization must fail closed
                return self._message(
                    request,
                    f"Execution scope initialization failed: {exc}",
                    True,
                    0.0,
                )

        call = _ToolCall(call_id, prepared["tool_name"], prepared["arguments"])
        if prepared["status"] == "input":
            answers = interrupt(
                {
                    "request_id": call_id,
                    "kind": "ask_user",
                    "tool_name": prepared["tool_name"],
                    "arguments": prepared["arguments"],
                    **prepared["input_payload"],
                }
            )
            answer_map = answers if isinstance(answers, Mapping) else {}
            lines = [
                f"{question.get('name', 'answer')}: "
                f"{answer_map.get(question.get('name', 'answer'), '(no answer)')}"
                for question in prepared["arguments"].get("questions", [])
                if isinstance(question, Mapping)
            ]
            await self._run_post_hook(node, call)
            return self._message(
                request, "\n".join(lines), False, 0.0, executed=True
            )
        if prepared["status"] == "plan":
            validator = getattr(tool, "validate_request", None)
            if not resuming:
                validation_message = await self._validate_plan_request(
                    request, node, call, validator
                )
                if validation_message is not None:
                    return validation_message
            plan_path = self.plan_path_provider() if self.plan_path_provider else ""
            try:
                plan_response = interrupt(
                    {
                        "request_id": call_id,
                        "kind": "plan_approval",
                        "tool_name": prepared["tool_name"],
                        "arguments": prepared["arguments"],
                        "plan_path": plan_path,
                        "plan_content": self._read_plan(plan_path),
                    }
                )
            except GraphInterrupt:
                if resuming:
                    validation_message = await self._validate_plan_request(
                        request, node, call, validator
                    )
                    if validation_message is not None:
                        return validation_message
                raise
            normalized = getattr(plan_response, "value", plan_response)
            feedback = ""
            if isinstance(normalized, Mapping):
                approved = bool(normalized.get("approved"))
                feedback = str(normalized.get("feedback") or "").strip()
            else:
                approved = normalized is True or (
                    isinstance(normalized, str)
                    and normalized in {"allow", "approve"}
                )
            if approved:
                text = _PLAN_APPROVED
            elif feedback:
                text = _PLAN_FEEDBACK.format(feedback=feedback)
            else:
                text = _PLAN_KEEP_PLANNING
            await self._run_post_hook(node, call)
            # Keeping on planning is a normal outcome, not a failed tool call.
            return self._message(request, text, False, 0.0, executed=True)

        started = time.monotonic()
        stream_writer = get_stream_writer()

        async def report_activity(message: str = "") -> None:
            stream_writer(ToolActivityEvent(call_id, message))

        if execution_context is not None:
            execution_context = replace(
                execution_context,
                activity_callback=report_activity,
            )
        try:
            result = await tool.execute_authorized(params, execution_context)
        except asyncio.CancelledError:
            if self.cancellation_reporter is not None:
                outcome = getattr(tool, "last_cancellation", None)
                if not isinstance(outcome, CancellationResult):
                    outcome = CancellationResult(CancellationStatus.UNKNOWN)
                self.cancellation_reporter(call_id, call.tool_name, outcome)
            await self._run_cancelled_hook(node, call)
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures become ToolMessages
            result = ToolResult(f"Tool execution error: {exc}", is_error=True)
        elapsed = time.monotonic() - started
        await self._run_post_hook(node, call)
        return self._message(
            request, result.output, result.is_error, elapsed, executed=True
        )

    async def _validate_plan_request(
        self,
        request: ToolCallRequest,
        node: MewCodeSecureToolNode,
        call: _ToolCall,
        validator: Any,
    ) -> ToolMessage | None:
        if not callable(validator):
            return None
        validation_error = validator()
        if inspect.isawaitable(validation_error):
            validation_error = await validation_error
        if not isinstance(validation_error, ToolResult):
            return None
        await self._run_post_hook(node, call)
        return self._message(
            request,
            validation_error.output,
            validation_error.is_error,
            0.0,
            executed=True,
        )

    async def _run_post_hook(
        self, node: MewCodeSecureToolNode, call: _ToolCall
    ) -> None:
        if self.hook_engine is not None:
            await self.hook_engine.run_hooks(
                "post_tool_use", node._hook_context("post_tool_use", call)
            )

    async def _run_cancelled_hook(
        self, node: MewCodeSecureToolNode, call: _ToolCall
    ) -> None:
        if self.hook_engine is not None:
            await self.hook_engine.run_hooks(
                "tool_cancelled",
                node._hook_context(
                    "tool_cancelled", call, error="Tool execution cancelled"
                ),
                force_sync=True,
            )

    @staticmethod
    def _read_plan(path: str) -> str:
        if not path:
            return ""
        try:
            candidate = absolute_path(path)
            return secure_read_text(candidate, root=candidate.parent.parent.parent)
        except (OSError, UnicodeError):
            return ""

    @staticmethod
    def _message(
        request: ToolCallRequest,
        output: str,
        is_error: bool,
        elapsed: float,
        *,
        executed: bool = False,
    ) -> ToolMessage:
        prepared = request.state.get("prepared_calls", {}).get(
            str(request.tool_call["id"]), {}
        )
        return ToolMessage(
            content=output,
            tool_call_id=str(request.tool_call["id"]),
            name=str(request.tool_call["name"]),
            status="error" if is_error else "success",
            artifact={
                "elapsed": elapsed,
                "executed": executed,
                "internal_call_id": prepared.get("internal_call_id"),
            },
        )


class MewCodeNotificationMiddleware(AgentMiddleware[MewCodeState, None]):
    """Persist newly arrived runtime messages before every model call."""

    state_schema = MewCodeState

    def __init__(self, provider: NotificationProvider | None) -> None:
        self.provider = provider

    async def abefore_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del state, runtime
        if self.provider is None:
            return None
        messages = list(self.provider())
        return {"messages": messages} if messages else None


class MewCodeLifecycleMiddleware(AgentMiddleware[MewCodeState, None]):
    """Map model-turn lifecycle events onto LangChain middleware hooks."""

    state_schema = MewCodeState

    def __init__(self, hook_engine: Any | None) -> None:
        self.hook_engine = hook_engine

    async def abefore_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del state, runtime
        if self.hook_engine is None:
            return None
        await self.hook_engine.run_hooks(
            "turn_start", HookContext(event_name="turn_start")
        )
        await self.hook_engine.run_hooks(
            "pre_send", HookContext(event_name="pre_send")
        )
        return None

    async def aafter_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del runtime
        if self.hook_engine is None:
            return None
        message = state.get("messages", [])[-1]
        content = message.content if isinstance(message, AIMessage) else ""
        await self.hook_engine.run_hooks(
            "post_receive",
            HookContext(event_name="post_receive", message=str(content)),
        )
        return None


class MewCodeCompactionMiddleware(AgentMiddleware[MewCodeState, None]):
    """Compact authoritative graph messages immediately before every model call."""

    state_schema = MewCodeState

    def __init__(self, handler: ModelCompactionHandler | None) -> None:
        self.handler = handler

    async def abefore_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any] | None:
        del runtime
        if self.handler is None:
            return None
        result = await self.handler(list(state.get("messages", [])))
        if result is None:
            return None
        get_stream_writer()(result.event)
        if result.messages is None:
            return None
        return {
            "messages": [
                RemoveMessage(id=REMOVE_ALL_MESSAGES),
                *result.messages,
            ]
        }


class MewCodeModelCallLimitMiddleware(AgentMiddleware[MewCodeState, None]):
    """Count primary model calls independently from LangGraph node steps."""

    state_schema = MewCodeState

    def __init__(self, max_model_calls: int) -> None:
        self.max_model_calls = max(0, max_model_calls)

    async def abefore_model(
        self, state: MewCodeState, runtime: Any
    ) -> dict[str, Any]:
        del runtime
        count = int(state.get("model_call_count", 0) or 0)
        if count >= self.max_model_calls:
            raise ModelCallLimitExceeded(self.max_model_calls)
        return {"model_call_count": count + 1}


class MewCodeOutputLimitRecoveryMiddleware(AgentMiddleware[MewCodeState, None]):
    """Give only the request that recovers a truncated response a larger limit.

    The limit is passed as a per-call model setting; the shared model and the
    provider configuration are never modified, so later requests use the
    configured value again.
    """

    state_schema = MewCodeState

    def __init__(self, recovery_tokens: int = OUTPUT_LIMIT_RECOVERY_TOKENS) -> None:
        self.recovery_tokens = recovery_tokens

    async def awrap_model_call(self, request: ModelRequest, handler: Any) -> Any:
        if _needs_output_limit_recovery(request.messages):
            settings = _output_limit_settings(request.model, self.recovery_tokens)
            if settings:
                request = request.override(
                    model_settings={**request.model_settings, **settings}
                )
        return await handler(request)


class MewCodeSecureToolNode:
    """Execute LangGraph tool calls through MewCode's security lifecycle.

    Parameter validation, pre-tool Hooks and permission checks finish before a
    tool is allowed to execute.  Only tools explicitly marked concurrency-safe
    share an execution batch.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        permission_checker: PermissionChecker | None = None,
        hook_engine: Any | None = None,
        approval_handler: ApprovalHandler | None = None,
        execution_scope_id: str | None = None,
        execution_scope_initializer: ExecutionScopeInitializer | None = None,
    ) -> None:
        self.registry = registry
        self.permission_checker = permission_checker
        self.hook_engine = hook_engine
        self.approval_handler = approval_handler
        self.execution_scope_id = execution_scope_id
        self.execution_scope_initializer = execution_scope_initializer

    async def __call__(self, state: Mapping[str, Any]) -> dict[str, Any]:
        messages = state.get("messages")
        if not messages or not isinstance(messages[-1], AIMessage):
            raise ValueError("secure tool node requires a final AIMessage")

        _validate_tool_call_ids(messages[-1])

        calls = [
            _ToolCall(
                tool_call_id=str(raw["id"]),
                tool_name=str(raw["name"]),
                arguments=dict(raw.get("args") or {}),
            )
            for raw in messages[-1].tool_calls
        ]
        permission_checker = snapshot_permission_checker(self.permission_checker)
        executed: list[_ExecutedCall] = []
        for concurrent, batch in self._partition(calls):
            prepared = [
                await self._prepare(call, permission_checker) for call in batch
            ]
            ready: list[_PreparedCall] = []
            for item in prepared:
                if item.terminal_result is not None:
                    continue
                denied = await self._revalidate_before_execution(
                    item, permission_checker
                )
                if denied is not None:
                    item.terminal_result = ToolResult(denied, is_error=True)
                    continue
                ready.append(item)
            if concurrent and len(ready) > 1:
                ready_results = await asyncio.gather(
                    *(self._execute(item) for item in ready)
                )
            else:
                ready_results = [await self._execute(item) for item in ready]

            result_iter = iter(ready_results)
            for item in prepared:
                if item.terminal_result is not None:
                    executed.append(
                        _ExecutedCall(
                            call=item.call,
                            result=item.terminal_result,
                            elapsed=0.0,
                            executed=False,
                        )
                    )
                    continue
                result = next(result_iter)
                await self._run_post_hook(item.call)
                executed.append(result)

        tool_messages = [self._to_tool_message(item) for item in executed]
        events: list[ToolExecutionEvent] = [
            {
                "tool_call_id": item.call.tool_call_id,
                "tool_name": item.call.tool_name,
                "output_preview": item.result.output[:MAX_EVENT_OUTPUT_CHARS],
                "is_error": item.result.is_error,
                "elapsed": item.elapsed,
                "phase": "completed" if item.executed else "rejected",
            }
            for item in executed
        ]
        return {"messages": tool_messages, "tool_events": events}

    def _partition(self, calls: list[_ToolCall]) -> list[tuple[bool, list[_ToolCall]]]:
        batches: list[tuple[bool, list[_ToolCall]]] = []
        for call in calls:
            tool = self.registry.get(call.tool_name)
            safe = bool(
                tool is not None
                and tool.is_concurrency_safe
                and self.registry.is_enabled(call.tool_name)
            )
            if safe and batches and batches[-1][0]:
                batches[-1][1].append(call)
            else:
                batches.append((safe, [call]))
        return batches

    async def _prepare(
        self,
        call: _ToolCall,
        permission_checker: PermissionChecker | Any | None,
    ) -> _PreparedCall:
        tool = self.registry.get(call.tool_name)
        if tool is None:
            return self._terminal(
                call, f"Error: unknown tool '{call.tool_name}'"
            )
        if not self.registry.is_enabled(call.tool_name):
            return self._terminal(
                call, f"Error: tool '{call.tool_name}' is disabled"
            )

        try:
            params = tool.params_model.model_validate(call.arguments)
        except ValidationError as exc:
            return self._terminal(call, f"Parameter validation error: {exc}")

        canonical_arguments = _canonical_arguments(tool, params)
        canonical_call = _ToolCall(
            call.tool_call_id, call.tool_name, canonical_arguments
        )

        if self.hook_engine is not None:
            rejection = await self.hook_engine.run_pre_tool_hooks(
                self._hook_context("pre_tool_use", canonical_call)
            )
            self._drain_hook_notifications()
            if rejection is not None:
                return self._terminal(
                    canonical_call, f"Hook rejected: {rejection.reason}"
                )

        execution_context = None
        approval_granted = False
        if permission_checker is not None:
            decision = _check_permission(
                permission_checker, tool, canonical_arguments
            )
            execution_context = self._bind_execution_scope(decision.execution_context)
            denied, approval_granted = await self._resolve_permission(
                canonical_call, tool, decision, permission_checker
            )
            if denied is not None:
                return self._terminal(canonical_call, denied)

        return _PreparedCall(
            call=canonical_call,
            tool=tool,
            params=params,
            execution_context=execution_context,
            approval_granted=approval_granted,
        )

    async def _revalidate_before_execution(
        self,
        prepared: _PreparedCall,
        permission_checker: PermissionChecker | Any | None,
    ) -> str | None:
        tool = self.registry.get(prepared.call.tool_name)
        if tool is None or not self.registry.is_enabled(prepared.call.tool_name):
            return "Error: tool is unavailable"
        if permission_checker is not None:
            decision = _recheck_permission(
                permission_checker,
                tool,
                prepared.call.arguments,
                prepared.execution_context,
            )
            if decision.effect == "deny":
                return f"Permission denied after revalidation: {decision.reason}"
            if decision.effect == "ask" and not prepared.approval_granted:
                return "Permission denied: current policy requires new approval"
            prepared.execution_context = self._bind_execution_scope(
                decision.execution_context
            )

        if self._tool_uses_file_worker(tool):
            if self.execution_scope_initializer is None:
                return (
                    "Execution scope initialization failed: no execution scope "
                    "initializer is configured"
                )
            try:
                initialized = self.execution_scope_initializer(
                    tool, prepared.execution_context
                )
                if inspect.isawaitable(initialized):
                    await initialized
            except Exception as exc:  # noqa: BLE001 - initialization must fail closed
                return f"Execution scope initialization failed: {exc}"
        prepared.tool = tool
        return None

    async def _resolve_permission(
        self,
        call: _ToolCall,
        tool: Tool,
        decision: Decision,
        permission_checker: PermissionChecker | Any,
    ) -> tuple[str | None, bool]:
        if decision.effect == "deny":
            return f"Permission denied: {decision.reason}", False
        if decision.effect != "ask":
            return None, False
        if self.approval_handler is None:
            return "Permission denied: no approval handler is configured", False

        is_mcp = getattr(tool, "authorization_kind", "generic") == "mcp"
        request = ToolApprovalRequest(
            tool_call_id=call.tool_call_id,
            tool_name=call.tool_name,
            description=self._permission_description(call, tool, decision.execution_context),
            arguments=call.arguments,
            allow_session=is_mcp and decision.persistence_allowed,
            allow_always=(not is_mcp or decision.persistence_allowed),
        )
        response = self.approval_handler(request)
        if inspect.isawaitable(response):
            response = await response
        normalized = getattr(response, "value", response)
        if normalized not in {"allow", "allow_session", "allow_always", "deny"}:
            return "Permission denied: invalid approval response", False
        if normalized == "deny":
            return "Permission denied: user rejected this operation", False
        if is_mcp and not decision.persistence_allowed:
            normalized = "allow"
        persistence_error = self._persist_approval(
            tool,
            call,
            cast(ApprovalResponse, normalized),
            permission_checker,
        )
        return persistence_error, persistence_error is None

    def _persist_approval(
        self,
        tool: Tool,
        call: _ToolCall,
        response: ApprovalResponse,
        permission_checker: PermissionChecker | Any,
    ) -> str | None:
        is_mcp = getattr(tool, "authorization_kind", "generic") == "mcp"
        if is_mcp and response in {"allow_session", "allow_always"}:
            identity = getattr(tool, "mcp_identity", None)
            if identity is None:
                return "Permission denied: MCP tool identity is missing"
            if response == "allow_session":
                permission_checker.mcp_policy.allow_for_session(identity)
            elif not permission_checker.mcp_policy.allow_always(identity):
                log.warning(
                    "Could not persist MCP approval for %s.%s",
                    identity.server,
                    identity.tool,
                )
            return None

        if response != "allow_always":
            return None
        content = extract_content(call.tool_name, call.arguments)
        if call.tool_name == "Bash":
            rule = build_shell_prefix_rule(
                content, permission_checker.shell_dialect
            )
            if rule is not None:
                permission_checker.rule_engine.append_local_prefix_rule(rule)
        else:
            permission_checker.rule_engine.append_local_rule(
                Rule(tool_name=call.tool_name, pattern=content, effect="allow")
            )
        return None

    async def _execute(self, prepared: _PreparedCall) -> _ExecutedCall:
        if prepared.tool is None or prepared.params is None:
            raise RuntimeError("tool call was not authorized before execution")
        started = time.monotonic()
        try:
            result = await prepared.tool.execute_authorized(
                prepared.params, prepared.execution_context
            )
        except asyncio.CancelledError:
            await self._run_cancelled_hook(prepared.call)
            raise
        except Exception as exc:  # noqa: BLE001 - tool failures become ToolResults
            result = ToolResult(
                output=f"Tool execution error: {exc}", is_error=True
            )
        return _ExecutedCall(
            call=prepared.call,
            result=result,
            elapsed=time.monotonic() - started,
            executed=True,
        )

    async def _run_post_hook(self, call: _ToolCall) -> None:
        if self.hook_engine is None:
            return
        await self.hook_engine.run_hooks(
            "post_tool_use", self._hook_context("post_tool_use", call)
        )
        self._drain_hook_notifications()

    async def _run_cancelled_hook(self, call: _ToolCall) -> None:
        if self.hook_engine is None:
            return
        await self.hook_engine.run_hooks(
            "tool_cancelled",
            self._hook_context(
                "tool_cancelled", call, error="Tool execution cancelled"
            ),
            force_sync=True,
        )
        self._drain_hook_notifications()

    def _drain_hook_notifications(self) -> None:
        if self.hook_engine is not None:
            self.hook_engine.drain_notifications()

    def _bind_execution_scope(
        self, context: ToolExecutionContext | None
    ) -> ToolExecutionContext | None:
        if context is None or self.execution_scope_id is None:
            return context
        return replace(context, execution_scope_id=self.execution_scope_id)

    @staticmethod
    def _tool_uses_file_worker(tool: Tool) -> bool:
        worker = getattr(tool, "_file_worker", None)
        return worker is not None and callable(
            getattr(worker, "create_scope", None)
        )

    @staticmethod
    def _hook_context(
        event: str, call: _ToolCall, *, error: str = ""
    ) -> HookContext:
        return HookContext(
            event_name=event,
            tool_name=call.tool_name,
            tool_args=call.arguments,
            file_path=str(
                call.arguments.get("file_path", call.arguments.get("path", ""))
            ),
            error=error,
        )

    def _permission_description(self, call: _ToolCall, tool: Tool,
                                context: ToolExecutionContext | None = None) -> str:
        if getattr(tool, "authorization_kind", "generic") == "mcp":
            from mewcode.permissions.mcp_policy import describe_mcp_permission

            identity = getattr(tool, "mcp_identity", None)
            hints = getattr(tool, "mcp_hints", None)
            assessment = getattr(tool, "mcp_assessment", None)
            if identity is not None and hints is not None and assessment is not None:
                policy = (
                    self.permission_checker.mcp_policy.policy_for(identity.server)
                    if self.permission_checker is not None
                    else "cautious"
                )
                return describe_mcp_permission(
                    identity, policy, assessment, hints, call.arguments
                )
        if call.tool_name == "Bash":
            return str(call.arguments.get("command", call.tool_name))
        if call.tool_name in {"ReadFile", "WriteFile", "EditFile"}:
            raw = str(call.arguments.get("file_path", call.tool_name))
            if context is not None:
                for requested, resolved, _device, _inode in context.authorized_paths:
                    if raw == requested and raw != resolved:
                        return f"{raw} (resolved target: {resolved})"
            return raw
        return str(call.arguments)

    @staticmethod
    def _terminal(call: _ToolCall, output: str) -> _PreparedCall:
        return _PreparedCall(
            call=call,
            terminal_result=ToolResult(output=output, is_error=True),
        )

    @staticmethod
    def _to_tool_message(executed: _ExecutedCall) -> ToolMessage:
        return ToolMessage(
            content=executed.result.output,
            tool_call_id=executed.call.tool_call_id,
            name=executed.call.tool_name,
            status="error" if executed.result.is_error else "success",
            artifact={
                "elapsed": executed.elapsed,
                "executed": executed.executed,
            },
        )
