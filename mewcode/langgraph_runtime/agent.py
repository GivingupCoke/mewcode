"""The single production Agent implementation for MewCode."""

from __future__ import annotations

from mewcode.teams.mailbox import consume_messages

import asyncio
import inspect
import logging
import os
import stat
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    ToolMessage,
)
from langgraph.errors import GraphRecursionError
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from mewcode.validator import DEFAULT_CONTEXT_WINDOW
from mewcode.context import (
    CompactCircuitBreaker,
    CompactEvent,
    RecoveryState,
    auto_compact,
    cleanup_tool_results,
    ensure_session_dir,
)
from mewcode.conversation import ConversationManager, ToolResultBlock
from mewcode.hooks import HookContext, HookEngine
from mewcode.hooks.loader import load_project_hooks
from mewcode.langgraph_runtime.graph import build_mewcode_graph
from mewcode.langgraph_runtime.state import RUNTIME_NOTIFICATION_MESSAGE_KEY
from mewcode.langgraph_runtime.streaming import (
    _apply_update,
    _stop_reason_from_metadata,
    _StreamTranslator,
    conversation_to_langchain_messages,
    langchain_messages_to_conversation,
    normalize_usage_metadata,
)
from mewcode.langgraph_runtime.tools import (
    OUTPUT_LIMIT_CONTINUATION,
    OUTPUT_LIMIT_RECOVERY_TOKENS,
    ModelCallLimitExceeded,
    ModelCompaction,
    snapshot_permission_checker,
)
from mewcode.memory.entries import CitationFilter, strip_citations
from mewcode.memory.store import MemoryStore
from mewcode.path_security import absolute_path, ensure_secure_directory, is_link_like
from mewcode.permissions import PermissionChecker, PermissionMode
from mewcode.permissions.rules import PermissionRulesChangedError
from mewcode.prompts import (
    build_environment_context,
    build_plan_mode_reminder,
    build_system_prompt,
)
from mewcode.runtime.background_tasks import BackgroundTaskSupervisor
from mewcode.runtime.cancellation import CancellationResult, CancellationStatus
from mewcode.runtime.events import (
    AskUserEvent,
    CompactNotification,
    ErrorEvent,
    HookEvent,
    LoopComplete,
    ModelUsageEvent,
    PermissionRequest,
    PermissionResponse,
    PlanApprovalRequest,
    RetryEvent,
    RuntimeEvent,
    StreamText,
    ThinkingText,
    ToolResultEvent,
    ToolActivityEvent,
    ToolUseEvent,
    TurnComplete,
    UsageEvent,
)
from mewcode.tools import ToolRegistry
from mewcode.tools.base import (
    StreamEnd,
    TextDelta,
    ThinkingDelta,
    ToolExecutionContext,
)

log = logging.getLogger(__name__)

# 只有紧接着截断响应的恢复请求使用这个上限，见 MewCodeOutputLimitRecoveryMiddleware。
MAX_TOKENS_CEILING = OUTPUT_LIMIT_RECOVERY_TOKENS
MAX_OUTPUT_TOKENS_RECOVERIES = 3
LANGGRAPH_RECURSION_LIMIT_FLOOR = 1_000
LANGGRAPH_RECURSION_STEPS_PER_MODEL_BUDGET = 20
LANGGRAPH_RECURSION_MARGIN = 100


def noninteractive_permission_response(mode: PermissionMode) -> PermissionResponse:
    """Answer an approval request when no user can be asked (``-p`` runs)."""
    if mode is PermissionMode.DONT_ASK:
        return PermissionResponse.ALLOW
    return PermissionResponse.DENY


def _first_symlink_component(path: Path) -> Path | None:
    candidate = path.absolute()
    for component in (candidate, *candidate.parents):
        if is_link_like(component):
            return component
    return None


