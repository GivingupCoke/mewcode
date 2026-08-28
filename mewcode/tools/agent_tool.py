# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mewcode.tools.base import Tool, ToolResult

if TYPE_CHECKING:
    from mewcode.agent import Agent
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.client import LLMClient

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
    run_in_background: bool = Field(
        default=False,
        description=(
            "Request asynchronous execution and return a task ID immediately. "
            "Fork mode and roles configured for background execution run in the "
            "background even when this is false."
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
    return PermissionMode.BYPASS if mode is PermissionMode.BYPASS else PermissionMode.DONT_ASK


class AgentTool(Tool):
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
        parent_agent: Agent,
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
        p: AgentToolParams = params  # type: ignore[assignment]

        if p.team_name:
            return await self._execute_as_teammate(p)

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
            return await self._execute_with_worktree(p)

        from mewcode.agents.fork import ForkError, build_forked_messages
        from mewcode.agents.parser import AgentDef
        from mewcode.agents.tool_filter import resolve_agent_tools
        from mewcode.agent import Agent as AgentClass
        from mewcode.conversation import ConversationManager
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            PermissionMode,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings

        conversation: ConversationManager
        if is_fork:
            try:
                parent_conv = getattr(self._parent_agent, '_current_conversation', None)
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

        # 判断是否后台运行
        is_background = p.run_in_background or definition.background or is_fork

        # 过滤工具（coordinator 模式可能缩减了注册表，这里用完整注册表）
        _base_registry = getattr(self._parent_agent, '_full_registry', None) or self._parent_agent.registry
        filtered_registry = resolve_agent_tools(
            _base_registry, definition, is_background
        )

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

        # 创建子 agent
        sub_agent = AgentClass(
            client=client,
            registry=filtered_registry,
            protocol=self._parent_agent.protocol,
            work_dir=self._parent_agent.work_dir,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=definition.system_prompt,
            hook_engine=self._parent_agent.hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id

        # fork 子 agent 继承父 agent 的替换状态，确保共享的 tool_use_id 做出一致的
        # 决策——这样父子共享的 prompt cache 前缀才能保持字节级一致
        if is_fork:
            from mewcode.context import clone_replacement_state
            sub_agent.replacement_state = clone_replacement_state(
                self._parent_agent.replacement_state
            )

        # 注册追踪节点
        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=sub_agent.trace_id,
        )
        sub_agent.agent_id = trace_node.agent_id

        agent_name = p.name or p.subagent_type or f"agent-{trace_node.agent_id}"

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
        try:
            if is_fork:
                result_text = await sub_agent.run_to_completion("", conversation)
            else:
                result_text = await sub_agent.run_to_completion(p.prompt)
        except Exception as e:
            self._trace_manager.complete(trace_node.agent_id, "failed")
            return ToolResult(
                output=f"Sub-agent failed: {e}", is_error=True
            )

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

    async def _execute_as_teammate(self, p: AgentToolParams) -> ToolResult:
        if self._team_manager is None:
            return ToolResult(output="TeamManager not configured.", is_error=True)
        if self._worktree_manager is None:
            return ToolResult(output="WorktreeManager not configured for team spawn.", is_error=True)

        from mewcode.agents.fork import ForkError, build_forked_messages
        from mewcode.agents.parser import AgentDef
        from mewcode.agents.tool_filter import build_teammate_tools
        from mewcode.agent import Agent as AgentClass
        from mewcode.conversation import ConversationManager
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            PermissionMode,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings
        from mewcode.teams.models import BackendType, TeammateInfo
        from mewcode.teams.registry import AgentNameRegistry

        team = self._team_manager.get_team(p.team_name)
        if team is None:
            return ToolResult(output=f"Team '{p.team_name}' not found. Create it first with TeamCreate.", is_error=True)

        base_name = p.name or p.subagent_type or "worker"
        existing_names = {m.name for m in team.members}
        teammate_name = base_name
        if teammate_name in existing_names:
            counter = 2
            while f"{base_name}-{counter}" in existing_names:
                counter += 1
            teammate_name = f"{base_name}-{counter}"

        # 1. 加载 agent 定义
        definition: AgentDef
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
                parent_conv = getattr(self._parent_agent, '_current_conversation', None)
                if parent_conv is None:
                    return ToolResult(output="Cannot fork: no active conversation.", is_error=True)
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
        from mewcode.teams.models import BackendType
        if is_fork and backend in (BackendType.TMUX, BackendType.ITERM2):
            return ToolResult(
                output=(
                    f"Fork context is not supported for {backend.value} teammates. "
                    "Use context_mode='fresh' or teammate_mode='in-process'."
                ),
                is_error=True,
            )

        # 2. 创建 worktree
        wt_name = f"team-{p.team_name}/{teammate_name}"
        try:
            wt = await self._worktree_manager.create(wt_name, "HEAD")
        except Exception as e:
            return ToolResult(output=f"Failed to create worktree for teammate: {e}", is_error=True)

        # 3. 选择 LLM
        client = self._select_llm(p, definition)

        # 5. 构建队友的工具集
        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=self._parent_agent.trace_id or self._parent_agent.agent_id,
        )
        agent_id = trace_node.agent_id

        _has_full = getattr(self._parent_agent, '_full_registry', None) is not None
        full_registry = getattr(self._parent_agent, '_full_registry', None) or self._parent_agent.registry
        _full_tools = [t.name for t in full_registry.list_tools()]
        log.info(
            "[teammate] has_full_registry=%s full_tools=%d names=%s backend=%s def_tools=%s def_disallowed=%s",
            _has_full, len(_full_tools), _full_tools,
            backend.value,
            getattr(definition, 'tools', []),
            getattr(definition, 'disallowed_tools', []),
        )
        teammate_registry = build_teammate_tools(
            parent_registry=full_registry,
            team_manager=self._team_manager,
            team_name=p.team_name,
            agent_id=agent_id,
            agent_name=teammate_name,
            backend_type=backend.value,
            definition=definition,
        )
        _tm_tools = [t.name for t in teammate_registry.list_tools()]
        log.info("[teammate] result_tools=%d names=%s", len(_tm_tools), _tm_tools)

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

        sub_agent = AgentClass(
            client=client,
            registry=teammate_registry,
            protocol=self._parent_agent.protocol,
            work_dir=wt.path,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=instructions,
            hook_engine=self._parent_agent.hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id
        sub_agent.agent_id = agent_id
        sub_agent.team_name = p.team_name
        sub_agent._team_manager = self._team_manager
        if is_fork:
            from mewcode.context import clone_replacement_state
            sub_agent.replacement_state = clone_replacement_state(
                self._parent_agent.replacement_state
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
                p.model or (
                    definition.model
                    if definition.model != "inherit"
                    else getattr(self._provider_config, "model", "")
                ),
            ),
            worktree_path=wt.path,
            backend_type=backend.value,
            is_active=True,
        )
        self._team_manager.register_member(p.team_name, member)

        # 8. 按后端类型启动队友
        if backend in (BackendType.TMUX, BackendType.ITERM2):
            return await self._spawn_pane_teammate(
                p, team, member, backend, wt, agent_id, teammate_name,
                definition, child_permissions.mode,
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
        self, p: Any, team: Any, member: Any, backend: Any, wt: Any,
        agent_id: str, teammate_name: str, definition: Any,
        child_permission_mode: Any,
    ) -> ToolResult:
        from mewcode.teams.models import BackendType
        from mewcode.teams.child_launch import prepare_team_child_launch

        mailbox = self._team_manager.get_mailbox(p.team_name)
        if mailbox is None:
            return ToolResult(output="Team mailbox is unavailable.", is_error=True)
        sandbox_manager = getattr(self._parent_agent.permission_checker, "sandbox_manager", None)
        if sandbox_manager is None:
            return ToolResult(output="OS sandbox manager is unavailable.", is_error=True)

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
                raise RuntimeError("independent teammate did not report ready within 10 seconds")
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


    def _select_llm(
        self,
        params: AgentToolParams,
        definition: AgentDef,
    ) -> LLMClient:
        from mewcode.agents.parser import AgentDef

        model_override = params.model or (
            definition.model if definition.model != "inherit" else None
        )

        if model_override and model_override != "inherit":
            client = self._create_client_for_model(model_override)
            if client is not None:
                return client

        return self._parent_agent.client


    async def _execute_with_worktree(self, p: AgentToolParams) -> ToolResult:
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
        from mewcode.agents.tool_filter import resolve_agent_tools
        from mewcode.agent import Agent as AgentClass
        from mewcode.conversation import ConversationManager
        from mewcode.permissions import (
            DangerousCommandDetector,
            PathSandbox,
            PermissionChecker,
            PermissionMode,
            RuleEngine,
        )
        from mewcode.permissions.child_policy import derive_child_permission_settings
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

        notice = build_worktree_notice(self._parent_agent.work_dir, wt.path)
        task = notice + "\n\n" + p.prompt

        client = self._select_llm(p, definition)

        _base_registry = getattr(self._parent_agent, '_full_registry', None) or self._parent_agent.registry
        filtered_registry = resolve_agent_tools(
            _base_registry, definition, False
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

        sub_agent = AgentClass(
            client=client,
            registry=filtered_registry,
            protocol=self._parent_agent.protocol,
            work_dir=wt.path,
            max_iterations=definition.max_turns,
            permission_checker=checker,
            context_window=self._parent_agent.context_window,
            instructions_content=definition.system_prompt,
            hook_engine=self._parent_agent.hook_engine,
            task_supervisor=self._parent_agent.task_supervisor,
        )
        sub_agent.parent_id = self._parent_agent.agent_id
        sub_agent.trace_id = self._parent_agent.trace_id or self._parent_agent.agent_id

        trace_node = self._trace_manager.create(
            agent_type=definition.agent_type,
            parent_id=self._parent_agent.agent_id,
            trace_id=sub_agent.trace_id,
        )
        sub_agent.agent_id = trace_node.agent_id

        try:
            result_text = await sub_agent.run_to_completion(task)
        except Exception as e:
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
