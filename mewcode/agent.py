# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from pydantic import ValidationError

from mewcode.client import LLMClient
from mewcode.context import (
    CompactBoundary,
    CompactCircuitBreaker,
    CompactEvent,
    ContentReplacementRecord,
    ContentReplacementState,
    RecoveryState,
    append_replacement_records,
    apply_tool_result_budget,
    auto_compact,
    create_replacement_state,
    ensure_session_dir,
    load_replacement_records,
    reconstruct_replacement_state,
)
from mewcode.conversation import ConversationManager, ToolResultBlock, ToolUseBlock
from mewcode.conversation import ThinkingBlock as ConvThinkingBlock
from mewcode.memory.auto_memory import MemoryManager
from mewcode.runtime.background_tasks import (
    BackgroundTaskSupervisor,
    ManagedTask,
    TaskKind,
)
from mewcode.permissions import (
    Decision,
    PermissionChecker,
    PermissionMode,
)
from mewcode.hooks import HookContext, HookEngine, ToolRejectedError
from mewcode.hooks.loader import load_project_hooks
from mewcode.hooks.models import Hook
from mewcode.hooks.engine import HookNotification
from mewcode.prompts import build_environment_context, build_plan_mode_reminder, build_system_prompt
from mewcode.tools import ToolRegistry
from mewcode.tools.base import (
    MAX_OUTPUT_CHARS,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ThinkingComplete,
    ThinkingDelta,
    ToolCallComplete,
    ToolCallDelta,
    ToolCallStart,
    Tool,
    ToolExecutionContext,
    ToolResult,
)

log = logging.getLogger(__name__)

MEMORY_EXTRACTION_INTERVAL = 5
MAX_TOKENS_CEILING = 64000
MAX_OUTPUT_TOKENS_RECOVERIES = 3


# ---------------------------------------------------------------------------
# AgentEvent 事件类型
# ---------------------------------------------------------------------------

@dataclass
class StreamText:
    text: str


@dataclass
class ThinkingText:
    text: str


@dataclass
class RetryEvent:
    reason: str
    wait: float = 0.0


@dataclass
class ToolUseEvent:
    tool_name: str
    tool_id: str
    arguments: dict[str, Any]


@dataclass
class ToolResultEvent:
    tool_id: str
    tool_name: str
    output: str
    is_error: bool
    elapsed: float


@dataclass
class TurnComplete:
    turn: int


@dataclass
class LoopComplete:
    total_turns: int


@dataclass
class UsageEvent:
    input_tokens: int
    output_tokens: int


@dataclass
class ErrorEvent:
    message: str


@dataclass
class CompactNotification:
    before_tokens: int
    message: str
    # 结构化 boundary（摘要 + 原文保留尾部），UI/session 层用它持久化 compact_boundary 记录。
    # 失败路径下为 None。
    boundary: "CompactBoundary | None" = None


@dataclass
class HookEvent:
    hook_id: str
    event: str
    output: str
    success: bool


class PermissionResponse(Enum):
    ALLOW = "allow"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"
    ALLOW_ALWAYS = "allow_always"


@dataclass
class PermissionRequest:
    tool_name: str
    description: str
    future: asyncio.Future[PermissionResponse]
    allow_session: bool = False
    allow_always: bool = True


AgentEvent = (
    StreamText
    | ThinkingText
    | RetryEvent
    | ToolUseEvent
    | ToolResultEvent
    | TurnComplete
    | LoopComplete
    | UsageEvent
    | ErrorEvent
    | PermissionRequest
    | CompactNotification
    | HookEvent
)


# ---------------------------------------------------------------------------
# LLM 响应收集器
# ---------------------------------------------------------------------------

@dataclass
class ThinkingBlock:
    thinking: str
    signature: str


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCallComplete] = field(default_factory=list)
    thinking_blocks: list[ThinkingBlock] = field(default_factory=list)
    stop_reason: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_creation: int = 0


class StreamCollector:
    def __init__(self) -> None:
        self.response = LLMResponse()

    async def consume(
        self, stream: AsyncIterator[StreamEvent]
    ) -> AsyncIterator[AgentEvent]:
        async for event in stream:
            if isinstance(event, TextDelta):
                self.response.text += event.text
                yield StreamText(text=event.text)
            elif isinstance(event, ThinkingDelta):
                yield ThinkingText(text=event.text)
            elif isinstance(event, ThinkingComplete):
                self.response.thinking_blocks.append(
                    ThinkingBlock(thinking=event.thinking, signature=event.signature)
                )
            elif isinstance(event, ToolCallStart):
                pass
            elif isinstance(event, ToolCallDelta):
                pass
            elif isinstance(event, ToolCallComplete):
                self.response.tool_calls.append(event)
                yield ToolUseEvent(
                    tool_name=event.tool_name,
                    tool_id=event.tool_id,
                    arguments=event.arguments,
                )
            elif isinstance(event, StreamEnd):
                self.response.stop_reason = event.stop_reason
                self.response.input_tokens = event.input_tokens
                self.response.output_tokens = event.output_tokens
                self.response.cache_read = event.cache_read
                self.response.cache_creation = event.cache_creation


# ---------------------------------------------------------------------------
# tool 批量执行
# ---------------------------------------------------------------------------

@dataclass
class ToolBatch:
    concurrent: bool
    calls: list[ToolCallComplete]


def partition_tool_calls(
    tool_calls: list[ToolCallComplete],
    registry: ToolRegistry,
) -> list[ToolBatch]:
    batches: list[ToolBatch] = []
    for tc in tool_calls:
        tool = registry.get(tc.tool_name)
        safe = tool is not None and tool.is_concurrency_safe and registry.is_enabled(tc.tool_name)

        if safe and batches and batches[-1].concurrent:
            batches[-1].calls.append(tc)
        else:
            batches.append(ToolBatch(concurrent=safe, calls=[tc]))
    return batches


# ---------------------------------------------------------------------------
# streaming 执行器 — 在 LLM streaming 期间启动 tool 执行
# ---------------------------------------------------------------------------

@dataclass
class _ToolExecResult:
    tool_id: str
    tool_name: str
    result: ToolResult
    elapsed: float
    is_unknown: bool


@dataclass
class _PreparedToolCall:
    call: ToolCallComplete
    tool: Tool | None = None
    params: Any | None = None
    execution_context: ToolExecutionContext | None = None
    terminal_result: _ToolExecResult | None = None


