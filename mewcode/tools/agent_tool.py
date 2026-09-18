# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult

if TYPE_CHECKING:
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.parser import AgentDef
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.client import LLMClient
    from mewcode.runtime.agent_protocol import RuntimeAgent

log = logging.getLogger(__name__)


class AgentToolParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(
        description=(
            "Concrete task instructions for the child agent. In fresh mode this is "
            "the first user task; in fork mode it is appended to the inherited "
            "conversation."
        ),
    )
    description: str = Field(
        description=(
            "Short human-readable summary of the delegated task. Keep it concise "
            "and distinct from the detailed prompt."
        ),
    )
    subagent_type: str = Field(
        default="general-purpose",
        min_length=1,
        description=(
            "Selects the child agent role only. Defaults to 'general-purpose'. "
            "Use context_mode to control whether the child starts fresh or forks "
            "the current conversation."
        ),
    )
    context_mode: Literal["fresh", "fork"] = Field(
        default="fresh",
        description=(
            "Child context mode: 'fresh' starts a new conversation with no parent "
            "history; 'fork' copies the current conversation and appends the task. "
            "Fork requires enable_fork and is unavailable for worktree isolation "
            "and pane-based teammates."
        ),
    )
    model: str | None = Field(
        default=None,
        description=(
            "Optional model override for the child agent. When omitted, use the "
            "selected role's configured model, or inherit the parent model."
        ),
    )
    run_in_background: bool | None = Field(
        default=None,
        description=(
            "Request asynchronous execution and return a task ID immediately. "
            "When None (omitted), use the selected role's background setting; an "
            "explicit true or false overrides that role default."
        ),
    )
    name: str | None = Field(
        default=None,
        description=(
            "Optional human-readable child name. It labels background tasks and "
            "is used as the base teammate name; otherwise subagent_type is used."
        ),
    )
    isolation: Literal["worktree"] | None = Field(
        default=None,
        description=(
            "Optional filesystem isolation. Set to 'worktree' to run in a separate "
            "Git worktree. Worktree isolation requires context_mode='fresh'; a role "
            "that requires worktree isolation cannot be downgraded here."
        ),
    )
    team_name: str | None = Field(
        default=None,
        description=(
            "Existing team name when creating a persistent teammate (create the team "
            "with TeamCreate first). Teammates can communicate through SendMessage; "
            "their process or pane placement depends on the configured team backend. "
            "When omitted, create a regular one-shot sub-agent."
        ),
    )


PERMISSION_MODE_MAP = {
    "default": "DEFAULT",
    "acceptEdits": "ACCEPT_EDITS",
    "dontAsk": "DONT_ASK",
}


TEAMMATE_ADDENDUM = (
    "\n\nIMPORTANT: You are running as an agent in a team.\n"
    "Just writing a response in text is not visible to others\n"
    "on your team - you MUST use the SendMessage tool.\n"
    "The user interacts primarily with the team lead.\n"
    "Your work is coordinated through the task system\n"
    "and teammate messaging.\n\n"
    "You are working in an isolated Git worktree. "
    "All file paths you use MUST be relative to your current working directory. "
    "Do NOT use absolute paths from the original project — they are outside your sandbox and will be rejected."
)


def teammate_requested_permission_mode(parent_mode):
    """Preserve an explicitly bypassed parent; otherwise request non-interactive approval."""
    from mewcode.permissions import PermissionMode

    mode = PermissionMode(parent_mode)
    return (
        PermissionMode.BYPASS
        if mode is PermissionMode.BYPASS
        else PermissionMode.DONT_ASK
    )