class LangChainRuntimeAgent:
    """LangChain ``create_agent`` runtime with MewCode security semantics.

    LangGraph checkpoint state is the only authoritative conversation history.
    ``ConversationManager`` is retained as a transient frontend projection while
    the CLI and TUI are being kept deliberately UI-framework agnostic.
    """

    @property
    def permission_mode(self) -> PermissionMode:
        checker = getattr(self, "permission_checker", None)
        if isinstance(checker, PermissionChecker):
            return checker.mode
        return self._permission_mode

    @permission_mode.setter
    def permission_mode(self, mode: PermissionMode) -> None:
        self._permission_mode = PermissionMode(mode)
        checker = getattr(self, "permission_checker", None)
        if isinstance(checker, PermissionChecker):
            checker.mode = mode

    def __init__(
        self,
        *,
        model: Any = None,
        registry: ToolRegistry,
        protocol: str,
        work_dir: str = ".",
        max_iterations: int = 50,
        permission_checker: PermissionChecker | None = None,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        instructions_content: str = "",
        project_instructions_content: str | None = None,
        memory_manager: MemoryStore | None = None,
        hook_engine: HookEngine | None = None,
        task_supervisor: BackgroundTaskSupervisor | None = None,
        checkpointer: Any | None = None,
        checkpoint_path: str | Path | None = None,
        session_id: str | None = None,
    ) -> None:
        self.model = model
        self.registry = registry
        self.protocol = protocol
        self.work_dir = str(Path(work_dir).expanduser().resolve(strict=False))
        self.max_iterations = max_iterations
        self.permission_checker = permission_checker
        self.permission_mode = (
            permission_checker.mode if permission_checker else PermissionMode.DEFAULT
        )
        self.context_window = context_window
        self.instructions_content = instructions_content
        self.project_instructions_content = (
            instructions_content
            if project_instructions_content is None
            else project_instructions_content
        )
        self.memory_manager = memory_manager
        self._memory_snapshot: str | None = None
        self.hook_engine = hook_engine
        self.task_supervisor = task_supervisor or BackgroundTaskSupervisor()
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.session_dir = ensure_session_dir(self.work_dir, self.session_id)
        self.checkpoint_path = Path(
            checkpoint_path
            or Path(self.work_dir) / ".mewcode" / "langgraph-checkpoints.sqlite"
        )
        self._provided_checkpointer = checkpointer
        self._checkpointer = checkpointer
        self._checkpoint_connection: Any | None = None
        self._graph: Any | None = None
        self._graph_signature: tuple[Any, ...] | None = None
        self._conversation_cursors: dict[int, int] = {}
        self._deferred_histories: dict[int, list[Any]] = {}
        self._pending_responses: dict[str, asyncio.Future[Any]] = {}
        self._active_permission_checker: Any | None = None
        self._active_permission_mode: PermissionMode | None = None
        self._checkpoint_id: str | None = None
        self._startup_hook_ran = False
        self._closed = False
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.active_skills: dict[str, str] = {}
        self._skill_catalog = ""
        self._agent_catalog = ""
        self._agent_catalog_list: list[tuple[str, str]] = []
        self._current_conversation: ConversationManager | None = None
        self._conversation: ConversationManager | None = None
        self._fork_conversation: ConversationManager | None = None
        self._loop_count = 0
        self._tool_cancellations: dict[
            str, tuple[str, CancellationResult]
        ] = {}
        self._cancellation_notifications: list[
            tuple[str, CancellationResult]
        ] = []
        self._cancel_reconciliation_timeout = 5.0
        self._cancel_history_timeout = 2.0
        self.agent_id = uuid.uuid4().hex[:12]
        self.parent_id: str | None = None
        self.trace_id: str | None = None
        self.coordinator_mode = False
        self.team_name = ""
        self._team_manager: Any = None
        self.notification_fn: Callable[[], list[str]] | None = None
        self.execution_boundary_changed: (
            Callable[[str, PermissionMode], None] | None
        ) = None
        self.file_history: Any = None
        self.execution_scope_id = f"agent-{uuid.uuid4().hex}"
        self._execution_scope_lock = asyncio.Lock()
        self._execution_scope_created = False
        self._execution_scope_closed = False
        self._execution_scope_parent_id: str | None = None
        self._execution_scope_history_parent_id: str | None = None
        self._execution_scope_context: ToolExecutionContext | None = None
        self._owned_file_worker: Any = None
        self._plan_path_cache: Path | None = None
        self.compact_breaker = CompactCircuitBreaker()
        self.recovery_state = RecoveryState()
        self._full_access_rule_snapshot = (
            self.permission_checker.rule_engine.snapshot_sources()
            if self.permission_mode is PermissionMode.BYPASS and self.permission_checker is not None
            else None
        )
        self._pending_rule_review: dict[str, str] | None = None
        if self.hook_engine is not None:
            self.hook_engine.set_permission_mode(self.permission_mode)

    @property
    def plan_mode(self) -> bool:
        mode = self._active_permission_mode or self.permission_mode
        return mode == PermissionMode.PLAN

    def _config(self) -> dict[str, Any]:
        configurable: dict[str, Any] = {"thread_id": self.session_id}
        if self._checkpoint_id is not None:
            configurable["checkpoint_id"] = self._checkpoint_id
        return {
            "configurable": configurable,
            "recursion_limit": self._graph_recursion_limit(),
        }

    def _graph_recursion_limit(self) -> int:
        """Return a high safety ceiling, not the product model-call limit."""

        scaled = (
            LANGGRAPH_RECURSION_STEPS_PER_MODEL_BUDGET
            * max(self.max_iterations, 1)
            + LANGGRAPH_RECURSION_MARGIN
        )
        return max(scaled, LANGGRAPH_RECURSION_LIMIT_FLOOR)

    async def _ensure_checkpointer(self) -> Any:
        if self._checkpointer is not None:
            return self._checkpointer
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        checkpoint_parent = self.checkpoint_path.parent
        symlink = _first_symlink_component(checkpoint_parent)
        if symlink is not None:
            raise OSError(
                f"checkpoint directory cannot contain a symbolic link: {symlink}"
            )
        checkpoint_parent.mkdir(parents=True, exist_ok=True)
        symlink = _first_symlink_component(checkpoint_parent)
        if symlink is not None:
            raise OSError(
                f"checkpoint directory cannot contain a symbolic link: {symlink}"
            )
        if not checkpoint_parent.is_dir():
            raise OSError(f"checkpoint parent is not a directory: {checkpoint_parent}")
        symlink = _first_symlink_component(self.checkpoint_path)
        if symlink is not None:
            raise OSError(
                f"checkpoint database cannot contain a symbolic link: {symlink}"
            )

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.checkpoint_path, flags, 0o600)
        connection: Any | None = None
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(
                    "checkpoint database must be a regular file: "
                    f"{self.checkpoint_path}"
                )
            if os.name != "nt":
                os.fchmod(descriptor, 0o600)
            self._assert_checkpoint_file_identity(opened)

            connection = await aiosqlite.connect(str(self.checkpoint_path))
            self._assert_checkpoint_file_identity(opened)
            checkpointer = AsyncSqliteSaver(connection)
            await checkpointer.setup()
            self._assert_checkpoint_file_identity(opened)
            self._checkpoint_connection = connection
            self._checkpointer = checkpointer
            return checkpointer
        except BaseException:
            if connection is not None:
                await connection.close()
            raise
        finally:
            os.close(descriptor)

    def _assert_checkpoint_file_identity(self, opened: os.stat_result) -> None:
        current = self.checkpoint_path.lstat()
        if not stat.S_ISREG(current.st_mode):
            raise OSError(
                f"checkpoint database cannot be a symbolic link: {self.checkpoint_path}"
            )
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError(
                "checkpoint database changed during initialization: "
                f"{self.checkpoint_path}"
            )

    def _memory_prompt(self) -> str:
        """Return the long-term memory read at the start of this session.

        Memory is consolidated in the background and may be rewritten while a
        session runs. Re-reading it for each request would change the system
        prompt and invalidate the provider's cached prefix for the whole
        conversation, so new memories take effect from the next session.
        """
        if self.memory_manager is None:
            return ""
        if self._memory_snapshot is None:
            self._memory_snapshot = self.memory_manager.load_prompt()
        return self._memory_snapshot

    def refresh_memory_snapshot(self) -> None:
        """Re-read long-term memory on the next request (explicit user change)."""
        self._memory_snapshot = None

    def _system_prompt(self, *, consume_hook_prompts: bool = True) -> str:
        hook_prompts = (
            self.hook_engine.get_prompt_messages()
            if self.hook_engine and consume_hook_prompts
            else None
        )
        parts = [
            build_system_prompt(
                hook_prompts=hook_prompts,
                coordinator_mode=self.coordinator_mode,
                agent_catalog=self._agent_catalog_list or None,
            ),
            build_environment_context(
                self.work_dir,
                self.active_skills,
                self._skill_catalog,
                self._agent_catalog,
            ),
        ]
        if self.instructions_content:
            parts.append(self.instructions_content)
        if self.plan_mode:
            parts.append(build_plan_mode_reminder(str(self._get_plan_path())))
        memory = self._memory_prompt()
        if memory:
            parts.append("# Long-term memory\n" + memory)
        deferred = self.registry.get_deferred_tool_names()
        if deferred:
            parts.append(
                "Deferred tools are available through ToolSearch:\n"
                + "\n".join(deferred)
            )
        return "\n\n".join(part for part in parts if part)

    async def _ensure_graph(self) -> Any:
        if self.model is None:
            raise RuntimeError("LangChainRuntimeAgent requires a LangChain chat model")
        checkpointer = await self._ensure_checkpointer()
        permission_checker = (
            self._active_permission_checker or self.permission_checker
        )
        signature = (
            tuple(
                (tool.name, self.registry.is_enabled(tool.name))
                for tool in self.registry.list_tools()
            ),
            self._system_prompt(consume_hook_prompts=False),
            self.execution_scope_id,
            self.max_iterations,
            id(permission_checker),
        )
        if self._graph is not None and signature == self._graph_signature:
            return self._graph
        self._graph = build_mewcode_graph(
            self.model,
            self.registry,
            permission_checker=permission_checker,
            hook_engine=self.hook_engine,
            system_prompt=signature[1],
            checkpointer=checkpointer,
            execution_scope_id=self.execution_scope_id,
            execution_scope_initializer=self._initialize_execution_scope,
            plan_path_provider=lambda: str(self._get_plan_path()),
            notification_provider=self._drain_model_notifications,
            system_prompt_provider=self._system_prompt,
            tool_result_session_dir=self.session_dir,
            compaction_handler=self._compact_before_model,
            max_model_calls=self.max_iterations,
            cancellation_reporter=self._report_tool_cancellation,
        )
        self._graph_signature = signature
        return self._graph

    async def _initialize_execution_scope(
        self, tool: Any, context: ToolExecutionContext | None
    ) -> None:
        del tool
        await self.ensure_execution_scope(context)

    async def run(
        self, conversation: ConversationManager
    ) -> AsyncIterator[RuntimeEvent]:
        self._current_conversation = conversation
        self._conversation = conversation
        self._active_permission_mode = self.permission_mode
        if self.plan_mode:
            # The checker only allows the plan file once it knows the path; the
            # per-run snapshot below must already carry it.
            self._get_plan_path()
        self._active_permission_checker = snapshot_permission_checker(
            self.permission_checker
        )
        self._graph_signature = None
        await self._begin_history_request(conversation)
        cancelled = False
        try:
            async for event in self._authorize_hooks(interactive=True):
                yield event
            async for event in self._run_graph(conversation):
                yield event
        except asyncio.CancelledError:
            cancelled = True
            try:
                async with asyncio.timeout(self._cancel_reconciliation_timeout):
                    await self._complete_cancelled_tool_calls(conversation)
            except TimeoutError:
                self._publish_unmatched_cancellations()
                log.warning("Timed out reconciling cancelled tool calls")
            raise
        except ModelCallLimitExceeded as exc:
            yield ErrorEvent(str(exc))
        except GraphRecursionError:
            yield ErrorEvent("Agent graph reached its internal recursion safety limit")
        except Exception as exc:
            log.exception("LangChain runtime failed")
            yield ErrorEvent(str(exc))
        finally:
            self._restore_deferred_history(conversation)
            if cancelled:
                try:
                    async with asyncio.timeout(self._cancel_history_timeout):
                        await self._finish_history_request(conversation)
                except TimeoutError:
                    log.warning("Timed out finalizing cancelled history request")
            else:
                await self._finish_history_request(conversation)
            self._active_permission_checker = None
            self._active_permission_mode = None
            self._graph_signature = None

    async def _complete_cancelled_tool_calls(
        self, conversation: ConversationManager
    ) -> None:
        """Close tool-call/result pairs before a cancelled run is abandoned."""

        graph = await self._ensure_graph()
        snapshot = await graph.aget_state(self._config())
        messages = snapshot.values.get("messages", [])
        pending: dict[str, str] = {}
        for message in messages:
            if isinstance(message, AIMessage):
                for call in message.tool_calls:
                    call_id = str(call.get("id", ""))
                    if call_id:
                        pending[call_id] = str(call.get("name", ""))
            elif isinstance(message, ToolMessage):
                pending.pop(str(message.tool_call_id), None)
        if not pending:
            self._publish_unmatched_cancellations()
            return

        contents: dict[str, str] = {}
        for call_id, tool_name in pending.items():
            reported_name, outcome = self._tool_cancellations.pop(
                call_id,
                (tool_name, CancellationResult(CancellationStatus.UNKNOWN)),
            )
            display_name = reported_name or tool_name
            contents[call_id] = outcome.llm_text(display_name)
            self._cancellation_notifications.append((display_name, outcome))
        tool_messages = [
            ToolMessage(
                content=contents[call_id],
                tool_call_id=call_id,
                name=tool_name or None,
                status="error",
            )
            for call_id, tool_name in pending.items()
        ]
        await graph.aupdate_state(
            self._config(),
            {"messages": tool_messages},
            as_node="tools",
        )

        existing_results = {
            result.tool_use_id
            for message in conversation.history
            for result in message.tool_results
        }
        missing_results = [
            ToolResultBlock(call_id, contents[call_id], is_error=True)
            for call_id in pending
            if call_id not in existing_results
        ]
        for result in missing_results:
            conversation.add_tool_results_message(
                [result],
                message_id=f"tool-result:{result.tool_use_id}",
            )
        self._checkpoint_id = None
        self._conversation_cursors[id(conversation)] = len(conversation.history)

    def _report_tool_cancellation(
        self,
        tool_id: str,
        tool_name: str,
        outcome: CancellationResult,
    ) -> None:
        self._tool_cancellations.setdefault(tool_id, (tool_name, outcome))

    def _publish_unmatched_cancellations(self) -> None:
        self._cancellation_notifications.extend(self._tool_cancellations.values())
        self._tool_cancellations.clear()

    def take_cancellation_notifications(
        self,
    ) -> list[tuple[str, CancellationResult]]:
        notifications = list(self._cancellation_notifications)
        self._cancellation_notifications.clear()
        return notifications

    async def _run_graph(
        self, conversation: ConversationManager
    ) -> AsyncIterator[RuntimeEvent]:
        graph = await self._ensure_graph()
        snapshot = await graph.aget_state(self._config())
        pending_interrupts = self._pending_snapshot_interrupts(snapshot)
        await self._run_lifecycle_hook_once("startup")
        await self._run_lifecycle_hook("session_start")
        for event in self._drain_hook_events():
            yield event

        cursor = self._conversation_cursors.get(id(conversation), 0)
        pending = ConversationManager(history=list(conversation.history[cursor:]))
        deferred_history: list[Any] = []
        if pending_interrupts:
            # New frontend messages must not be inserted between the persisted
            # AI tool call and the ToolMessage produced when the old interrupt
            # resumes. Hold them until that interrupted graph run has finished.
            deferred_history = list(pending.history)
            if deferred_history:
                self._deferred_histories[id(conversation)] = deferred_history
                conversation.replace_history(list(conversation.history[:cursor]))
            resume_values: dict[str, Any] = {}
            for interrupt_id, payload in pending_interrupts:
                event = self._interrupt_event(payload)
                future = asyncio.get_running_loop().create_future()
                self._pending_responses[event.request_id] = future
                try:
                    yield event
                    response = await future
                finally:
                    self._pending_responses.pop(event.request_id, None)
                resume_values[interrupt_id] = self._normalize_response(response)
            graph_input: Any = Command(resume=resume_values)
        else:
            cursor = self._conversation_cursors.get(id(conversation), 0)
            pending = ConversationManager(history=list(conversation.history[cursor:]))
            graph_input = {
                "messages": conversation_to_langchain_messages(pending),
                "model_call_count": 0,
            }
        turn = 1
        max_tokens_escalated = False
        output_recoveries = 0
        while True:
            translator = _StreamTranslator()
            # Memory citations stay in history for the memory pipeline but are
            # never shown to the user.
            citations = CitationFilter()
            interrupted: list[tuple[str, Mapping[str, Any]]] = []
            streamed_text = False
            model_stop_reason: str | None = None
            complete_input_tokens = 0
            complete_output_tokens = 0
            complete_usage_messages: set[int] = set()
            async for part in graph.astream(
                graph_input,
                config=self._config(),
                stream_mode=["messages", "updates", "custom"],
                version="v2",
            ):
                if not isinstance(part, Mapping):
                    continue
                for hook_event in self._drain_hook_events():
                    yield hook_event
                if part.get("type") == "custom":
                    custom_event = part.get("data")
                    if isinstance(
                        custom_event,
                        (CompactNotification, ErrorEvent, RetryEvent, ToolActivityEvent),
                    ):
                        yield custom_event
                    continue
                for stream_event in translator.accept(part):
                    if isinstance(stream_event, TextDelta):
                        streamed_text = True
                        visible = citations.feed(stream_event.text)
                        if visible:
                            yield StreamText(visible)
                    elif isinstance(stream_event, ThinkingDelta):
                        yield ThinkingText(stream_event.text)
                data = part.get("data")
                if isinstance(data, Mapping):
                    model_update = data.get("model")
                    if isinstance(model_update, Mapping):
                        raw_messages = model_update.get("messages", [])
                        if isinstance(raw_messages, BaseMessage):
                            raw_messages = [raw_messages]
                        for message in raw_messages:
                            if not isinstance(message, AIMessage):
                                continue
                            tail = citations.flush()
                            if tail:
                                yield StreamText(tail)
                            message_key = id(message)
                            if (
                                message.usage_metadata is not None
                                and message_key not in complete_usage_messages
                            ):
                                complete_usage_messages.add(message_key)
                                complete_input_tokens += int(
                                    message.usage_metadata.get("input_tokens", 0)
                                )
                                complete_output_tokens += int(
                                    message.usage_metadata.get("output_tokens", 0)
                                )
                                # The completed message carries the aggregated
                                # usage of exactly one model call, streamed or not.
                                yield ModelUsageEvent(
                                    *normalize_usage_metadata(message.usage_metadata)
                                )
                            # 以最后一次模型调用为准：前一次调用的截断标记不能
                            # 延续到之后没有携带停止原因的响应上。
                            model_stop_reason = _stop_reason_from_metadata(
                                message.response_metadata
                            )
                            if (
                                not streamed_text
                                and isinstance(message.content, str)
                                and message.content
                            ):
                                visible = strip_citations(message.content)
                                if visible:
                                    yield StreamText(visible)
                            for call in message.tool_calls:
                                call_id = str(call.get("id", ""))
                                yield ToolUseEvent(
                                    str(call.get("name", "")),
                                    call_id,
                                    dict(call.get("args") or {}),
                                )
                        streamed_text = False
                for result in _apply_update(part, conversation):
                    yield ToolResultEvent(
                        result.tool_call_id,
                        result.tool_name,
                        result.output,
                        result.is_error,
                        result.elapsed,
                    )
                    yield TurnComplete(turn)
                    turn += 1
                if isinstance(data, Mapping) and "__interrupt__" in data:
                    for item in data["__interrupt__"]:
                        value = getattr(item, "value", None)
                        if isinstance(value, Mapping):
                            interrupted.append((str(getattr(item, "id", "")), value))

                # LangGraph has already checkpointed every message represented by
                # this stream part. Keep the frontend cursor aligned even if a
                # later model call in the same run fails or is cancelled.
                self._conversation_cursors[id(conversation)] = len(
                    conversation.history
                )

            tail = citations.flush()
            if tail:
                yield StreamText(tail)
            stop_reason = model_stop_reason or "end_turn"
            usage_anchor: tuple[int, int, int, int] | None = None
            for stream_event in translator.finish():
                if isinstance(stream_event, StreamEnd):
                    if model_stop_reason is None:
                        stop_reason = stream_event.stop_reason
                    input_tokens = stream_event.input_tokens
                    output_tokens = stream_event.output_tokens
                    if input_tokens == 0 and output_tokens == 0:
                        input_tokens = complete_input_tokens
                        output_tokens = complete_output_tokens
                    self.total_input_tokens += input_tokens
                    self.total_output_tokens += output_tokens
                    usage_anchor = (
                        input_tokens,
                        output_tokens,
                        stream_event.cache_read,
                        stream_event.cache_creation,
                    )
                    yield UsageEvent(self.total_input_tokens, self.total_output_tokens)
            if translator.last_usage is not None:
                usage = translator.last_usage
                usage_anchor = (
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.cache_read,
                    usage.cache_creation,
                )
            if usage_anchor is not None:
                conversation.record_usage_anchor(*usage_anchor)

            if interrupted:
                resume_values = {}
                for interrupt_id, payload in interrupted:
                    event = self._interrupt_event(payload)
                    future = asyncio.get_running_loop().create_future()
                    self._pending_responses[event.request_id] = future
                    try:
                        yield event
                        response = await future
                    finally:
                        self._pending_responses.pop(event.request_id, None)
                    resume_values[interrupt_id] = self._normalize_response(response)
                graph_input = Command(resume=resume_values)
                continue

            if stop_reason == "max_tokens":
                retry_reason: str | None = None
                if not max_tokens_escalated:
                    max_tokens_escalated = True
                    retry_reason = "max_tokens escalation"
                elif output_recoveries < MAX_OUTPUT_TOKENS_RECOVERIES:
                    output_recoveries += 1
                    retry_reason = (
                        "max_tokens recovery "
                        f"{output_recoveries}/{MAX_OUTPUT_TOKENS_RECOVERIES}"
                    )
                if retry_reason is not None:
                    continuation = OUTPUT_LIMIT_CONTINUATION
                    if output_recoveries:
                        continuation += " Break remaining work into smaller pieces."
                    conversation.add_user_message(continuation)
                    graph_input = {
                        "messages": conversation_to_langchain_messages(
                            ConversationManager(history=[conversation.history[-1]])
                        )
                    }
                    graph = await self._ensure_graph()
                    yield RetryEvent(retry_reason)
                    continue
            else:
                output_recoveries = 0

            if deferred_history:
                self._deferred_histories.pop(id(conversation), None)
                conversation.history.extend(deferred_history)
                graph_input = {
                    "messages": conversation_to_langchain_messages(
                        ConversationManager(history=list(deferred_history))
                    ),
                    "model_call_count": 0,
                }
                deferred_history = []
                continue

            self._checkpoint_id = None
            self._conversation_cursors[id(conversation)] = len(conversation.history)
            self._loop_count += 1
            await self._run_lifecycle_hook("turn_end")
            await self._run_lifecycle_hook("session_end")
            for event in self._drain_hook_events():
                yield event
            yield LoopComplete(turn)
            break

    def _restore_deferred_history(
        self, conversation: ConversationManager
    ) -> None:
        deferred_history = self._deferred_histories.pop(id(conversation), [])
        if deferred_history:
            conversation.history.extend(deferred_history)

    @staticmethod
    def _normalize_response(response: Any) -> Any:
        return getattr(response, "value", response)

    @staticmethod
    def _interrupt_event(
        payload: Mapping[str, Any],
    ) -> PermissionRequest | AskUserEvent | PlanApprovalRequest:
        request_id = str(payload.get("request_id", ""))
        kind = payload.get("kind")
        if kind == "ask_user":
            questions = payload.get("questions", [])
            return AskUserEvent(
                request_id,
                list(questions) if isinstance(questions, list) else [],
            )
        if kind == "plan_approval":
            return PlanApprovalRequest(
                request_id,
                str(payload.get("plan_path", "")),
                str(payload.get("plan_content", "")),
            )
        return PermissionRequest(
            request_id=request_id,
            tool_name=str(payload.get("tool_name", "")),
            description=str(payload.get("description", "")),
            arguments=dict(payload.get("arguments") or {}),
            allow_session=bool(payload.get("allow_session", False)),
            allow_always=bool(payload.get("allow_always", True)),
        )

    def submit_interrupt_response(self, request_id: str, response: Any) -> None:
        future = self._pending_responses.get(request_id)
        if future is None or future.done():
            raise ValueError(f"no pending interrupt request: {request_id}")
        future.set_result(response)

    def submit_plan_approval(
        self,
        request_id: str,
        permission_mode: PermissionMode | None,
        feedback: str = "",
    ) -> None:
        """Apply an approved execution mode and resume the interrupted graph.

        ``None`` keeps planning: plan mode stays active and ``feedback`` (may be
        empty) goes back to the model.
        """

        if permission_mode not in {
            None,
            PermissionMode.DONT_ASK,
            PermissionMode.BYPASS,
        }:
            raise ValueError(
                "plan approval mode must be dontAsk or bypassPermissions"
            )
        future = self._pending_responses.get(request_id)
        if future is None or future.done():
            raise ValueError(f"no pending interrupt request: {request_id}")
        if permission_mode is None:
            future.set_result({"approved": False, "feedback": feedback.strip()})
            return
        self.set_permission_mode(permission_mode)
        self._active_permission_mode = permission_mode
        if self._active_permission_checker is not None:
            self._active_permission_checker.mode = permission_mode
            if permission_mode != PermissionMode.PLAN:
                self._active_permission_checker.plan_file_path = ""
        future.set_result(
            {
                "approved": True,
                "permission_mode": permission_mode.value,
            }
        )

    def _pending_snapshot_interrupts(
        self, snapshot: Any
    ) -> list[tuple[str, Mapping[str, Any]]]:
        next_nodes = tuple(getattr(snapshot, "next", ()) or ())
        interrupts = tuple(getattr(snapshot, "interrupts", ()) or ())
        if interrupts and not next_nodes:
            log.error(
                "Inconsistent LangGraph checkpoint for session %s: next=%r, "
                "interrupt_count=%d",
                self.session_id,
                next_nodes,
                len(interrupts),
            )
            raise RuntimeError(
                "会话恢复失败：检测到不完整的 LangGraph checkpoint；"
                "为避免破坏消息历史，未继续执行"
            )
        pending: list[tuple[str, Mapping[str, Any]]] = []
        for item in interrupts:
            value = getattr(item, "value", None)
            interrupt_id = str(getattr(item, "id", ""))
            if not interrupt_id or not isinstance(value, Mapping):
                log.error(
                    "Invalid LangGraph interrupt for session %s: "
                    "has_id=%s, payload_type=%s",
                    self.session_id,
                    bool(interrupt_id),
                    type(value).__name__,
                )
                raise RuntimeError(
                    "会话恢复失败：待处理审批数据不完整；"
                    "为避免破坏消息历史，未继续执行"
                )
            pending.append((interrupt_id, value))
        return pending

    async def has_pending_interrupt(self) -> bool:
        graph = await self._ensure_graph()
        snapshot = await graph.aget_state(self._config())
        return bool(self._pending_snapshot_interrupts(snapshot))

    async def run_to_completion(
        self,
        task: str,
        conversation: ConversationManager | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        event_sink: Callable[[RuntimeEvent], None] | None = None,
    ) -> str:
        conversation = conversation or ConversationManager()
        if task:
            conversation.add_user_message(task)
        text: list[str] = []
        async for event in self.run(conversation):
            if event_sink is not None:
                event_sink(event)
            if isinstance(event, StreamText):
                text.append(event.text)
                if event_callback:
                    event_callback({"type": "stream_text", "text": event.text})
            elif isinstance(event, ErrorEvent):
                raise RuntimeError(event.message)  # noqa: TRY004 - runtime failure
            elif isinstance(event, PermissionRequest):
                response = noninteractive_permission_response(
                    PermissionMode(self.permission_mode)
                )
                self.submit_interrupt_response(event.request_id, response)
            elif isinstance(event, AskUserEvent):
                self.submit_interrupt_response(event.request_id, {})
            elif isinstance(event, PlanApprovalRequest):
                self.submit_interrupt_response(event.request_id, {"approved": False})
            elif isinstance(event, UsageEvent) and event_callback:
                event_callback(
                    {
                        "type": "usage",
                        "usage": {
                            "inputTokens": event.input_tokens,
                            "outputTokens": event.output_tokens,
                        },
                    }
                )
        if text:
            return "".join(text)
        state = await self.get_state()
        for message in reversed(state.get("messages", [])):
            if getattr(message, "type", "") == "ai":
                content = message.content
                return content if isinstance(content, str) else str(content)
        return ""

    async def get_state(self) -> Mapping[str, Any]:
        graph = await self._ensure_graph()
        snapshot = await graph.aget_state(self._config())
        return snapshot.values

    async def replace_session(
        self,
        session_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        if not session_id:
            raise ValueError("session_id must not be empty")
        self.session_id = session_id
        self.session_dir = ensure_session_dir(self.work_dir, session_id)
        self.total_input_tokens = max(input_tokens, 0)
        self.total_output_tokens = max(output_tokens, 0)
        self._loop_count = 0
        self._checkpoint_id = None
        self._conversation_cursors.clear()
        self._deferred_histories.clear()
        self._current_conversation = None
        self._conversation = None
        self._fork_conversation = None
        self.recovery_state = RecoveryState()
        self.active_skills.clear()
        self._plan_path_cache = None
        self._memory_snapshot = None
        if self.permission_checker is not None:
            self.permission_checker.plan_file_path = ""
        self._graph = None
        self._graph_signature = None

    async def clear_session(self) -> None:
        checkpointer = await self._ensure_checkpointer()
        delete = getattr(checkpointer, "adelete_thread", None)
        if callable(delete):
            await cast(Callable[[str], Awaitable[Any]], delete)(self.session_id)
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self._checkpoint_id = None
        self._conversation_cursors.clear()

    async def delete_session(self, session_id: str) -> bool:
        checkpointer = await self._ensure_checkpointer()
        delete = getattr(checkpointer, "adelete_thread", None)
        if not callable(delete):
            return False
        await cast(Callable[[str], Awaitable[Any]], delete)(session_id)
        cleanup_tool_results(ensure_session_dir(self.work_dir, session_id))
        return True

    async def has_session(self, session_id: str) -> bool:
        graph = await self._ensure_graph()
        snapshot = await graph.aget_state(
            {
                "configurable": {"thread_id": session_id},
                "recursion_limit": self._graph_recursion_limit(),
            }
        )
        return bool(snapshot.values.get("messages"))

    async def restore_conversation(self) -> ConversationManager:
        state = await self.get_state()
        conversation, _ = langchain_messages_to_conversation(
            state.get("messages", [])
        )
        self._conversation_cursors[id(conversation)] = len(conversation.history)
        return conversation

    async def rewind_conversation(
        self, conversation: ConversationManager, message_index: int
    ) -> None:
        """Replace the active checkpoint head and frontend projection together."""

        if not 0 <= message_index <= len(conversation.history):
            raise ValueError("message_index is outside the conversation history")
        history = list(conversation.history[:message_index])
        await self._replace_checkpoint_history(history)
        conversation.replace_history(history)
        self._conversation_cursors[id(conversation)] = len(history)

    async def _replace_checkpoint_history(self, history: list[Any]) -> None:
        graph = await self._ensure_graph()
        replacement = conversation_to_langchain_messages(
            ConversationManager(history=list(history))
        )
        await graph.aupdate_state(
            self._config(),
            {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *replacement]},
        )
        self._checkpoint_id = None

    async def manual_compact(
        self, conversation: ConversationManager, focus: str = ""
    ) -> CompactNotification | ErrorEvent:
        if self.model is None:
            return ErrorEvent("压缩失败：当前运行时没有模型")
        result = await auto_compact(
            conversation,
            self.model,
            self.context_window,
            self.session_dir,
            protocol=self.protocol,
            manual=True,
            breaker=self.compact_breaker,
            recovery=self.recovery_state,
            tool_schemas=cast(
                list[Mapping[str, Any]],
                self.registry.get_all_schemas(self.protocol),
            ),
            focus=focus,
        )
        if not isinstance(result, CompactEvent):
            return ErrorEvent(result or "压缩失败：对话历史为空")
        await self._replace_checkpoint_history(list(conversation.history))
        self._conversation_cursors[id(conversation)] = len(conversation.history)
        return CompactNotification(
            result.before_tokens,
            f"上下文已压缩（压缩前 {result.before_tokens:,} tokens）",
            result.boundary,
        )

    async def _compact_before_model(
        self, messages: Sequence[BaseMessage]
    ) -> ModelCompaction | None:
        if self.model is None:
            return None
        conversation, _ = langchain_messages_to_conversation(messages)
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if not isinstance(message, AIMessage) or not message.usage_metadata:
                continue
            usage = message.usage_metadata
            total_tokens = int(usage.get("total_tokens", 0) or 0)
            if total_tokens <= 0:
                total_tokens = int(usage.get("input_tokens", 0) or 0) + int(
                    usage.get("output_tokens", 0) or 0
                )
            if total_tokens > 0:
                anchored, _ = langchain_messages_to_conversation(messages[: index + 1])
                conversation.baseline_tokens = total_tokens
                conversation.last_input_tokens = total_tokens
                conversation.anchor_count = len(anchored.history)
            break
        result = await auto_compact(
            conversation,
            self.model,
            self.context_window,
            self.session_dir,
            protocol=self.protocol,
            breaker=self.compact_breaker,
            recovery=self.recovery_state,
            tool_schemas=cast(
                list[Mapping[str, Any]],
                self.registry.get_all_schemas(self.protocol),
            ),
        )
        if isinstance(result, CompactEvent):
            replacement = conversation_to_langchain_messages(conversation)
            return ModelCompaction(
                messages=replacement,
                event=CompactNotification(
                    result.before_tokens,
                    f"上下文已压缩（压缩前 {result.before_tokens:,} tokens）",
                    result.boundary,
                ),
            )
        if isinstance(result, str):
            return ModelCompaction(messages=None, event=ErrorEvent(result))
        return None

    def set_work_dir(self, work_dir: str) -> None:
        resolved = str(Path(work_dir).expanduser().resolve())
        changed = resolved != self.work_dir
        loaded_hooks = None
        if (
            changed
            and self.hook_engine is not None
            and getattr(self.hook_engine, "authorization_required", False)
            and hasattr(self.hook_engine, "replace_hooks")
        ):
            loaded_hooks = load_project_hooks(resolved)
        if self.permission_checker is not None:
            self.permission_checker.set_project_root(resolved)
        self.work_dir = resolved
        self.session_dir = ensure_session_dir(
            resolved, getattr(self, "session_id", None)
        )
        if self.hook_engine is not None:
            if loaded_hooks is not None:
                self.hook_engine.replace_hooks(loaded_hooks, project_root=resolved)
            else:
                self.hook_engine.set_project_root(resolved)
        if changed:
            self._startup_hook_ran = False
            self._graph_signature = None
            self._plan_path_cache = None
            if self.permission_checker is not None:
                self.permission_checker.plan_file_path = ""
        self._sync_execution_boundary()

    def set_permission_mode(self, mode: PermissionMode) -> None:
        # Validate before changing any agent, permission or Hook state.
        if isinstance(self.permission_checker, PermissionChecker):
            self.permission_checker.validate_mode(mode)
            from mewcode.permissions.child_policy import permission_mode_widens
            from mewcode.teams.manager import TeamManager

            team_manager = getattr(self, "_team_manager", None)
            if (
                mode != self.permission_mode
                and permission_mode_widens(mode, self.permission_mode)
                and isinstance(team_manager, TeamManager)
                and team_manager.has_live_panes()
            ):
                raise ValueError("请先停止独立终端中的子 Agent，再降低父 Agent 权限")
            engine = self.permission_checker.rule_engine
            baseline = getattr(self, "_full_access_rule_snapshot", None)
            if self.permission_mode is PermissionMode.BYPASS and mode is not PermissionMode.BYPASS and baseline is not None:
                current = engine.snapshot_sources()
                if current != baseline:
                    self._pending_rule_review = current
                    raise PermissionRulesChangedError(
                        "Full Access 期间权限规则发生变化，请检查后确认：\n" + engine.source_diff(baseline, current)
                    )
        if self.permission_checker is not None and self.permission_checker.sandbox_manager is not None:
            self.permission_checker.sandbox_manager.policy_for(mode, workspace_root=self.work_dir)
        if isinstance(self.permission_checker, PermissionChecker):
            if mode is PermissionMode.BYPASS:
                if self.permission_mode is not PermissionMode.BYPASS:
                    self._full_access_rule_snapshot = self.permission_checker.rule_engine.snapshot_sources()
            else:
                self._full_access_rule_snapshot = None
            self._pending_rule_review = None
        self.permission_mode = mode
        if self.permission_checker is not None:
            self.permission_checker.mode = mode
        if self.hook_engine is not None:
            self.hook_engine.set_permission_mode(mode)
        if self.permission_checker is not None and mode != PermissionMode.PLAN:
            self.permission_checker.plan_file_path = ""
        self._sync_execution_boundary()

    def accept_permission_rule_changes(self) -> None:
        checker = self.permission_checker
        pending = getattr(self, "_pending_rule_review", None)
        if checker is None or pending is None:
            raise ValueError("请先尝试切换模式，查看权限规则差异")
        if checker.rule_engine.snapshot_sources() != pending:
            raise ValueError("权限规则再次变化，请重新查看差异后确认")
        checker.rule_engine._load_tiers()
        self._full_access_rule_snapshot = pending

    def _sync_execution_boundary(self) -> None:
        policy = None
        if (
            self.permission_checker is not None
            and self.permission_checker.sandbox_manager is not None
        ):
            policy = self.permission_checker.sandbox_manager.policy_for(
                self.permission_mode, workspace_root=self.work_dir
            )
        if self.hook_engine is not None:
            self.hook_engine.set_execution_boundary(
                working_directory=self.work_dir, sandbox_policy=policy
            )
        if self.execution_boundary_changed is not None:
            self.execution_boundary_changed(self.work_dir, self.permission_mode)

    def activate_skill(self, name: str, prompt_body: str) -> None:
        self.active_skills[name] = prompt_body
        self._graph_signature = None

    def clear_active_skills(self) -> None:
        self.active_skills.clear()
        self._graph_signature = None

    def set_skill_catalog(self, catalog: str) -> None:
        self._skill_catalog = catalog
        self._graph_signature = None

    def set_agent_catalog(
        self,
        catalog: str,
        catalog_list: list[tuple[str, str]] | None = None,
    ) -> None:
        self._agent_catalog = catalog
        if catalog_list is not None:
            self._agent_catalog_list = catalog_list
        self._graph_signature = None

    def _get_plan_path(self) -> Path:
        if self._plan_path_cache is None:
            root = absolute_path(self.work_dir)
            plans_dir = root / ".mewcode" / "plans"
            ensure_secure_directory(plans_dir, root=root)
            self._plan_path_cache = plans_dir / f"plan-{self.session_id}.md"
        if self.permission_checker is not None:
            self.permission_checker.plan_file_path = str(self._plan_path_cache)
        return self._plan_path_cache

    async def _authorize_hooks(
        self, *, interactive: bool
    ) -> AsyncIterator[PermissionRequest]:
        if self.hook_engine is None:
            return
        for hook in self.hook_engine.pending_authorizations():
            if self.permission_mode == PermissionMode.DONT_ASK:
                continue
            if not interactive:
                self.hook_engine.deny_for_session(hook.id)
                continue
            action = hook.action
            detail = action.command or action.message or action.url or action.type
            request_id = f"hook-{hook.id}-{uuid.uuid4().hex[:8]}"
            event = PermissionRequest(
                request_id,
                "Hook",
                f"Hook '{hook.id}' ({hook.event}): {detail}",
                {},
                allow_session=True,
                allow_always=True,
            )
            future = asyncio.get_running_loop().create_future()
            self._pending_responses[request_id] = future
            try:
                yield event
                response = self._normalize_response(await future)
            finally:
                self._pending_responses.pop(request_id, None)
            if response in {"allow", "allow_session", "allow_always"}:
                self.hook_engine.allow_for_session(hook.id)
                if response == "allow_always":
                    self.hook_engine.persist_allow(hook)
            else:
                self.hook_engine.deny_for_session(hook.id)

    async def _run_lifecycle_hook_once(self, event: str) -> None:
        if self._startup_hook_ran:
            return
        await self._run_lifecycle_hook(event)
        self._startup_hook_ran = True

    async def _run_lifecycle_hook(self, event: str) -> None:
        if self.hook_engine is None:
            return
        await self.hook_engine.run_hooks(event, HookContext(event_name=event))

    def _drain_hook_events(self) -> list[HookEvent]:
        if self.hook_engine is None:
            return []
        return [
            HookEvent(
                hook_id=notification.hook_id,
                event=notification.event,
                output=notification.output,
                success=notification.success,
            )
            for notification in self.hook_engine.drain_notifications()
        ]

    def _drain_model_notifications(self) -> list[BaseMessage]:
        messages: list[BaseMessage] = []
        message_metadata = {RUNTIME_NOTIFICATION_MESSAGE_KEY: True}
        if self.team_name and self._team_manager is not None:
            mailbox = self._team_manager.get_mailbox(self.team_name)
            if mailbox is not None:
                with consume_messages(mailbox, self.agent_id) as batch:
                    messages.extend(
                        HumanMessage(
                            content=(
                                f"[{message.message_type} from {message.from_agent}] "
                                f"{message.content}"
                            ),
                            additional_kwargs=message_metadata,
                        )
                        for message in batch
                    )
        if self.notification_fn:
            messages.extend(
                HumanMessage(
                    content=f"<system-reminder>\n{note}\n</system-reminder>",
                    additional_kwargs=message_metadata,
                )
                for note in self.notification_fn()
            )
        return messages

    async def _begin_history_request(self, conversation: ConversationManager) -> None:
        begin = getattr(self.file_history, "begin_request", None)
        if not callable(begin):
            return
        await self._ensure_history_scope()
        index = next(
            (
                i
                for i in range(len(conversation.history) - 1, -1, -1)
                if conversation.history[i].role == "user"
            ),
            len(conversation.history),
        )
        text = (
            str(conversation.history[index].content)[:120]
            if index < len(conversation.history)
            else "request"
        )
        result = begin(index, text)
        if inspect.isawaitable(result):
            await result

    async def _finish_history_request(self, conversation: ConversationManager) -> None:
        snapshot = getattr(self.file_history, "make_snapshot", None)
        if not callable(snapshot):
            return
        await self._ensure_history_scope()
        result = snapshot(len(conversation.history), "request completed or interrupted")
        if inspect.isawaitable(result):
            await result

    async def _ensure_history_scope(self) -> None:
        if (
            self.file_history is None
            or getattr(self.file_history, "_worker", None) is None
        ):
            return
        context = self._execution_scope_context
        if context is None and self.permission_checker is not None:
            build_context = getattr(self.permission_checker, "execution_context", None)
            if not callable(build_context):
                build_context = getattr(
                    self.permission_checker, "_execution_context", None
                )
            if callable(build_context):
                context = replace(
                    cast(ToolExecutionContext, build_context()),
                    execution_scope_id=self.execution_scope_id,
                )
        await self.ensure_execution_scope(context)

    def _file_worker(self) -> Any | None:
        for tool in self.registry.list_tools():
            worker = getattr(tool, "_file_worker", None)
            if worker is not None and callable(getattr(worker, "create_scope", None)):
                return worker
        return None

    async def ensure_execution_scope(
        self,
        context: ToolExecutionContext | None,
        *,
        parent_scope_id: str | None = None,
        history_parent_scope_id: str | None = None,
        task_id: str | None = None,
        allow_missing_context: bool = False,
    ) -> str:
        worker = self._file_worker()
        if worker is None:
            return self.execution_scope_id
        async with self._execution_scope_lock:
            if self._execution_scope_closed:
                raise RuntimeError("execution scope is closed")
            if self._execution_scope_created:
                if (
                    parent_scope_id is not None
                    and parent_scope_id != self._execution_scope_parent_id
                ):
                    raise RuntimeError("execution scope parent cannot change")
                if (
                    history_parent_scope_id is not None
                    and history_parent_scope_id
                    != self._execution_scope_history_parent_id
                ):
                    raise RuntimeError("execution scope history parent cannot change")
                return self.execution_scope_id
            if context is None:
                if allow_missing_context:
                    return self.execution_scope_id
                raise RuntimeError("file worker scope requires an authorized context")
            kwargs = {
                "scope_id": self.execution_scope_id,
                "parent_scope_id": parent_scope_id,
                "history_parent_scope_id": history_parent_scope_id,
                "task_id": task_id,
            }
            try:
                created = await worker.create_scope(context, **kwargs)
            except TypeError:
                created = await worker.create_scope(
                    context,
                    scope_id=self.execution_scope_id,
                    parent_scope_id=parent_scope_id,
                )
            if created != self.execution_scope_id:
                raise RuntimeError("file worker returned an invalid execution scope")
            self._execution_scope_created = True
            self._execution_scope_parent_id = parent_scope_id
            self._execution_scope_history_parent_id = history_parent_scope_id
            self._execution_scope_context = context
            return self.execution_scope_id

    async def close_execution_scope(
        self,
        status: str = "completed",
        context: ToolExecutionContext | None = None,
    ) -> None:
        worker = self._file_worker()
        if (
            worker is not None
            and self._execution_scope_created
            and not self._execution_scope_closed
        ):
            close_context = context or self._execution_scope_context
            if close_context is not None:
                try:
                    await worker.close_scope(
                        self.execution_scope_id, close_context, status=status
                    )
                except TypeError:
                    await worker.close_scope(self.execution_scope_id, close_context)
        self._execution_scope_closed = True
        owned = self._owned_file_worker
        self._owned_file_worker = None
        if owned is not None and callable(getattr(owned, "close", None)):
            result = owned.close()
            if inspect.isawaitable(result):
                await result

    async def close(self, status: str = "completed") -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await asyncio.wait_for(
                self.close_execution_scope(status), timeout=5.0
            )
        except TimeoutError:
            log.warning("Timed out closing the agent execution scope")
        await self._run_lifecycle_hook("shutdown")
        if self._checkpoint_connection is not None:
            try:
                await asyncio.wait_for(
                    self._checkpoint_connection.close(), timeout=5.0
                )
            except TimeoutError:
                log.warning("Timed out closing the checkpoint connection")
            self._checkpoint_connection = None


__all__ = ["LangChainRuntimeAgent"]