class StreamingExecutor:
    def __init__(self) -> None:
        self._tasks: list[tuple[int, asyncio.Task[_ToolExecResult]]] = []
        self._order = 0

    def submit(
        self,
        coro: Any,
    ) -> None:
        task = asyncio.create_task(coro)
        self._tasks.append((self._order, task))
        self._order += 1

    async def collect_results(self) -> list[_ToolExecResult]:
        if not self._tasks:
            return []
        tasks = [t for _, t in sorted(self._tasks, key=lambda x: x[0])]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        out: list[_ToolExecResult] = []
        for r in results:
            if isinstance(r, Exception):
                out.append(_ToolExecResult(
                    tool_id="",
                    tool_name="",
                    result=ToolResult(output=f"Tool execution error: {r}", is_error=True),
                    elapsed=0.0,
                    is_unknown=False,
                ))
            else:
                out.append(r)
        return out


# ---------------------------------------------------------------------------
# Agent 主循环
# ---------------------------------------------------------------------------

class Agent:
    def __init__(
        self,
        client: LLMClient,
        registry: ToolRegistry,
        protocol: str,
        work_dir: str = ".",
        max_iterations: int = 50,
        permission_checker: PermissionChecker | None = None,
        context_window: int = 200_000,
        instructions_content: str = "",
        memory_manager: MemoryManager | None = None,
        hook_engine: HookEngine | None = None,
        task_supervisor: BackgroundTaskSupervisor | None = None,
    ) -> None:
        self.client = client
        self.registry = registry
        self.protocol = protocol
        self.work_dir = work_dir
        self.max_iterations = max_iterations
        self.permission_checker = permission_checker
        self.permission_mode: PermissionMode = (
            permission_checker.mode if permission_checker else PermissionMode.DEFAULT
        )
        self.context_window = context_window
        self.session_dir = ensure_session_dir(work_dir)
        self.compact_breaker = CompactCircuitBreaker()
        self.replacement_state: ContentReplacementState = create_replacement_state()
        # 保存重建工作上下文所需的快照，在 Layer 2 压缩对话后使用：
        # 最近的文件读取和 skill 调用。每次 ReadFile / skill 调用时记录，
        # auto_compact 触发阈值时消费。
        self.recovery_state: RecoveryState = RecoveryState()
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.instructions_content = instructions_content
        self.memory_manager = memory_manager
        self.hook_engine = hook_engine
        self.task_supervisor = task_supervisor or BackgroundTaskSupervisor()
        self._loop_count = 0
        self._extracting = False
        self.session_id: str = ""
        self.active_skills: dict[str, str] = {}
        self._skill_catalog: str = ""
        self._agent_catalog: str = ""
        self._agent_catalog_list: list[tuple[str, str]] = []
        self.agent_id: str = uuid.uuid4().hex[:12]
        self.execution_scope_id: str = f"agent-{uuid.uuid4().hex}"
        self._execution_scope_lock = asyncio.Lock()
        self._execution_scope_created = False
        self._execution_scope_closed = False
        self._execution_scope_parent_id: str | None = None
        self._execution_scope_history_parent_id: str | None = None
        self._execution_scope_context: ToolExecutionContext | None = None
        # Worktree children may own a derived FileWorkerClient.  The parent
        # worker is intentionally never owned here.
        self._owned_file_worker: Any = None
        self.parent_id: str | None = None
        self.trace_id: str | None = None
        self.coordinator_mode: bool = False
        self.team_name: str = ""
        self._team_manager: Any = None
        self.notification_fn: Callable[[], list[str]] | None = None
        self.execution_boundary_changed: (
            Callable[[str, PermissionMode], None] | None
        ) = None
        self.file_history: Any = None
        self._startup_hook_ran = False
        if self.hook_engine is not None and hasattr(
            self.hook_engine, "set_permission_mode"
        ):
            self.hook_engine.set_permission_mode(self.permission_mode)
            if (
                self.permission_checker is not None
                and self.permission_checker.sandbox_manager is not None
            ):
                try:
                    self._sync_hook_execution_boundary()
                except RuntimeError:
                    # Some isolated unit tests inject an uninitialized manager;
                    # the production startup path initializes it first.
                    pass

    def set_work_dir(self, work_dir: str) -> None:
        """Rebind the agent and its permission boundary as one operation."""
        resolved = str(Path(work_dir).expanduser().resolve())
        previous = str(Path(self.work_dir).expanduser().resolve(strict=False))
        changed = resolved != previous
        reload_hooks = bool(
            changed
            and self.hook_engine is not None
            and getattr(self.hook_engine, "authorization_required", False)
            and hasattr(self.hook_engine, "replace_hooks")
        )
        loaded_hooks = None
        if reload_hooks:
            try:
                loaded_hooks = load_project_hooks(resolved)
            except Exception:
                # Clear the old project before surfacing the configuration
                # error; neither normal mode nor BYPASS may run stale Hooks.
                self.work_dir = resolved
                if self.permission_checker is not None:
                    self.permission_checker.set_project_root(resolved)
                self.hook_engine.replace_hooks([], project_root=resolved)
                self._startup_hook_ran = False
                try:
                    self._sync_hook_execution_boundary()
                except Exception:
                    log.exception("Could not sync failed Hook project boundary")
                raise
        if self.permission_checker is not None:
            self.permission_checker.set_project_root(resolved)
        self.work_dir = resolved
        if self.hook_engine is not None and getattr(
            self.hook_engine, "authorization_required", False
        ):
            if reload_hooks:
                self.hook_engine.replace_hooks(loaded_hooks or [], project_root=resolved)
            else:
                self.hook_engine.set_project_root(resolved)
        if changed:
            self._startup_hook_ran = False
        self._sync_hook_execution_boundary()

    @property
    def _transcript_path(self) -> str:
        if self.session_id:
            return str(Path(self.work_dir) / ".mewcode" / "sessions" / f"{self.session_id}.jsonl")
        return ""

    @property
    def plan_mode(self) -> bool:
        return self.permission_mode == PermissionMode.PLAN

    _plan_path_cache: Path | None = None

    def _get_plan_path(self) -> Path:
        if self._plan_path_cache is not None:
            return self._plan_path_cache
        import random
        import datetime
        _ADJECTIVES = ["bold", "bright", "calm", "cool", "deep", "fair", "fast", "fine",
                       "glad", "keen", "kind", "lean", "mild", "neat", "pure", "safe",
                       "slim", "soft", "tall", "warm", "wise", "grand", "swift", "vivid"]
        _NOUNS = ["sketch", "draft", "spark", "bloom", "trail", "ridge", "creek", "grove",
                  "cliff", "cloud", "field", "forge", "frost", "haven", "pearl", "stone",
                  "storm", "river", "tower", "delta", "flame", "orbit", "pulse", "shore"]
        plans_dir = Path(self.work_dir) / ".mewcode" / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%m%d-%H%M")
        slug = f"{random.choice(_ADJECTIVES)}-{random.choice(_NOUNS)}-{ts}"
        self._plan_path_cache = plans_dir / f"{slug}.md"
        return self._plan_path_cache

    def set_permission_mode(self, mode: PermissionMode) -> None:
        self.permission_mode = mode
        if self.permission_checker:
            self.permission_checker.mode = mode
        if self.hook_engine is not None and hasattr(
            self.hook_engine, "set_permission_mode"
        ):
            self.hook_engine.set_permission_mode(mode)
        self._sync_hook_execution_boundary()

    def _sync_hook_execution_boundary(self) -> None:
        policy = None
        if (
            self.permission_checker is not None
            and self.permission_checker.sandbox_manager is not None
        ):
            policy = self.permission_checker.sandbox_manager.policy_for(
                self.permission_mode,
                workspace_root=self.work_dir,
            )
        if self.hook_engine is not None and hasattr(
            self.hook_engine, "set_execution_boundary"
        ):
            self.hook_engine.set_execution_boundary(
                working_directory=self.work_dir,
                sandbox_policy=policy,
            )
        if self.execution_boundary_changed is not None:
            self.execution_boundary_changed(self.work_dir, self.permission_mode)

    def activate_skill(self, name: str, prompt_body: str) -> None:
        self.active_skills[name] = prompt_body

    def clear_active_skills(self) -> None:
        self.active_skills.clear()

    def set_skill_catalog(self, catalog: str) -> None:
        self._skill_catalog = catalog


    def set_agent_catalog(self, catalog: str, catalog_list: list[tuple[str, str]] | None = None) -> None:
        self._agent_catalog = catalog
        if catalog_list is not None:
            self._agent_catalog_list = catalog_list

    def _build_hook_context(self, event: str, **kwargs: str | dict) -> HookContext:
        return HookContext(
            event_name=event,
            tool_name=str(kwargs.get("tool_name", "")),
            tool_args=kwargs.get("tool_args", {}),
            file_path=str(kwargs.get("file_path", "")),
            message=str(kwargs.get("message", "")),
            error=str(kwargs.get("error", "")),
        )

    def _infer_file_path(self, args: dict) -> str:
        return str(args.get("file_path", args.get("path", "")))

    def _drain_hook_events(self) -> list[HookEvent]:
        if not self.hook_engine:
            return []
        return [
            HookEvent(
                hook_id=n.hook_id,
                event=n.event,
                output=n.output,
                success=n.success,
            )
            for n in self.hook_engine.drain_notifications()
        ]

    @staticmethod
    def _hook_permission_description(hook: Hook) -> str:
        action = hook.action
        detail = action.command or action.message or action.url or action.type
        return f"Hook '{hook.id}' ({hook.event}): {detail}"

    async def _prepare_hooks(
        self, *, interactive: bool
    ) -> AsyncIterator[PermissionRequest]:
        """Authorize every configured Hook before any lifecycle Hook runs."""
        if self.hook_engine is None:
            return
        self.hook_engine.set_permission_mode(self.permission_mode)
        for hook in self.hook_engine.pending_authorizations():
            if self.permission_mode is PermissionMode.DONT_ASK:
                # A mode-local suppression is not a user DENY.  If the user
                # later returns to an interactive mode, the Hook may prompt.
                continue
            if not interactive:
                self.hook_engine.deny_for_session(hook.id)
                continue

            loop = asyncio.get_running_loop()
            future: asyncio.Future[PermissionResponse] = loop.create_future()
            yield PermissionRequest(
                tool_name="Hook",
                description=self._hook_permission_description(hook),
                future=future,
                allow_session=True,
                allow_always=True,
            )
            response = await future
            if response not in (
                PermissionResponse.ALLOW,
                PermissionResponse.ALLOW_SESSION,
                PermissionResponse.ALLOW_ALWAYS,
            ):
                self.hook_engine.deny_for_session(hook.id)
            else:
                self.hook_engine.allow_for_session(hook.id)
                if response is PermissionResponse.ALLOW_ALWAYS:
                    if not self.hook_engine.persist_allow(hook):
                        log.warning("Could not persist Hook approval for %s", hook.id)

    async def _begin_history_request(self, conversation: ConversationManager) -> None:
        begin = getattr(self.file_history, "begin_request", None)
        if not callable(begin):
            return
        await self._ensure_history_scope()
        index = next((i for i in range(len(conversation.history) - 1, -1, -1)
                      if conversation.history[i].role == "user"), len(conversation.history))
        text = str(conversation.history[index].content)[:120] if index < len(conversation.history) else "request"
        result = begin(index, text)
        if inspect.isawaitable(result):
            await result

    async def _finish_history_request(self, conversation: ConversationManager) -> None:
        if self.file_history is None:
            return
        await self._ensure_history_scope()
        result = self.file_history.make_snapshot(len(conversation.history), "request completed or interrupted")
        if inspect.isawaitable(result):
            await result

    async def run(self, conversation: ConversationManager) -> AsyncIterator[AgentEvent]:
        # Insert environment messages before recording the user-message boundary.
        conversation.inject_environment(build_environment_context(
            self.work_dir, self.active_skills, self._skill_catalog, self._agent_catalog
        ))
        memory_content = self.memory_manager.load() if self.memory_manager else ""
        conversation.inject_long_term_memory(self.instructions_content, memory_content)
        await self._begin_history_request(conversation)
        try:
            async for event in self._run_request(conversation):
                yield event
        finally:
            await self._finish_history_request(conversation)

    async def _run_request(self, conversation: ConversationManager) -> AsyncIterator[AgentEvent]:
        self._current_conversation = conversation
        env_context = build_environment_context(
            self.work_dir, self.active_skills, self._skill_catalog, self._agent_catalog
        )
        async for request in self._prepare_hooks(interactive=True):
            yield request

        if self.hook_engine and not self._startup_hook_ran:
            await self.hook_engine.run_hooks(
                "startup", self._build_hook_context("startup")
            )
            self._startup_hook_ran = True
            for he in self._drain_hook_events():
                yield he

        if self.hook_engine:
            ctx = self._build_hook_context("session_start")
            await self.hook_engine.run_hooks("session_start", ctx)
            for he in self._drain_hook_events():
                yield he

        iteration = 0
        consecutive_unknown = 0
        max_tokens_escalated = False
        output_recoveries = 0

        while True:
            iteration += 1

            if iteration > self.max_iterations:
                yield ErrorEvent(
                    message=f"Agent reached maximum iterations ({self.max_iterations})"
                )
                break

            if self.hook_engine:
                ctx = self._build_hook_context("turn_start")
                await self.hook_engine.run_hooks("turn_start", ctx)
                for he in self._drain_hook_events():
                    yield he

            self._consume_mailbox(conversation)
            if self.notification_fn:
                for note in self.notification_fn():
                    conversation.add_system_reminder(note)

            # Layer 2: 接近 context window 上限时自动 compact（操作原始对话）
            compact_result = await auto_compact(
                conversation,
                self.client,
                self.context_window,
                self.session_dir,
                protocol=self.protocol,
                breaker=self.compact_breaker,
                recovery=self.recovery_state,
                tool_schemas=self.registry.get_all_schemas(self.protocol),
                transcript_path=self._transcript_path,
            )
            if isinstance(compact_result, CompactEvent):
                yield CompactNotification(
                    before_tokens=compact_result.before_tokens,
                    message=f"上下文已压缩（压缩前 {compact_result.before_tokens:,} tokens）",
                    boundary=compact_result.boundary,
                )
                conversation.inject_environment(env_context)
                mem = self.memory_manager.load() if self.memory_manager else ""
                conversation.inject_long_term_memory(
                    self.instructions_content, mem
                )
            elif isinstance(compact_result, str):
                yield ErrorEvent(message=compact_result)

            if self.hook_engine:
                ctx = self._build_hook_context("pre_send")
                await self.hook_engine.run_hooks("pre_send", ctx)
                for he in self._drain_hook_events():
                    yield he

            hook_prompts = (
                self.hook_engine.get_prompt_messages() if self.hook_engine else None
            )
            system = build_system_prompt(
                hook_prompts=hook_prompts,
                coordinator_mode=self.coordinator_mode,
                agent_catalog=self._agent_catalog_list or None,
            )

            if self.plan_mode:
                plan_path = str(self._get_plan_path())
                if self.permission_checker:
                    self.permission_checker.plan_file_path = plan_path
                plan_exists = self._get_plan_path().exists()
                plan_reminder = build_plan_mode_reminder(
                    plan_path, plan_exists, iteration
                )
                conversation.add_system_reminder(plan_reminder)

            if self.hook_engine:
                for note in self.hook_engine.drain_notifications():
                    conversation.add_system_reminder(
                        f"Hook [{note.hook_id}] {note.event}: {note.output}"
                    )

            deferred_names = self.registry.get_deferred_tool_names()
            if deferred_names:
                conversation.add_system_reminder(
                    "The following deferred tools are available via ToolSearch. "
                    "Their schemas are NOT loaded - use ToolSearch with "
                    'query "select:<name>[,<name>...]" to load tool schemas before calling them:\n'
                    + "\n".join(deferred_names)
                )

            tools = self.registry.get_all_schemas(self.protocol)

            # Layer 1: 在 LLM 调用前应用 tool-result budget，确保 api_conv 反映
            # 本轮迭代中所有已发生的写入（system reminders、hook 通知等）。
            # 原始 conversation 不会被修改；替换决策保存在 self.replacement_state 中。
            api_conv, _new_records = apply_tool_result_budget(
                conversation, self.session_dir, self.replacement_state
            )
            if _new_records:
                append_replacement_records(self.session_dir, _new_records)

            collector = StreamCollector()
            llm_stream = self.client.stream(api_conv, system=system, tools=tools)
            async for event in collector.consume(llm_stream):
                yield event

            response = collector.response

            if self.hook_engine:
                ctx = self._build_hook_context("post_receive", message=response.text)
                await self.hook_engine.run_hooks("post_receive", ctx)
                for he in self._drain_hook_events():
                    yield he

            self.total_input_tokens += response.input_tokens
            self.total_output_tokens += response.output_tokens
            yield UsageEvent(
                input_tokens=self.total_input_tokens,
                output_tokens=self.total_output_tokens,
            )

            conv_thinking = [
                ConvThinkingBlock(thinking=tb.thinking, signature=tb.signature)
                for tb in response.thinking_blocks
            ]

            if response.stop_reason == "max_tokens":
                if not max_tokens_escalated:
                    self.client.set_max_output_tokens(MAX_TOKENS_CEILING)
                    max_tokens_escalated = True
                    if response.text:
                        conversation.add_assistant_message(
                            response.text, thinking_blocks=conv_thinking
                        )
                        conversation.add_user_message(
                            "Output token limit hit. Resume directly from where you stopped. "
                            "Do not apologize or repeat previous content. Pick up mid-thought if needed."
                        )
                    yield RetryEvent(reason="max_tokens escalation")
                    continue
                elif output_recoveries < MAX_OUTPUT_TOKENS_RECOVERIES:
                    output_recoveries += 1
                    conversation.add_assistant_message(
                        response.text, thinking_blocks=conv_thinking
                    )
                    conversation.add_user_message(
                        "Output token limit hit. Resume directly from where you stopped. "
                        "Break remaining work into smaller pieces."
                    )
                    yield RetryEvent(
                        reason=f"max_tokens recovery {output_recoveries}/{MAX_OUTPUT_TOKENS_RECOVERIES}"
                    )
                    continue
            else:
                output_recoveries = 0

            if not response.tool_calls:
                conversation.add_assistant_message(
                    response.text, thinking_blocks=conv_thinking
                )
                self._loop_count += 1
                if (
                    self._loop_count % MEMORY_EXTRACTION_INTERVAL == 0
                    and self.memory_manager
                ):
                    self.schedule_memory_extraction(conversation)
                if self.hook_engine:
                    ctx = self._build_hook_context("turn_end")
                    await self.hook_engine.run_hooks("turn_end", ctx)
                    ctx = self._build_hook_context("session_end")
                    await self.hook_engine.run_hooks("session_end", ctx)
                    for he in self._drain_hook_events():
                        yield he
                yield LoopComplete(total_turns=iteration)
                break

            tool_uses = [
                ToolUseBlock(
                    tool_use_id=tc.tool_id,
                    tool_name=tc.tool_name,
                    arguments=tc.arguments,
                )
                for tc in response.tool_calls
            ]
            conversation.add_assistant_message(
                response.text, tool_uses, thinking_blocks=conv_thinking
            )
            # 在 assistant 回复加入历史后锚定实际用量：基线（input + cache + output）
            # 覆盖到当前位置，因此下一轮迭代顶部的 auto-compact 检查只需对
            # 接下来追加的 tool results 做字符估算。
            conversation.record_usage_anchor(
                response.input_tokens,
                response.output_tokens,
                response.cache_read,
                response.cache_creation,
            )

            tool_results: list[ToolResultBlock] = []
            batches = partition_tool_calls(response.tool_calls, self.registry)

            for batch in batches:
                prepared_calls: list[_PreparedToolCall] = []
                for tc in batch.calls:
                    async for item in self._prepare_tool_call(tc):
                        if isinstance(item, _PreparedToolCall):
                            prepared_calls.append(item)
                        else:
                            yield item

                ready_calls = [
                    prepared
                    for prepared in prepared_calls
                    if prepared.terminal_result is None
                ]
                if batch.concurrent and len(ready_calls) > 1:
                    executed_results = list(await asyncio.gather(*[
                        self._execute_authorized_tool(prepared)
                        for prepared in ready_calls
                    ]))
                else:
                    executed_results = [
                        await self._execute_authorized_tool(prepared)
                        for prepared in ready_calls
                    ]

                executed_iter = iter(executed_results)
                for prepared in prepared_calls:
                    executed = prepared.terminal_result is None
                    br = next(executed_iter) if executed else prepared.terminal_result
                    assert br is not None

                    if executed and self.hook_engine:
                        tc = prepared.call
                        file_path = self._infer_file_path(tc.arguments)
                        hook_ctx = self._build_hook_context(
                            "post_tool_use",
                            tool_name=tc.tool_name,
                            tool_args=tc.arguments,
                            file_path=file_path,
                        )
                        await self.hook_engine.run_hooks("post_tool_use", hook_ctx)
                        for he in self._drain_hook_events():
                            yield he

                    if br.is_unknown:
                        consecutive_unknown += 1
                    else:
                        consecutive_unknown = 0

                    content = self._maybe_persist_or_truncate(
                        br.tool_id, br.result.output
                    )
                    tool_results.append(
                        ToolResultBlock(
                            tool_use_id=br.tool_id,
                            content=content,
                            is_error=br.result.is_error,
                        )
                    )
                    yield ToolResultEvent(
                        tool_id=br.tool_id,
                        tool_name=br.tool_name,
                        output=br.result.output,
                        is_error=br.result.is_error,
                        elapsed=br.elapsed,
                    )

            if consecutive_unknown >= 3:
                yield ErrorEvent(
                    message="Agent terminated: too many consecutive unknown tool calls"
                )
                break

            exit_plan_called = any(
                tc.tool_name == "ExitPlanMode" for tc in response.tool_calls
            )
            conversation.add_tool_results_message(tool_results)
            if exit_plan_called:
                yield TurnComplete(turn=iteration)
                yield LoopComplete(total_turns=iteration)
                break

            if self.hook_engine:
                ctx = self._build_hook_context("turn_end")
                await self.hook_engine.run_hooks("turn_end", ctx)
                for he in self._drain_hook_events():
                    yield he
            yield TurnComplete(turn=iteration)


    def _consume_mailbox(self, conversation: ConversationManager) -> None:
        if not self.team_name or not self._team_manager:
            return
        try:
            mailbox = self._team_manager.get_mailbox(self.team_name)
            if mailbox is None:
                return
            messages = mailbox.consume(self.agent_id)
            for msg in messages:
                prefix = f"[Message from {msg.from_agent}]"
                if msg.message_type != "text":
                    prefix = f"[{msg.message_type} from {msg.from_agent}]"
                content = f"{prefix} {msg.content}"
                conversation.add_user_message(content)
        except Exception as e:
            log.debug("Mailbox consumption failed: %s", e)

    def _build_permission_description(
        self, tc: ToolCallComplete, tool: Tool | None = None
    ) -> str:
        if tool is not None and getattr(tool, "authorization_kind", "") == "mcp":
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
                    identity, policy, assessment, hints, tc.arguments
                )
        if tc.tool_name == "Bash":
            return tc.arguments.get("command", tc.tool_name)
        if tc.tool_name in ("ReadFile", "WriteFile", "EditFile"):
            return tc.arguments.get("file_path", tc.tool_name)
        return str(tc.arguments)

    async def _prepare_tool_call(
        self, tc: ToolCallComplete
    ) -> AsyncIterator[PermissionRequest | HookEvent | _PreparedToolCall]:
        start = time.monotonic()
        tool = self.registry.get(tc.tool_name)

        if tool is None:
            yield _PreparedToolCall(
                call=tc,
                terminal_result=_ToolExecResult(
                    tool_id=tc.tool_id,
                    tool_name=tc.tool_name,
                    result=ToolResult(
                        output=f"Error: unknown tool '{tc.tool_name}'",
                        is_error=True,
                    ),
                    elapsed=time.monotonic() - start,
                    is_unknown=True,
                ),
            )
            return

        if not self.registry.is_enabled(tc.tool_name):
            yield _PreparedToolCall(
                call=tc,
                terminal_result=_ToolExecResult(
                    tool_id=tc.tool_id,
                    tool_name=tc.tool_name,
                    result=ToolResult(
                        output=f"Error: tool '{tc.tool_name}' is disabled",
                        is_error=True,
                    ),
                    elapsed=time.monotonic() - start,
                    is_unknown=False,
                ),
            )
            return

        try:
            params = tool.params_model.model_validate(tc.arguments)
        except ValidationError as e:
            yield _PreparedToolCall(
                call=tc,
                terminal_result=_ToolExecResult(
                    tool_id=tc.tool_id,
                    tool_name=tc.tool_name,
                    result=ToolResult(
                        output=f"Parameter validation error: {e}",
                        is_error=True,
                    ),
                    elapsed=time.monotonic() - start,
                    is_unknown=False,
                ),
            )
            return

        canonical_arguments = params.model_dump(mode="python")
        authorized_call = ToolCallComplete(
            tc.tool_id,
            tc.tool_name,
            canonical_arguments,
        )

        if self.hook_engine:
            file_path = self._infer_file_path(canonical_arguments)
            hook_ctx = self._build_hook_context(
                "pre_tool_use",
                tool_name=tc.tool_name,
                tool_args=canonical_arguments,
                file_path=file_path,
            )
            rejection = await self.hook_engine.run_pre_tool_hooks(hook_ctx)
            for he in self._drain_hook_events():
                yield he
            if rejection is not None:
                yield _PreparedToolCall(
                    call=tc,
                    terminal_result=_ToolExecResult(
                        tool_id=tc.tool_id,
                        tool_name=tc.tool_name,
                        result=ToolResult(
                            output=f"Hook rejected: {rejection.reason}",
                            is_error=True,
                        ),
                        elapsed=time.monotonic() - start,
                        is_unknown=False,
                    ),
                )
                return

        execution_context = None
        if self.permission_checker:
            decision = self.permission_checker.check(tool, canonical_arguments)
            execution_context = self._bind_execution_scope(decision.execution_context)

            if decision.effect == "deny":
                yield _PreparedToolCall(
                    call=tc,
                    terminal_result=_ToolExecResult(
                        tool_id=tc.tool_id,
                        tool_name=tc.tool_name,
                        result=ToolResult(
                            output=f"Permission denied: {decision.reason}",
                            is_error=True,
                        ),
                        elapsed=time.monotonic() - start,
                        is_unknown=False,
                    ),
                )
                return

            if decision.effect == "ask":
                loop = asyncio.get_running_loop()
                future: asyncio.Future[PermissionResponse] = loop.create_future()
                is_mcp = getattr(tool, "authorization_kind", "generic") == "mcp"
                desc = self._build_permission_description(authorized_call, tool)
                # 向调用方 yield 权限请求事件，由调用方处理
                yield PermissionRequest(
                    tool_name=tc.tool_name,
                    description=desc,
                    future=future,
                    allow_session=(
                        is_mcp and decision.persistence_allowed
                    ),
                    allow_always=(not is_mcp or decision.persistence_allowed),
                )
                response = await future

                if (
                    is_mcp
                    and not decision.persistence_allowed
                    and response
                    in {
                        PermissionResponse.ALLOW_SESSION,
                        PermissionResponse.ALLOW_ALWAYS,
                    }
                ):
                    response = PermissionResponse.ALLOW

                if response == PermissionResponse.DENY:
                    yield _PreparedToolCall(
                        call=tc,
                        terminal_result=_ToolExecResult(
                            tool_id=tc.tool_id,
                            tool_name=tc.tool_name,
                            result=ToolResult(
                                output="Permission denied: 用户拒绝了此操作",
                                is_error=True,
                            ),
                            elapsed=time.monotonic() - start,
                            is_unknown=False,
                        ),
                    )
                    return

                if response in {
                    PermissionResponse.ALLOW_SESSION,
                    PermissionResponse.ALLOW_ALWAYS,
                } and getattr(tool, "authorization_kind", "generic") == "mcp":
                    identity = getattr(tool, "mcp_identity", None)
                    if identity is None:
                        yield _PreparedToolCall(
                            call=tc,
                            terminal_result=_ToolExecResult(
                                tool_id=tc.tool_id,
                                tool_name=tc.tool_name,
                                result=ToolResult(
                                    output="Permission denied: MCP 工具身份缺失",
                                    is_error=True,
                                ),
                                elapsed=time.monotonic() - start,
                                is_unknown=False,
                            ),
                        )
                        return
                    if response == PermissionResponse.ALLOW_SESSION:
                        self.permission_checker.mcp_policy.allow_for_session(identity)
                    else:
                        persisted = self.permission_checker.mcp_policy.allow_always(
                            identity
                        )
                        if not persisted:
                            log.warning(
                                "Could not persist MCP approval for %s.%s",
                                identity.server,
                                identity.tool,
                            )

                elif response == PermissionResponse.ALLOW_ALWAYS:
                    from mewcode.permissions.rules import (
                        Rule,
                        build_shell_prefix_rule,
                        extract_content,
                    )
                    content = extract_content(tc.tool_name, canonical_arguments)
                    if tc.tool_name == "Bash":
                        rule = build_shell_prefix_rule(
                            content, self.permission_checker.shell_dialect
                        )
                        if rule is not None:
                            self.permission_checker.rule_engine.append_local_prefix_rule(
                                rule
                            )
                    else:
                        rule = Rule(
                            tool_name=tc.tool_name,
                            # Persist exactly what the user approved.  A
                            # broad implicit suffix would turn one confirmed
                            # path/pattern into an unrelated write grant.
                            pattern=content,
                            effect="allow",
                        )
                        self.permission_checker.rule_engine.append_local_rule(rule)

        if self._tool_uses_file_worker(tool):
            try:
                await self.ensure_execution_scope(execution_context)
            except Exception as exc:
                yield _PreparedToolCall(
                    call=tc,
                    terminal_result=_ToolExecResult(
                        tool_id=tc.tool_id,
                        tool_name=tc.tool_name,
                        result=ToolResult(
                            output=f"Execution scope initialization failed: {exc}",
                            is_error=True,
                        ),
                        elapsed=time.monotonic() - start,
                        is_unknown=False,
                    ),
                )
                return

        yield _PreparedToolCall(
            call=authorized_call,
            tool=tool,
            params=params,
            execution_context=execution_context,
        )

    def _bind_execution_scope(
        self, context: ToolExecutionContext | None
    ) -> ToolExecutionContext | None:
        if context is None:
            return None
        return replace(context, execution_scope_id=self.execution_scope_id)

    def _file_worker(self) -> Any | None:
        """Find the shared FileWorker exposed by one of the registered file tools."""
        for tool in self.registry.list_tools():
            worker = getattr(tool, "_file_worker", None)
            if worker is None:
                continue
            if callable(getattr(worker, "create_scope", None)) and callable(
                getattr(worker, "close_scope", None)
            ):
                return worker
        return None

    @staticmethod
    def _tool_uses_file_worker(tool: Tool) -> bool:
        worker = getattr(tool, "_file_worker", None)
        return worker is not None and callable(getattr(worker, "create_scope", None))

    async def _ensure_history_scope(self) -> None:
        """Ensure a remote history scope exists before taking a snapshot."""
        if (
            self.file_history is None
            or getattr(self.file_history, "_worker", None) is None
        ):
            return
        context = self._execution_scope_context
        if context is None and self.permission_checker is not None:
            build_context = getattr(self.permission_checker, "execution_context", None)
            if callable(build_context):
                context = self._bind_execution_scope(build_context())
            else:
                context = self._bind_execution_scope(
                    self.permission_checker._execution_context()
                )
        await self.ensure_execution_scope(context)

    async def ensure_execution_scope(
        self,
        context: ToolExecutionContext | None = None,
        parent_scope_id: str | None = None,
        history_parent_scope_id: str | None = None,
        task_id: str | None = None,
    ) -> str:
        """Create this Agent's FileWorker scope exactly once."""
        worker = self._file_worker()
        if worker is None:
            return self.execution_scope_id
        async with self._execution_scope_lock:
            if self._execution_scope_closed:
                raise RuntimeError("execution scope is closed")
            if self._execution_scope_created:
                # ``None`` is also the default for omitted metadata.  Once a
                # scope exists, preserve its original lineage when callers
                # reuse the lifecycle helper (for example, final history
                # snapshotting).  The current API cannot represent an
                # explicit request to clear a non-None parent.
                if (
                    parent_scope_id is not None
                    and parent_scope_id != self._execution_scope_parent_id
                ):
                    raise RuntimeError("execution scope parent cannot change")
                if (
                    history_parent_scope_id is not None
                    and history_parent_scope_id != self._execution_scope_history_parent_id
                ):
                    raise RuntimeError("execution scope history parent cannot change")
                return self.execution_scope_id
            if context is None:
                raise RuntimeError(
                    "file worker scope requires an authorized execution context"
                )
            try:
                created_id = await worker.create_scope(
                    context,
                    scope_id=self.execution_scope_id,
                    parent_scope_id=parent_scope_id,
                    history_parent_scope_id=history_parent_scope_id,
                    task_id=task_id,
                )
            except TypeError as exc:
                # Older in-process worker doubles may not expose task labels.
                # The real protocol remains status/task aware.
                if "history_parent_scope_id" not in str(exc) and (task_id is None or "task_id" not in str(exc)):
                    raise
                created_id = await worker.create_scope(
                    context,
                    scope_id=self.execution_scope_id,
                    parent_scope_id=parent_scope_id,
                )
            if created_id != self.execution_scope_id:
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
        """Close this Agent's execution scope and its local history view."""
        if status not in {"completed", "failed", "cancelled"}:
            raise ValueError("invalid execution scope close status")
        worker = self._file_worker()
        if worker is None:
            history = self.file_history
            close_history = getattr(history, "close_scope", None)
            if callable(close_history):
                try:
                    result = close_history(status)
                    if inspect.isawaitable(result):
                        await result
                except RuntimeError:
                    # Duplicate terminal cleanup is harmless.
                    pass
            self._execution_scope_closed = True
            await self._close_owned_file_worker()
            return
        async with self._execution_scope_lock:
            if self._execution_scope_closed:
                return
            if not self._execution_scope_created:
                history = self.file_history
                close_history = getattr(history, "close_scope", None)
                if callable(close_history):
                    try:
                        result = close_history(status)
                        if inspect.isawaitable(result):
                            await result
                    except RuntimeError:
                        pass
                self._execution_scope_closed = True
                await self._close_owned_file_worker()
                return
            close_context = context or self._execution_scope_context
            if close_context is None:
                raise RuntimeError(
                    "file worker scope close requires an execution context"
                )
            try:
                try:
                    await worker.close_scope(
                        self.execution_scope_id,
                        close_context,
                        status=status,
                    )
                except TypeError as exc:
                    # Keep compatibility with older worker adapters while
                    # preferring the status-aware protocol.
                    if "status" not in str(exc):
                        raise
                    await worker.close_scope(self.execution_scope_id, close_context)
            finally:
                self._execution_scope_closed = True
                await self._close_owned_file_worker()

    async def _close_owned_file_worker(self) -> None:
        worker = self._owned_file_worker
        if worker is None:
            return
        self._owned_file_worker = None
        close = getattr(worker, "close", None)
        if not callable(close):
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    async def _execute_authorized_tool(
        self, prepared: _PreparedToolCall
    ) -> _ToolExecResult:
        tc = prepared.call
        tool = prepared.tool
        if tool is None:
            raise RuntimeError("Tool call was not authorized before execution")

        start = time.monotonic()

        try:
            if prepared.params is None:
                raise RuntimeError("Tool parameters were not frozen before authorization")
            result = await tool.execute_authorized(
                prepared.params, prepared.execution_context
            )
        except Exception as e:
            result = ToolResult(
                output=f"Tool execution error: {e}", is_error=True
            )

        self._snapshot_for_recovery(tc, result)

        return _ToolExecResult(
            tool_id=tc.tool_id,
            tool_name=tc.tool_name,
            result=result,
            elapsed=time.monotonic() - start,
            is_unknown=False,
        )

    def _snapshot_for_recovery(
        self, tc: ToolCallComplete, result: ToolResult
    ) -> None:
        """保存模型刚看到的 ReadFile 输出，不在 Agent 内再次读取文件。"""
        if result.is_error or tc.tool_name != "ReadFile":
            return
        path = tc.arguments.get("file_path") if isinstance(tc.arguments, dict) else None
        if not path:
            return
        self.recovery_state.record_file_read(path, result.output)

    async def _extract_memories(
        self, conversation: ConversationManager
    ) -> None:
        if self._extracting or not self.memory_manager:
            return
        self._extracting = True
        try:
            await self.memory_manager.extract(
                self.client, conversation, self.protocol
            )
        except Exception as e:
            log.debug("Memory extraction failed: %s", e)
            raise
        finally:
            self._extracting = False

    def schedule_memory_extraction(
        self, conversation: ConversationManager
    ) -> ManagedTask | None:
        if self.memory_manager is None:
            return None
        snapshot = copy.deepcopy(conversation)
        return self.task_supervisor.start(
            lambda: self._extract_memories(snapshot),
            kind=TaskKind.MEMORY,
            name="memory-extraction",
            owner=self.agent_id,
            key=f"memory:{self.agent_id}",
        )

    async def manual_compact(
        self, conversation: ConversationManager
    ) -> CompactNotification | ErrorEvent:
        # auto_compact 会用摘要替换 conversation.history，所有 tool-result 内容
        # （原始或已替换的）都将被丢弃。这里跳过 apply_tool_result_budget —
        # 它在主循环中的唯一目的是为 LLM 调用生成 api_conv，而本路径不需要
        # 发起看到替换结果的 LLM 调用（auto_compact 内部的摘要调用操作的是原始对话）。
        result = await auto_compact(
            conversation,
            self.client,
            self.context_window,
            self.session_dir,
            protocol=self.protocol,
            manual=True,
            breaker=self.compact_breaker,
            recovery=self.recovery_state,
            tool_schemas=self.registry.get_all_schemas(self.protocol),
            transcript_path=self._transcript_path,
        )
        if isinstance(result, CompactEvent):
            env_context = build_environment_context(
            self.work_dir, self.active_skills, self._skill_catalog, self._agent_catalog
        )
            conversation.inject_environment(env_context)
            memory_content = self.memory_manager.load() if self.memory_manager else ""
            conversation.inject_long_term_memory(
                self.instructions_content, memory_content
            )
            return CompactNotification(
                before_tokens=result.before_tokens,
                message=f"上下文已压缩（压缩前 {result.before_tokens:,} tokens）",
                boundary=result.boundary,
            )
        return ErrorEvent(message=result or "压缩失败：对话历史为空或未达到压缩条件")

    async def run_to_completion(
        self, task: str, conversation: ConversationManager | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        # Build the conversation in the existing implementation before beginning history.
        try:
            return await self._run_to_completion_request(task, conversation, event_callback)
        finally:
            active_conversation = getattr(self, "_history_conversation", None)
            if active_conversation is not None:
                await self._finish_history_request(active_conversation)
                self._history_conversation = None

    async def _run_to_completion_request(
        self, task: str, conversation: ConversationManager | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        if conversation is None:
            conversation = ConversationManager()

            env_context = build_environment_context(
                self.work_dir, self.active_skills, self._skill_catalog, self._agent_catalog
            )
            conversation.inject_environment(env_context)

            if self.instructions_content:
                memory_content = self.memory_manager.load() if self.memory_manager else ""
                conversation.inject_long_term_memory(
                    self.instructions_content, memory_content
                )

        if task:
            conversation.add_user_message(task)

        await self._begin_history_request(conversation)
        self._history_conversation = conversation

        # Non-interactive callers cannot consume PermissionRequest events.  The
        # same fail-closed decision as a denied prompt is applied without ever
        # awaiting user input.
        async for _request in self._prepare_hooks(interactive=False):
            pass
        if self.hook_engine and not self._startup_hook_ran:
            await self.hook_engine.run_hooks(
                "startup", self._build_hook_context("startup")
            )
            self._startup_hook_ran = True

        hook_prompts = (
            self.hook_engine.get_prompt_messages() if self.hook_engine else None
        )
        system = build_system_prompt(
            hook_prompts=hook_prompts,
            coordinator_mode=self.coordinator_mode,
        )

        tools = self.registry.get_all_schemas(self.protocol)

        log.info(
            "[run_to_completion] agent=%s tools=%d names=%s coordinator=%s",
            self.agent_id,
            len(tools),
            [t["name"] for t in tools][:10],
            self.coordinator_mode,
        )

        last_text = ""

        for iteration in range(1, self.max_iterations + 1):
            if self.hook_engine:
                ctx = self._build_hook_context("turn_start")
                await self.hook_engine.run_hooks("turn_start", ctx)

            self._consume_mailbox(conversation)
            if self.notification_fn:
                for note in self.notification_fn():
                    conversation.add_system_reminder(note)

            compact_result = await auto_compact(
                conversation,
                self.client,
                self.context_window,
                self.session_dir,
                protocol=self.protocol,
                breaker=self.compact_breaker,
                recovery=self.recovery_state,
                tool_schemas=self.registry.get_all_schemas(self.protocol),
                transcript_path=self._transcript_path,
            )
            if isinstance(compact_result, CompactEvent):
                conversation.inject_environment(env_context)

            deferred_names = self.registry.get_deferred_tool_names()
            if deferred_names:
                conversation.add_system_reminder(
                    "The following deferred tools are available via ToolSearch. "
                    "Their schemas are NOT loaded - use ToolSearch with "
                    'query "select:<name>[,<name>...]" to load tool schemas before calling them:\n'
                    + "\n".join(deferred_names)
                )

            api_conv, _new_records = apply_tool_result_budget(
                conversation, self.session_dir, self.replacement_state
            )
            if _new_records:
                append_replacement_records(self.session_dir, _new_records)

            collector = StreamCollector()
            llm_stream = self.client.stream(api_conv, system=system, tools=tools)
            async for _event in collector.consume(llm_stream):
                pass

            response = collector.response
            self.total_input_tokens += response.input_tokens
            self.total_output_tokens += response.output_tokens

            if event_callback:
                event_callback({
                    "type": "usage",
                    "usage": {
                        "inputTokens": self.total_input_tokens,
                        "outputTokens": self.total_output_tokens,
                    },
                })

            if response.text:
                last_text = response.text
                if event_callback:
                    event_callback({
                        "type": "stream_text",
                        "text": response.text,
                    })

            log.info(
                "[run_to_completion] agent=%s iter=%d tool_calls=%d text_len=%d stop=%s",
                self.agent_id, iteration, len(response.tool_calls),
                len(response.text), response.stop_reason,
            )

            if not response.tool_calls:
                conversation.add_assistant_message(response.text)
                break

            tool_uses = [
                ToolUseBlock(
                    tool_use_id=tc.tool_id,
                    tool_name=tc.tool_name,
                    arguments=tc.arguments,
                )
                for tc in response.tool_calls
            ]
            conversation.add_assistant_message(response.text, tool_uses)
            # assistant 回复已在历史中，锚定实际用量；下一轮迭代只需对
            # 下方追加的 tool results 做字符估算。
            conversation.record_usage_anchor(
                response.input_tokens,
                response.output_tokens,
                response.cache_read,
                response.cache_creation,
            )

            tool_results: list[ToolResultBlock] = []
            for tc in response.tool_calls:
                if event_callback:
                    event_callback({
                        "type": "tool_use",
                        "toolName": tc.tool_name,
                        "args": tc.arguments,
                    })
                result = await self._execute_tool_noninteractive(tc)
                content = self._maybe_persist_or_truncate(tc.tool_id, result.output)
                tool_results.append(
                    ToolResultBlock(
                        tool_use_id=tc.tool_id,
                        content=content,
                        is_error=result.is_error,
                    )
                )

            conversation.add_tool_results_message(tool_results)

            if self.hook_engine:
                ctx = self._build_hook_context("turn_end")
                await self.hook_engine.run_hooks("turn_end", ctx)

        return last_text

    async def _execute_tool_noninteractive(
        self, tc: ToolCallComplete
    ) -> ToolResult:
        tool = self.registry.get(tc.tool_name)

        if tool is None:
            return ToolResult(
                output=f"Error: unknown tool '{tc.tool_name}'", is_error=True
            )

        if not self.registry.is_enabled(tc.tool_name):
            return ToolResult(
                output=f"Error: tool '{tc.tool_name}' is disabled",
                is_error=True,
            )

        try:
            params = tool.params_model.model_validate(tc.arguments)
        except ValidationError as e:
            return ToolResult(
                output=f"Parameter validation error: {e}", is_error=True
            )
        canonical_arguments = params.model_dump(mode="python")

        if self.hook_engine:
            file_path = self._infer_file_path(canonical_arguments)
            hook_ctx = self._build_hook_context(
                "pre_tool_use",
                tool_name=tc.tool_name,
                tool_args=canonical_arguments,
                file_path=file_path,
            )
            rejection = await self.hook_engine.run_pre_tool_hooks(hook_ctx)
            if rejection is not None:
                return ToolResult(
                    output=f"Hook rejected: {rejection.reason}",
                    is_error=True,
                )

        execution_context = None
        if self.permission_checker:
            decision = self.permission_checker.check(tool, canonical_arguments)
            execution_context = self._bind_execution_scope(decision.execution_context)
            if decision.effect == "deny":
                return ToolResult(
                    output=f"Permission denied: {decision.reason}",
                    is_error=True,
                )
            if decision.effect == "ask":
                if self.permission_mode == PermissionMode.DONT_ASK:
                    pass  # 自动批准
                else:
                    return ToolResult(
                        output="Permission denied: non-interactive agent cannot prompt user",
                        is_error=True,
                    )

        if self._tool_uses_file_worker(tool):
            try:
                await self.ensure_execution_scope(execution_context)
            except Exception as exc:
                return ToolResult(
                    output=f"Execution scope initialization failed: {exc}",
                    is_error=True,
                )

        try:
            result = await tool.execute_authorized(params, execution_context)
        except Exception as e:
            result = ToolResult(
                output=f"Tool execution error: {e}", is_error=True
            )

        if self.hook_engine:
            file_path = self._infer_file_path(canonical_arguments)
            hook_ctx = self._build_hook_context(
                "post_tool_use",
                tool_name=tc.tool_name,
                tool_args=canonical_arguments,
                file_path=file_path,
            )
            await self.hook_engine.run_hooks("post_tool_use", hook_ctx)

        return result

    def _maybe_persist_or_truncate(self, tool_use_id: str, text: str) -> str:
        from mewcode.context.manager import (
            SINGLE_RESULT_CHAR_LIMIT,
            make_persisted_preview,
            persist_tool_result,
        )

        if len(text) > SINGLE_RESULT_CHAR_LIMIT:
            fp = persist_tool_result(tool_use_id, text, self.session_dir)
            return make_persisted_preview(text, fp)
        if len(text) > MAX_OUTPUT_CHARS:
            return text[:MAX_OUTPUT_CHARS] + "\n… (output truncated)"
        return text