class AgentTool(Tool[AgentToolParams]):
    name = "Agent"
    description = (
        "Launch a sub-agent to handle a task in an isolated context. "
        "Use subagent_type to select a predefined agent role (defaults to "
        "general-purpose). Use context_mode='fresh' for an independent child "
        "conversation or context_mode='fork' to inherit the current conversation. "
        "Fork requires enable_fork and cannot be combined with worktree isolation "
        "or pane-based teammates. "
        "Use team_name to spawn a teammate in an existing team."
    )
    params_model = AgentToolParams
    category = "command"
    is_concurrency_safe = False

    def __init__(
        self,
        agent_loader: AgentLoader,
        task_manager: TaskManager,
        trace_manager: TraceManager,
        parent_agent: RuntimeAgent,
        enable_fork: bool = False,
        provider_config: Any = None,
        worktree_manager: Any = None,
        team_manager: Any = None,
    ) -> None:
        self._agent_loader = agent_loader
        self._task_manager = task_manager
        self._trace_manager = trace_manager
        self._parent_agent = parent_agent
        self._enable_fork = enable_fork
        self._provider_config = provider_config
        self._worktree_manager = worktree_manager
        self._team_manager = team_manager

    async def execute(self, params: BaseModel) -> ToolResult:
        return await self._execute(params, None)

    async def execute_authorized(
        self,
        params: BaseModel,
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        """Keep the parent's authorized context for child scope creation."""
        return await self._execute(params, context)

    async def _execute(
        self,
        params: BaseModel,
        authorized_context: ToolExecutionContext | None,
    ) -> ToolResult:
        p: AgentToolParams = params  # type: ignore[assignment]

        if p.team_name:
            return await self._execute_as_teammate(p, authorized_context)

        definition = self._agent_loader.get(p.subagent_type)
        if definition is None:
            return ToolResult(
                output=f"Unknown agent type: '{p.subagent_type}'. "
                f"Available types: {', '.join(t for t, _ in self._agent_loader.list_agents())}",
                is_error=True,
            )

        isolation = (
            "worktree"
            if p.isolation == "worktree" or definition.isolation == "worktree"
            else definition.isolation
        )
        is_fork = p.context_mode == "fork"
        if is_fork and not self._enable_fork:
            return ToolResult(
                output=(
                    "Fork mode is not enabled. Set 'enable_fork: true' in "
                    "config.yaml to use context_mode='fork'."
                ),
                is_error=True,
            )
        if is_fork and isolation == "worktree":
            return ToolResult(
                output=(
                    "Fork context is not supported with worktree isolation. "
                    "Use context_mode='fresh' for a worktree agent."
                ),
                is_error=True,
            )

        if isolation == "worktree":
            return await self._execute_with_worktree(p, authorized_context)

        from mewcode.agents.fork import ForkError, build_forked_messages
        from mewcode.agents.tool_filter import (
            get_file_state_cache,
            rebind_file_tools,
            resolve_agent_tools,
        )
        from mewcode.conversation import ConversationManager
        from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            PermissionMode,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings
        from mewcode.tools.file_state_cache import FileStateCache

        conversation: ConversationManager
        if is_fork:
            try:
                parent_conv = getattr(self._parent_agent, "_current_conversation", None)
                if parent_conv is None:
                    return ToolResult(
                        output="Cannot fork: no active conversation in parent agent.",
                        is_error=True,
                    )
                conversation = build_forked_messages(
                    parent_conv,
                    p.prompt,
                    child_instructions=definition.system_prompt,
                )
            except ForkError as e:
                return ToolResult(output=str(e), is_error=True)
        else:
            conversation = ConversationManager()

        # 选择 LLM 客户端
        client = self._select_llm(p, definition)

        # 判断是否后台运行：调用参数显式指定时覆盖角色默认值。
        is_background = (
            definition.background
            if p.run_in_background is None
            else p.run_in_background
        )

        # 过滤工具（coordinator 模式可能缩减了注册表，这里用完整注册表）
        _base_registry = (
            getattr(self._parent_agent, "_full_registry", None)
            or self._parent_agent.registry
        )
        filtered_registry = resolve_agent_tools(
            _base_registry, definition, is_background
        )
        parent_file_state_cache = get_file_state_cache(_base_registry)
        child_file_state_cache = (
            parent_file_state_cache.clone()
            if is_fork and parent_file_state_cache is not None
            else FileStateCache()
        )
        filtered_registry = rebind_file_tools(filtered_registry, child_file_state_cache)

        # 为子 agent 创建权限检查器
        pm_str = definition.permission_mode
        pm_enum = getattr(
            PermissionMode,
            PERMISSION_MODE_MAP.get(pm_str, "DEFAULT"),
            PermissionMode.DEFAULT,
        )
        child_permissions = derive_child_permission_settings(
            self._parent_agent.permission_mode,
            self._parent_agent.permission_checker,
            pm_enum,
        )
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(self._parent_agent.work_dir),
            rule_engine=RuleEngine(),
            mode=child_permissions.mode,
            shell_dialect=child_permissions.shell_dialect,
            mcp_policy=(
                self._parent_agent.permission_checker.mcp_policy
                if self._parent_agent.permission_checker is not None
                else None
            ),
            sandbox_manager=(
                self._parent_agent.permission_checker.sandbox_manager
                if self._parent_agent.permission_checker is not None
                else None
            ),
        )

        child_hook_engine = None
        if self._parent_agent.hook_engine is not None:
            child_hook_engine = self._parent_agent.hook_engine.derive_for_agent(
                working_directory=self._parent_agent.work_dir,
            )

        # 创建子 agent
        sub_agent = LangChainRuntimeAgent(
            model=self._select_langchain_model(p, definition),
            client=client,
            registry=filtered_registry,
            protocol=self._parent_agent.protocol,
            work_dir=self._parent_agent.work_dir,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=definition.system_prompt,
            hook_engine=child_hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id

        # 注册追踪节点
        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=sub_agent.trace_id,
        )
        sub_agent.agent_id = trace_node.agent_id

        agent_name = p.name or p.subagent_type or f"agent-{trace_node.agent_id}"
        child_history = self._derive_child_file_history(
            sub_agent,
            task_id=agent_name,
        )
        if child_history is not None:
            sub_agent.registry = rebind_file_tools(
                sub_agent.registry,
                child_file_state_cache,
                file_history=child_history,
            )

        child_scope_context = self._context_for_agent(sub_agent, authorized_context)
        try:
            if is_fork or isinstance(self._parent_agent, LangChainRuntimeAgent):
                parent_scope_context = self._context_for_agent(
                    self._parent_agent, authorized_context
                )
                await self._ensure_agent_scope(
                    self._parent_agent,
                    parent_scope_context,
                    task_id="parent",
                )
            await self._ensure_agent_scope(
                sub_agent,
                child_scope_context,
                parent_scope_id=(
                    self._agent_scope_id(self._parent_agent) if is_fork else None
                ),
                task_id=agent_name,
                history_parent_scope_id=self._agent_scope_id(self._parent_agent),
            )
        except Exception as e:
            self._trace_manager.complete(trace_node.agent_id, "failed")
            await self._close_agent_scope_safely(
                sub_agent, "failed", child_scope_context
            )
            return ToolResult(
                output=f"Sub-agent execution scope initialization failed: {e}",
                is_error=True,
            )

        if is_background:
            if is_fork:
                sub_agent._fork_conversation = conversation
            task_id = self._task_manager.launch(
                agent=sub_agent,
                task="" if is_fork else p.prompt,
                name=agent_name,
                fork_conversation=conversation if is_fork else None,
            )
            return ToolResult(
                output=f"Sub-agent launched in background.\n"
                f"Task ID: {task_id}\n"
                f"Agent: {agent_name}\n"
                f"Type: {definition.agent_type}\n"
                f"Context: {p.context_mode}\n"
                f"The system will notify automatically when it completes.\n"
                f"Do NOT wait, sleep, or poll. Report the task ID to the user and move on.",
            )

        # 前台同步执行
        terminal_status = "completed"
        try:
            try:
                if is_fork:
                    result_text = await sub_agent.run_to_completion("", conversation)
                else:
                    result_text = await sub_agent.run_to_completion(p.prompt)
            except asyncio.CancelledError:
                terminal_status = "cancelled"
                raise
            except Exception as e:
                terminal_status = "failed"
                self._trace_manager.complete(trace_node.agent_id, "failed")
                return ToolResult(output=f"Sub-agent failed: {e}", is_error=True)

            self._trace_manager.update(
                trace_node.agent_id,
                input_tokens=sub_agent.total_input_tokens,
                output_tokens=sub_agent.total_output_tokens,
            )
            self._trace_manager.complete(trace_node.agent_id, "completed")

            return ToolResult(
                output=(
                    f"Context: {p.context_mode}\n"
                    f"{result_text or '(sub-agent returned no output)'}"
                )
            )
        finally:
            await self._close_agent_scope_safely(
                sub_agent, terminal_status, child_scope_context
            )

    async def _execute_as_teammate(
        self,
        p: AgentToolParams,
        authorized_context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        del authorized_context
        if self._team_manager is None:
            return ToolResult(output="TeamManager not configured.", is_error=True)
        if self._worktree_manager is None:
            return ToolResult(
                output="WorktreeManager not configured for team spawn.", is_error=True
            )

        from mewcode.agents.fork import ForkError, build_forked_messages
        from mewcode.agents.tool_filter import (
            build_teammate_tools,
            rebind_file_tools,
        )
        from mewcode.conversation import ConversationManager
        from mewcode.hooks.loader import load_project_hooks
        from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings
        from mewcode.teams.models import BackendType, TeammateInfo
        from mewcode.teams.registry import AgentNameRegistry

        team_name = p.team_name
        if team_name is None:
            return ToolResult(output="team_name is required for teammate mode", is_error=True)

        team = self._team_manager.get_team(team_name)
        if team is None:
            return ToolResult(
                output=f"Team '{p.team_name}' not found. Create it first with TeamCreate.",
                is_error=True,
            )

        base_name = p.name or p.subagent_type or "worker"
        existing_names = {m.name for m in team.members}
        teammate_name = base_name
        if teammate_name in existing_names:
            counter = 2
            while f"{base_name}-{counter}" in existing_names:
                counter += 1
            teammate_name = f"{base_name}-{counter}"

        # 1. 加载 agent 定义
        conversation: ConversationManager | None = None
        definition = self._agent_loader.get(p.subagent_type)
        if definition is None:
            return ToolResult(
                output=f"Unknown agent type: '{p.subagent_type}'. "
                f"Available: {', '.join(t for t, _ in self._agent_loader.list_agents())}",
                is_error=True,
            )

        is_fork = p.context_mode == "fork"
        if is_fork and not self._enable_fork:
            return ToolResult(
                output=(
                    "Fork mode is not enabled. Set 'enable_fork: true' in "
                    "config.yaml to use context_mode='fork'."
                ),
                is_error=True,
            )

        if is_fork:
            try:
                parent_conv = getattr(self._parent_agent, "_current_conversation", None)
                if parent_conv is None:
                    return ToolResult(
                        output="Cannot fork: no active conversation.", is_error=True
                    )
                conversation = build_forked_messages(
                    parent_conv,
                    p.prompt,
                    child_instructions=(definition.system_prompt or "")
                    + TEAMMATE_ADDENDUM,
                )
            except ForkError as e:
                return ToolResult(output=str(e), is_error=True)

        # Detect the backend before creating the worktree. Pane teammates cannot
        # carry an in-process fork conversation into a separate terminal.
        backend = self._team_manager.detect_backend()
        if is_fork and backend in (BackendType.TMUX, BackendType.ITERM2):
            return ToolResult(
                output=(
                    f"Fork context is not supported for {backend.value} teammates. "
                    "Use context_mode='fresh' or teammate_mode='in-process'."
                ),
                is_error=True,
            )

        # 2. 创建 worktree
        wt_name = f"team-{team_name}/{teammate_name}"
        try:
            wt = await self._worktree_manager.create(wt_name, "HEAD")
        except Exception as e:
            return ToolResult(
                output=f"Failed to create worktree for teammate: {e}", is_error=True
            )

        child_hook_engine = None
        if self._parent_agent.hook_engine is not None:
            try:
                child_hooks = load_project_hooks(wt.path)
            except Exception as e:
                try:
                    await self._worktree_manager.auto_cleanup(wt_name, wt.head_commit)
                except Exception as cleanup_error:
                    log.warning(
                        "Failed to clean up teammate worktree after Hook error: %s",
                        cleanup_error,
                    )
                return ToolResult(
                    output=f"Failed to load teammate project hooks: {e}",
                    is_error=True,
                )
            child_hook_engine = self._parent_agent.hook_engine.derive_for_agent(
                working_directory=wt.path,
                project_root=wt.path,
                hooks=child_hooks,
            )

        # 3. 选择 LLM
        client = self._select_llm(p, definition)

        # 5. 构建队友的工具集
        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=self._parent_agent.trace_id or self._parent_agent.agent_id,
        )
        agent_id = trace_node.agent_id

        _has_full = getattr(self._parent_agent, "_full_registry", None) is not None
        full_registry = (
            getattr(self._parent_agent, "_full_registry", None)
            or self._parent_agent.registry
        )
        _full_tools = [t.name for t in full_registry.list_tools()]
        log.info(
            "[teammate] has_full_registry=%s full_tools=%d names=%s backend=%s def_tools=%s def_disallowed=%s",
            _has_full,
            len(_full_tools),
            _full_tools,
            backend.value,
            getattr(definition, "tools", []),
            getattr(definition, "disallowed_tools", []),
        )
        teammate_registry = build_teammate_tools(
            parent_registry=full_registry,
            team_manager=self._team_manager,
            team_name=team_name,
            agent_id=agent_id,
            agent_name=teammate_name,
            backend_type=backend.value,
            definition=definition,
        )
        _tm_tools = [t.name for t in teammate_registry.list_tools()]
        log.info("[teammate] result_tools=%d names=%s", len(_tm_tools), _tm_tools)

        child_file_state_cache = None
        child_file_worker = None
        if backend == BackendType.IN_PROCESS:
            from mewcode.tools.file_state_cache import FileStateCache

            # The teammate has its own physical worktree even though its
            # execution task remains in this process.
            child_file_state_cache = FileStateCache()
            child_file_worker = self._derive_worktree_file_worker(wt.path)
            teammate_registry = rebind_file_tools(
                teammate_registry,
                child_file_state_cache,
                file_history=None,
                file_worker=child_file_worker,
            )

        # 6. 创建子 agent 并附加队友专属指令
        instructions = (definition.system_prompt or "") + TEAMMATE_ADDENDUM

        child_permissions = derive_child_permission_settings(
            self._parent_agent.permission_mode,
            self._parent_agent.permission_checker,
            teammate_requested_permission_mode(self._parent_agent.permission_mode),
        )
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(wt.path),
            rule_engine=RuleEngine(),
            mode=child_permissions.mode,
            shell_dialect=child_permissions.shell_dialect,
            mcp_policy=(
                self._parent_agent.permission_checker.mcp_policy
                if self._parent_agent.permission_checker is not None
                else None
            ),
            sandbox_manager=(
                self._parent_agent.permission_checker.sandbox_manager
                if self._parent_agent.permission_checker is not None
                else None
            ),
        )
        child_history_root = None
        if backend == BackendType.IN_PROCESS:
            child_history_root = self._create_worktree_history_root(
                wt.path, child_file_worker, checker
            )

        sub_agent = LangChainRuntimeAgent(
            model=self._select_langchain_model(p, definition),
            client=client,
            registry=teammate_registry,
            protocol=self._parent_agent.protocol,
            work_dir=wt.path,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=instructions,
            hook_engine=child_hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id
        sub_agent.agent_id = agent_id
        sub_agent.team_name = team_name
        sub_agent._team_manager = self._team_manager
        if backend == BackendType.IN_PROCESS:
            assert child_file_state_cache is not None
            sub_agent._owned_file_worker = child_file_worker
            child_history = self._worktree_history_view(
                child_history_root, sub_agent, task_id=teammate_name
            )
            if child_history is not None:
                sub_agent.file_history = child_history
                sub_agent.registry = rebind_file_tools(
                    sub_agent.registry,
                    child_file_state_cache,
                    file_history=child_history,
                    file_worker=child_file_worker,
                )
        # 7. 注册名称和成员信息
        AgentNameRegistry.instance().register(teammate_name, agent_id)

        member = TeammateInfo(
            name=teammate_name,
            agent_id=agent_id,
            agent_type=definition.agent_type,
            model=getattr(
                client,
                "model",
                p.model
                or (
                    definition.model
                    if definition.model != "inherit"
                    else getattr(self._provider_config, "model", "")
                ),
            ),
            worktree_path=wt.path,
            backend_type=backend.value,
            is_active=True,
        )
        self._team_manager.register_member(team_name, member)

        # 8. 按后端类型启动队友
        if backend in (BackendType.TMUX, BackendType.ITERM2):
            return await self._spawn_pane_teammate(
                p,
                team,
                member,
                backend,
                wt,
                agent_id,
                teammate_name,
                definition,
                child_permissions.mode,
            )

        # 进程内模式：直接用 task_manager 执行并通知结果
        task_id = self._task_manager.launch(
            agent=sub_agent,
            task="" if is_fork else p.prompt,
            name=teammate_name,
            fork_conversation=conversation if is_fork else None,
        )

        return ToolResult(
            output=(
                f"Teammate '{teammate_name}' spawned in team '{p.team_name}'.\n"
                f"Agent ID: {agent_id}\n"
                f"Backend: {backend.value}\n"
                f"Worktree: {wt.path}\n"
                f"Task ID: {task_id}\n"
                f"Context: {p.context_mode}\n"
                f"The system will notify when it completes."
            )
        )

    async def _spawn_pane_teammate(
        self,
        p: Any,
        team: Any,
        member: Any,
        backend: Any,
        wt: Any,
        agent_id: str,
        teammate_name: str,
        definition: Any,
        child_permission_mode: Any,
    ) -> ToolResult:
        from mewcode.teams.child_launch import prepare_team_child_launch
        from mewcode.teams.models import BackendType

        mailbox = self._team_manager.get_mailbox(p.team_name)
        if mailbox is None:
            return ToolResult(output="Team mailbox is unavailable.", is_error=True)
        sandbox_manager = getattr(
            self._parent_agent.permission_checker, "sandbox_manager", None
        )
        if sandbox_manager is None:
            return ToolResult(
                output="OS sandbox manager is unavailable.", is_error=True
            )

        provider = self._provider_config
        model = member.model or getattr(provider, "model", "")

        launch = None
        try:
            launch = prepare_team_child_launch(
                sandbox_manager=sandbox_manager,
                parent_mode=self._parent_agent.permission_mode,
                requested_mode=child_permission_mode,
                worktree_path=wt.path,
                team_dir=mailbox._base_dir.parent,
                parent_project_root=self._worktree_manager.repo_root,
                team_name=p.team_name,
                teammate_name=teammate_name,
                agent_id=agent_id,
                agent_type=definition.agent_type,
                provider_name=getattr(provider, "name", ""),
                provider_protocol=getattr(provider, "protocol", ""),
                model=model,
                prompt=p.prompt,
                api_key=provider.resolve_api_key() if provider is not None else "",
            )
            if backend == BackendType.TMUX:
                from mewcode.teams.spawn_tmux import spawn_tmux_teammate

                pane_info = spawn_tmux_teammate(
                    team_name=p.team_name,
                    teammate_name=teammate_name,
                    launch_command=launch.command,
                )
                self._team_manager.register_pane_id(agent_id, pane_info.pane_id)
            elif backend == BackendType.ITERM2:
                from mewcode.teams.spawn_iterm2 import spawn_iterm2_teammate

                pane_info = spawn_iterm2_teammate(
                    team_name=p.team_name,
                    teammate_name=teammate_name,
                    launch_command=launch.command,
                )

            for _ in range(100):
                if launch.ready_path.exists():
                    launch.ready_path.unlink(missing_ok=True)
                    break
                await __import__("asyncio").sleep(0.1)
            else:
                raise RuntimeError(
                    "independent teammate did not report ready within 10 seconds"
                )
        except Exception as e:
            if launch is not None:
                launch.spec_path.unlink(missing_ok=True)
                launch.ready_path.unlink(missing_ok=True)
            team.set_member_active(teammate_name, False)
            team.save()
            log.warning("Pane spawn failed closed: %s", e)
            return ToolResult(
                output=f"Pane spawn failed ({e}), teammate not started. Retry or set teammate_mode to in-process.",
                is_error=True,
            )

        return ToolResult(
            output=(
                f"Teammate '{teammate_name}' spawned in team '{p.team_name}'.\n"
                f"Agent ID: {agent_id}\n"
                f"Backend: {backend.value} (pane)\n"
                f"Worktree: {wt.path}\n"
                f"The teammate is running in an independent process."
            )
        )

    @staticmethod
    def _file_worker_for_agent(agent: Any) -> Any | None:
        values = vars(agent)
        for key in ("file_worker", "_file_worker"):
            worker = values.get(key)
            if worker is not None and callable(getattr(worker, "create_scope", None)):
                return worker

        registry = values.get("registry")
        list_tools = getattr(registry, "list_tools", None)
        if not callable(list_tools):
            return None
        for tool in cast(Any, list_tools)():
            worker = getattr(tool, "_file_worker", None)
            if worker is not None and callable(getattr(worker, "create_scope", None)):
                return worker
        return None

    def _derive_child_file_history(
        self,
        child_agent: Any,
        *,
        task_id: str | None = None,
    ) -> Any | None:
        """Bind a child to a new history view without copying parent state."""
        parent_history = getattr(self._parent_agent, "file_history", None)
        for_scope = getattr(parent_history, "for_scope", None)
        child_scope_id = self._agent_scope_id(child_agent)
        if not callable(for_scope) or child_scope_id is None:
            return None

        parent_scope_id = getattr(parent_history, "scope_id", None)
        kwargs: dict[str, Any] = {}
        if parent_scope_id is not None:
            kwargs["parent_scope_id"] = parent_scope_id
        if task_id:
            kwargs["task_id"] = task_id
        child_history = for_scope(child_scope_id, **kwargs)
        child_agent.file_history = child_history
        return child_history

    def _derive_worktree_file_worker(self, worktree_root: str | Path) -> Any | None:
        """Create a file worker whose process boundary is the child worktree."""
        parent_worker = self._file_worker_for_agent(self._parent_agent)
        derive = getattr(parent_worker, "derive_for_worktree", None)
        if not callable(derive):
            return None
        return derive(worktree_root)

    def _create_worktree_history_root(
        self,
        worktree_root: str | Path,
        file_worker: Any | None,
        checker: Any,
    ) -> Any | None:
        """Create the child history root without sharing the parent's scope."""
        if file_worker is not None:
            from mewcode.file_worker.history import RemoteFileHistory

            context_provider = getattr(checker, "execution_context", None)
            if not callable(context_provider):
                context_provider = getattr(checker, "_execution_context", None)
            return RemoteFileHistory(
                file_worker,
                cast(Callable[[], ToolExecutionContext] | None, context_provider),
            )

        parent_history = getattr(self._parent_agent, "file_history", None)
        from mewcode.filehistory.history import ScopedFileHistory

        if not isinstance(parent_history, ScopedFileHistory):
            return None
        from mewcode.filehistory import derive_worktree_history

        return derive_worktree_history(parent_history, worktree_root)

    @classmethod
    def _worktree_history_view(
        cls,
        history_root: Any | None,
        child_agent: Any,
        *,
        task_id: str,
    ) -> Any | None:
        if history_root is None:
            return None
        scope_id = cls._agent_scope_id(child_agent)
        for_scope = getattr(history_root, "for_scope", None)
        if scope_id is None or not callable(for_scope):
            return None
        return for_scope(scope_id, task_id=task_id)

    @staticmethod
    def _agent_scope_id(agent: Any) -> str | None:
        scope_id = vars(agent).get("execution_scope_id")
        return scope_id if isinstance(scope_id, str) and scope_id else None

    async def _ensure_agent_scope(
        self,
        agent: Any,
        context: ToolExecutionContext | None,
        *,
        history_parent_scope_id: str | None = None,
        parent_scope_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        if context is None:
            return

        method = getattr(agent, "ensure_execution_scope", None)
        if callable(method):
            result = method(
                context,
                parent_scope_id=parent_scope_id,
                history_parent_scope_id=history_parent_scope_id,
                task_id=task_id,
            )
            if inspect.isawaitable(result):
                await result
                return

        worker = self._file_worker_for_agent(agent)
        if worker is None:
            return
        scope_id = self._agent_scope_id(agent)
        if scope_id is None:
            raise RuntimeError("child Agent has no execution scope id")
        try:
            created_id = await worker.create_scope(
                context,
                scope_id=scope_id,
                parent_scope_id=parent_scope_id,
                **(
                    {"history_parent_scope_id": history_parent_scope_id}
                    if history_parent_scope_id is not None
                    else {}
                ),
                task_id=task_id,
            )
        except TypeError as exc:
            if task_id is None or "task_id" not in str(exc):
                raise
            created_id = await worker.create_scope(
                context,
                scope_id=scope_id,
                parent_scope_id=parent_scope_id,
            )
        if created_id != scope_id:
            raise RuntimeError("file worker returned an invalid execution scope")

    async def _close_agent_scope(
        self,
        agent: Any,
        status: str = "completed",
        context: ToolExecutionContext | None = None,
    ) -> None:
        close_agent = getattr(agent, "close", None)
        if callable(close_agent):
            try:
                close_signature = inspect.signature(close_agent)
            except (TypeError, ValueError):
                close_signature = None
            if close_signature is None or "status" in close_signature.parameters:
                result = close_agent(status=status)
                if inspect.isawaitable(result):
                    await result
                return

        method = getattr(agent, "close_execution_scope", None)
        if callable(method):
            try:
                signature = inspect.signature(method)
            except (TypeError, ValueError):
                signature = None
            accepts_status = (
                signature is None
                or "status" in signature.parameters
                or any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in signature.parameters.values()
                )
            )
            if not accepts_status:
                result = method(context) if context is not None else method()
            else:
                kwargs: dict[str, Any] = {"status": status}
                if context is not None:
                    kwargs["context"] = context
                result = method(**kwargs)
            if inspect.isawaitable(result):
                await result
                return

        worker = self._file_worker_for_agent(agent)
        if worker is None or context is None:
            return
        scope_id = self._agent_scope_id(agent)
        if scope_id is None:
            return
        try:
            await worker.close_scope(scope_id, context, status=status)
        except TypeError as exc:
            if "status" not in str(exc):
                raise
            await worker.close_scope(scope_id, context)

    async def _close_agent_scope_safely(
        self,
        agent: Any,
        status: str = "completed",
        context: ToolExecutionContext | None = None,
    ) -> None:
        try:
            await self._close_agent_scope(agent, status, context)
        except Exception as exc:
            log.warning("Could not close sub-agent execution scope: %s", exc)

    @staticmethod
    def _context_for_agent(
        agent: Any,
        context: ToolExecutionContext | None,
    ) -> ToolExecutionContext | None:
        if context is None:
            return None
        values = vars(agent)
        work_dir = values.get("work_dir")
        if not work_dir:
            return context
        try:
            if Path(context.working_directory or ".").expanduser().resolve(
                strict=False
            ) == Path(work_dir).expanduser().resolve(strict=False):
                return context
        except (OSError, RuntimeError, ValueError):
            pass

        checker = values.get("permission_checker")
        builder = getattr(checker, "_execution_context", None)
        if inspect.ismethod(builder) or inspect.isfunction(builder):
            return builder()
        return replace(
            context,
            working_directory=str(Path(work_dir).expanduser().resolve(strict=False)),
        )

    def _select_llm(
        self,
        params: AgentToolParams,
        definition: AgentDef,
    ) -> LLMClient:
        model_override = params.model or (
            definition.model if definition.model != "inherit" else None
        )

        if model_override and model_override != "inherit":
            client = self._create_client_for_model(model_override)
            if client is not None:
                return client

        return self._parent_agent.client

    async def _execute_with_worktree(
        self,
        p: AgentToolParams,
        authorized_context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        if p.context_mode == "fork":
            return ToolResult(
                output=(
                    "Fork context is not supported with worktree isolation. "
                    "Use context_mode='fresh' for a worktree agent."
                ),
                is_error=True,
            )
        if self._worktree_manager is None:
            return ToolResult(
                output="Worktree isolation is not available: WorktreeManager not configured.",
                is_error=True,
            )

        from mewcode.agents.parser import AgentDef
        from mewcode.agents.tool_filter import (
            rebind_file_tools,
            resolve_agent_tools,
        )
        from mewcode.hooks.loader import load_project_hooks
        from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            PermissionMode,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings
        from mewcode.tools.file_state_cache import FileStateCache
        from mewcode.worktree.integration import (
            build_worktree_notice,
            generate_worktree_name,
        )

        definition: AgentDef | None = None
        if p.subagent_type:
            definition = self._agent_loader.get(p.subagent_type)
            if definition is None:
                return ToolResult(
                    output=f"Unknown agent type: '{p.subagent_type}'. "
                    f"Available types: {', '.join(t for t, _ in self._agent_loader.list_agents())}",
                    is_error=True,
                )
        else:
            definition = AgentDef(
                agent_type="worktree-agent",
                when_to_use="Isolated worktree agent",
                system_prompt="",
                disallowed_tools=[],
                model="inherit",
                max_turns=self._parent_agent.max_iterations,
                permission_mode="dontAsk",
                source="builtin",
            )

        wt_name = generate_worktree_name()
        try:
            wt = await self._worktree_manager.create(wt_name, "HEAD")
        except Exception as e:
            return ToolResult(
                output=f"Failed to create worktree: {e}",
                is_error=True,
            )

        child_hook_engine = None
        if self._parent_agent.hook_engine is not None:
            try:
                child_hooks = load_project_hooks(wt.path)
            except Exception as e:
                try:
                    await self._worktree_manager.auto_cleanup(wt_name, wt.head_commit)
                except Exception as cleanup_error:
                    log.warning(
                        "Failed to clean up worktree after Hook error: %s",
                        cleanup_error,
                    )
                return ToolResult(
                    output=f"Failed to load worktree project hooks: {e}",
                    is_error=True,
                )
            child_hook_engine = self._parent_agent.hook_engine.derive_for_agent(
                working_directory=wt.path,
                project_root=wt.path,
                hooks=child_hooks,
            )

        notice = build_worktree_notice(self._parent_agent.work_dir, wt.path)
        task = notice + "\n\n" + p.prompt

        client = self._select_llm(p, definition)

        _base_registry = (
            getattr(self._parent_agent, "_full_registry", None)
            or self._parent_agent.registry
        )
        filtered_registry = resolve_agent_tools(_base_registry, definition, False)
        # A worktree has an independent filesystem, so no read-before-edit
        # state may be inherited from the parent process.
        child_file_state_cache = FileStateCache()
        child_file_worker = self._derive_worktree_file_worker(wt.path)
        filtered_registry = rebind_file_tools(
            filtered_registry,
            child_file_state_cache,
            file_history=None,
            file_worker=child_file_worker,
        )

        pm_str = definition.permission_mode
        pm_enum = getattr(
            PermissionMode,
            PERMISSION_MODE_MAP.get(pm_str, "DEFAULT"),
            PermissionMode.DEFAULT,
        )
        child_permissions = derive_child_permission_settings(
            self._parent_agent.permission_mode,
            self._parent_agent.permission_checker,
            pm_enum,
        )
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(wt.path),
            rule_engine=RuleEngine(),
            mode=child_permissions.mode,
            shell_dialect=child_permissions.shell_dialect,
            mcp_policy=(
                self._parent_agent.permission_checker.mcp_policy
                if self._parent_agent.permission_checker is not None
                else None
            ),
            sandbox_manager=(
                self._parent_agent.permission_checker.sandbox_manager
                if self._parent_agent.permission_checker is not None
                else None
            ),
        )
        child_history_root = self._create_worktree_history_root(
            wt.path, child_file_worker, checker
        )

        sub_agent = LangChainRuntimeAgent(
            model=self._select_langchain_model(p, definition),
            client=client,
            registry=filtered_registry,
            protocol=self._parent_agent.protocol,
            work_dir=wt.path,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=definition.system_prompt,
            hook_engine=child_hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id
        sub_agent._owned_file_worker = child_file_worker

        child_task_id = p.name or p.subagent_type or f"agent-{sub_agent.agent_id}"
        child_history = self._worktree_history_view(
            child_history_root, sub_agent, task_id=child_task_id
        )
        if child_history is not None:
            sub_agent.file_history = child_history
            sub_agent.registry = rebind_file_tools(
                sub_agent.registry,
                child_file_state_cache,
                file_history=child_history,
                file_worker=child_file_worker,
            )

        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=sub_agent.trace_id,
        )
        sub_agent.agent_id = trace_node.agent_id

        terminal_status = "completed"
        try:
            try:
                result_text = await sub_agent.run_to_completion(task)
            except asyncio.CancelledError:
                terminal_status = "cancelled"
                raise
            except Exception as e:
                terminal_status = "failed"
                self._trace_manager.complete(trace_node.agent_id, "failed")
                return ToolResult(
                    output=f"Sub-agent in worktree failed: {e}",
                    is_error=True,
                )

            self._trace_manager.update(
                trace_node.agent_id,
                input_tokens=sub_agent.total_input_tokens,
                output_tokens=sub_agent.total_output_tokens,
            )
            self._trace_manager.complete(trace_node.agent_id, "completed")

            cleanup = await self._worktree_manager.auto_cleanup(wt_name, wt.head_commit)
            if cleanup.kept:
                result_text = (result_text or "") + (
                    f"\n[Worktree preserved at {cleanup.path}, branch {cleanup.branch}]"
                )

            return ToolResult(output=result_text or "(sub-agent returned no output)")
        finally:
            await self._close_agent_scope_safely(sub_agent, terminal_status)

    def _create_client_for_model(self, model_alias: str) -> LLMClient | None:
        if self._provider_config is None:
            return None

        from mewcode.client import create_client
        from mewcode.config import ProviderConfig

        model_map = {
            "haiku": "claude-haiku-4-5-20251001",
            "sonnet": "claude-sonnet-4-6-20250514",
            "opus": "claude-opus-4-6-20250514",
        }
        model_id = model_map.get(model_alias, model_alias)

        config = ProviderConfig(
            name=f"sub-{model_alias}",
            protocol=self._provider_config.protocol,
            base_url=self._provider_config.base_url,
            model=model_id,
            api_key=self._provider_config.api_key,
            context_window=self._provider_config.context_window,
        )
        try:
            return create_client(config)
        except Exception:
            return None

    def _select_langchain_model(self, params: AgentToolParams, definition: Any) -> Any:
        model_override = params.model or (
            definition.model if definition.model != "inherit" else None
        )
        if not model_override or model_override == "inherit":
            return self._parent_agent.model
        if self._provider_config is None:
            return self._parent_agent.model

        from mewcode.config import ProviderConfig
        from mewcode.langgraph_runtime.models import create_langchain_chat_model

        model_map = {
            "haiku": "claude-haiku-4-5-20251001",
            "sonnet": "claude-sonnet-4-6-20250514",
            "opus": "claude-opus-4-6-20250514",
        }
        config = ProviderConfig(
            name=f"sub-{model_override}",
            protocol=self._provider_config.protocol,
            base_url=self._provider_config.base_url,
            model=model_map.get(model_override, model_override),
            api_key=self._provider_config.api_key,
            context_window=self._provider_config.context_window,
        )
        return create_langchain_chat_model(config)
