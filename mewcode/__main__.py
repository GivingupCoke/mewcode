# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from mewcode.config import ConfigError, UntrustedProjectError, load_config
from mewcode.project_trust import ProjectTrustStore, ensure_project_trusted
from mewcode.hooks import HookConfigError, HookEngine, load_hooks
from mewcode.permissions import PermissionMode
from mewcode.sandbox import SandboxManager, SandboxUnavailableError


def main() -> None:
    # 先确保 .mewcode/ 目录存在，否则下面写 debug.log 会因目录不存在而崩溃
    Path(".mewcode").mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        filename=".mewcode/debug.log",
        filemode="w",
    )

    parser = argparse.ArgumentParser(prog="mewcode", description="MewCode AI coding assistant")
    parser.add_argument(
        "--mode",
        choices=[m.value for m in PermissionMode],
        default=None,
        help="Permission mode (overrides config.yaml)",
    )
    parser.add_argument(
        "--trust-project",
        action="store_true",
        help="Trust the current project's executable configuration after review",
    )
    parser.add_argument(
        "-p",
        metavar="PROMPT",
        default=None,
        help="Run non-interactively: execute the prompt and print the result to stdout",
    )
    args = parser.parse_args()

    try:
        trust_store = ProjectTrustStore()
        if args.trust_project:
            trust_store.trust(Path.cwd())
        else:
            ensure_project_trusted(Path.cwd(), store=trust_store)
        config = load_config(trust_store=trust_store)
    except (ConfigError, UntrustedProjectError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    mode_str = args.mode if args.mode else config.permission_mode
    permission_mode = PermissionMode(mode_str)

    try:
        hooks = load_hooks(config.raw_hooks)
    except HookConfigError as e:
        print(f"Hook config error: {e}", file=sys.stderr)
        sys.exit(1)

    sandbox_manager = SandboxManager(Path.cwd(), config.sandbox)
    try:
        sandbox_status = sandbox_manager.initialize()
    except SandboxUnavailableError as e:
        print(f"Sandbox error: {e}", file=sys.stderr)
        sys.exit(1)
    if sandbox_status.warning:
        print(f"Warning: {sandbox_status.warning}", file=sys.stderr)

    from mewcode.file_worker import FileWorkerClient
    file_worker = (
        FileWorkerClient(sandbox_manager.backend)
        if sandbox_status.enforced
        else None
    )

    hook_engine = (
        HookEngine(
            hooks,
            process_executor=sandbox_manager.executor,
            sandbox_policy=sandbox_manager.policy_for(permission_mode),
            working_directory=Path.cwd(),
            shell_dialect=config.shell_dialect,
        )
        if hooks
        else None
    )

    if args.p is not None:
        try:
            asyncio.run(
                _run_prompt_with_worker_cleanup(
                    config,
                    permission_mode,
                    hook_engine,
                    sandbox_manager,
                    args.p,
                    file_worker,
                )
            )
        finally:
            sandbox_manager.close()
        return

    try:
        asyncio.run(_run_line_terminal(
            config, permission_mode, hook_engine, sandbox_manager, file_worker
        ))
    finally:
        if file_worker is not None:
            file_worker.terminate_nowait()
        sandbox_manager.close()


class _ExecutionBoundarySync:
    def __init__(self, agent, sandbox_manager, *, file_worker=None, mcp_manager=None):
        self.agent = agent
        self.sandbox_manager = sandbox_manager
        self.file_worker = file_worker
        self.mcp_manager = mcp_manager
        self._pending: tuple[object, object] | None = None
        self._task: asyncio.Task | None = None

    def callback(self, work_dir, permission_mode) -> None:
        self._pending = (work_dir, permission_mode)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while self._pending is not None:
            work_dir, permission_mode = self._pending
            self._pending = None
            policy = self.sandbox_manager.policy_for(
                permission_mode, workspace_root=work_dir
            )
            if self.mcp_manager is not None:
                await self.mcp_manager.rebind_sandbox(policy)
            if self.file_worker is not None:
                from mewcode.tools.base import ToolExecutionContext

                await self.file_worker.rebind(
                    ToolExecutionContext(
                        working_directory=work_dir,
                        sandbox_policy=policy,
                    )
                )

    async def drain(self) -> None:
        if self._task is not None:
            await self._task

    async def close(self) -> None:
        await self.drain()
        self._task = None


def _install_execution_boundary_sync(
    agent, sandbox_manager, *, file_worker=None, mcp_manager=None
) -> _ExecutionBoundarySync:
    tracker = _ExecutionBoundarySync(
        agent,
        sandbox_manager,
        file_worker=file_worker,
        mcp_manager=mcp_manager,
    )
    agent.execution_boundary_changed = tracker.callback
    return tracker


async def _run_line_terminal(config, permission_mode, hook_engine, sandbox_manager, file_worker) -> None:
    """Build the normal Agent execution chain behind the append-only frontend."""
    from mewcode.line_terminal import LineTerminalRunner

    provider = config.providers[0]
    from mewcode.agent import Agent
    from mewcode.client import create_client, resolve_context_window
    from mewcode.memory.instructions import load_instructions
    from mewcode.memory.auto_memory import MemoryManager
    from mewcode.memory import SessionManager
    from mewcode.file_worker.history import RemoteFileHistory
    from mewcode.skills import SkillLoader, SkillExecutor
    from mewcode.tools.load_skill import LoadSkill, LoadSkillTools
    from mewcode.tools.exit_plan_mode import ExitPlanModeTool
    from mewcode.commands import CommandRegistry
    from mewcode.commands.handlers import register_all_commands
    from mewcode.commands.handlers.skill_register import register_skill_commands
    from mewcode.commands.handlers.worktree import create_worktree_command
    from mewcode.commands.handlers.tasks import create_tasks_command
    from mewcode.commands.handlers.trace import create_trace_command
    from mewcode.permissions import DangerousCommandDetector, PathSandbox, PermissionChecker, RuleEngine, MCPToolPolicy
    from mewcode.tools import create_default_registry
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.teams.manager import TeamManager
    from mewcode.tools.team_create import TeamCreateTool
    from mewcode.tools.team_delete import TeamDeleteTool
    from mewcode.tools.enter_worktree import EnterWorktreeTool
    from mewcode.tools.exit_worktree import ExitWorktreeTool
    from mewcode.worktree import WorktreeManager
    from mewcode.config import WorktreeConfig
    from mewcode.mcp import MCPManager

    client = create_client(provider)
    await resolve_context_window(provider)
    work_dir = os.getcwd()
    checker = PermissionChecker(
        detector=DangerousCommandDetector(), sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
            user_rules_path=Path.home() / ".mewcode" / "permissions.yaml",
            project_rules_path=Path(work_dir) / ".mewcode" / "permissions.yaml",
            local_rules_path=Path(work_dir) / ".mewcode" / "permissions.local.yaml",
        ), mode=permission_mode, shell_dialect=config.shell_dialect,
        mcp_policy=MCPToolPolicy(config.mcp_policy), sandbox_manager=sandbox_manager,
    )
    registry = create_default_registry(
        shell_dialect=config.shell_dialect, process_executor=sandbox_manager.executor,
        file_worker=file_worker,
    )
    # Keep the normal tool lifecycle complete in the line frontend.
    skill_loader = SkillLoader(work_dir)
    skill_loader.load_all()
    load_skill = LoadSkill()
    load_skill_tools = LoadSkillTools(project_root=work_dir)
    registry.register(load_skill)
    registry.register(load_skill_tools)
    registry.register(ToolSearchTool(registry, protocol=provider.protocol))
    from mewcode.tools.ask_user import AskUserTool
    registry.register(AskUserTool())
    exit_plan = ExitPlanModeTool()
    registry.register(exit_plan)
    memory_manager = MemoryManager(work_dir)
    session_manager = SessionManager(work_dir)
    session_manager.cleanup()
    session = session_manager.create()
    if file_worker is not None:
        file_history = RemoteFileHistory(
            file_worker,
            context_provider=lambda: __import__(
                "mewcode.tools.base", fromlist=["ToolExecutionContext"]
            ).ToolExecutionContext(
                working_directory=agent.work_dir,
                sandbox_policy=sandbox_manager.policy_for(
                    agent.permission_mode, workspace_root=agent.work_dir
                ),
            ),
        )
        file_history.configure(
            workspace_root=work_dir,
            session_id=session.session_id,
            storage_root=sandbox_manager.session_tmp,
        )
    else:
        from mewcode.filehistory import FileHistory
        file_history = FileHistory(work_dir, session.session_id)
    for tool in registry.list_tools():
        if hasattr(tool, "file_history"):
            tool.file_history = file_history
    agent = Agent(
        client=client, registry=registry, protocol=provider.protocol, work_dir=work_dir,
        permission_checker=checker, context_window=provider.get_context_window(),
        instructions_content=load_instructions(work_dir), hook_engine=hook_engine,
        memory_manager=memory_manager,
    )
    agent.session_id = session.session_id
    agent.file_history = file_history
    load_skill.set_loader(skill_loader)
    load_skill.set_agent(agent)
    load_skill_tools.set_loader(skill_loader)
    load_skill_tools.set_agent(agent)
    exit_plan._is_plan_mode = lambda: agent.plan_mode
    exit_plan._plan_exists = lambda: agent._get_plan_path().exists()
    skill_executor = SkillExecutor(
        agent=agent, client=client, protocol=provider.protocol
    )
    catalog = skill_loader.get_catalog()
    if catalog:
        agent.set_skill_catalog(
            "You can use the following Skills:\n\n"
            + "\n".join(f"- {name}: {desc}" for name, desc in catalog)
        )
    wt_cfg = config.worktree or WorktreeConfig()
    wt_manager = WorktreeManager(repo_root=work_dir, symlink_directories=wt_cfg.symlink_directories)
    restored = wt_manager.restore_session()
    if restored:
        agent.set_work_dir(restored.worktree_path)
    registry.register(EnterWorktreeTool(worktree_manager=wt_manager, on_work_dir_changed=agent.set_work_dir))
    registry.register(ExitWorktreeTool(worktree_manager=wt_manager, on_work_dir_changed=agent.set_work_dir))
    task_manager, trace_manager = TaskManager(), TraceManager()
    loader = AgentLoader(work_dir, enable_verification=config.enable_verification_agent)
    loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)
    registry.register(AgentTool(agent_loader=loader, task_manager=task_manager, trace_manager=trace_manager,
                                parent_agent=agent, enable_fork=config.enable_fork, provider_config=provider,
                                worktree_manager=wt_manager, team_manager=team_manager))
    registry.register(TeamCreateTool(team_manager=team_manager, parent_agent=agent,
                                     teammate_mode="in-process", is_interactive=False,
                                     enable_coordinator_mode=config.enable_coordinator_mode))
    registry.register(TeamDeleteTool(team_manager=team_manager, parent_agent=agent))
    agent._team_manager = team_manager
    from mewcode.tools.synthetic_output import SyntheticOutputTool
    registry.register(SyntheticOutputTool())
    agent_catalog = loader.list_agents()
    if agent_catalog:
        agent.set_agent_catalog(
            "## Available Sub-Agent Types\n\n"
            + "\n".join(f"- {name}: {desc}" for name, desc in agent_catalog),
            catalog_list=agent_catalog,
        )
    mcp_manager = None
    boundary_sync: _ExecutionBoundarySync | None = None

    if config.mcp_servers:
        async def request_mcp_trust(name, _config, fingerprint):
            from mewcode.line_terminal import LineTranscript, _LineInput

            transcript = LineTranscript()
            transcript.append("permission", f"Trust MCP server {name} ({fingerprint})?")
            answer = await _LineInput(transcript).read("Trust? [y]es/[n]o")
            return answer is not None and answer.strip().lower() in {"y", "yes"}

        mcp_manager = MCPManager(
            MCPToolPolicy(config.mcp_policy),
            sandbox_backend=sandbox_manager.backend,
            sandbox_policy=sandbox_manager.policy_for(
                agent.permission_mode, workspace_root=agent.work_dir
            ),
        )
        mcp_manager.load_configs(config.mcp_servers)
        errors = await mcp_manager.register_all_tools(
            registry, request_server_trust=request_mcp_trust
        )
        for error in errors:
            print(f"[error] MCP: {error}", flush=True)
    if mcp_manager is not None or file_worker is not None:
        boundary_sync = _install_execution_boundary_sync(
            agent,
            sandbox_manager,
            file_worker=file_worker,
            mcp_manager=mcp_manager,
        )
    command_registry = CommandRegistry()
    register_all_commands(command_registry)
    command_registry.register_sync(create_worktree_command(wt_manager))
    command_registry.register_sync(create_tasks_command(task_manager))
    command_registry.register_sync(create_trace_command(trace_manager, agent.agent_id))
    register_skill_commands(command_registry, skill_loader, skill_executor)
    try:
        if hook_engine is not None:
            from mewcode.hooks import HookContext

            await hook_engine.run_hooks("startup", HookContext(event_name="startup"))
        await LineTerminalRunner(
            agent,
            session=session,
            session_manager=session_manager,
            memory_manager=memory_manager,
            mcp_manager=mcp_manager,
            file_worker=file_worker,
            hook_engine=hook_engine,
            command_registry=command_registry,
            config={
                "skill_loader": skill_loader,
                "skill_executor": skill_executor,
            },
            project_path=work_dir,
            model=provider.model,
            permission_mode=permission_mode.value,
        ).run()
    finally:
        if hook_engine is not None:
            from mewcode.hooks import HookContext

            await hook_engine.run_hooks("shutdown", HookContext(event_name="shutdown"))
        for team_name in list(team_manager._teams):
            try:
                team = team_manager._teams[team_name]
                for member in team.members:
                    team.set_member_active(member.name, False)
                team_manager.delete_team(team_name)
            except Exception:
                pass
        session.close()
        if boundary_sync is not None:
            await boundary_sync.close()
        if mcp_manager is not None:
            await mcp_manager.shutdown()
        if file_worker is not None:
            await file_worker.close()


async def _run_prompt(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    prompt: str,
    file_worker,
    task_supervisor,
) -> None:
    from mewcode.agent import Agent
    from mewcode.client import create_client, resolve_context_window
    from mewcode.conversation import ConversationManager
    from mewcode.memory.instructions import load_instructions
    from mewcode.permissions import (
        DangerousCommandDetector,
        PathSandbox,
        PermissionChecker,
        RuleEngine,
        MCPToolPolicy,
    )
    from mewcode.tools import create_default_registry
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.teams.manager import TeamManager
    from mewcode.teams.models import BackendType
    from mewcode.tools.team_create import TeamCreateTool
    from mewcode.tools.team_delete import TeamDeleteTool
    from mewcode.worktree import WorktreeManager
    from mewcode.config import WorktreeConfig

    provider = config.providers[0]
    client = create_client(provider)
    # 第 2 层：尽力从 provider 自动拉取模型的 context window（缓存在 provider 上）。
    # 不会抛异常或阻塞启动；失败则退化到映射表。
    await resolve_context_window(provider)
    work_dir = os.getcwd()
    home = Path.home()

    mcp_policy = MCPToolPolicy(config.mcp_policy)
    checker = PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
            user_rules_path=home / ".mewcode" / "permissions.yaml",
            project_rules_path=Path(work_dir) / ".mewcode" / "permissions.yaml",
            local_rules_path=Path(work_dir) / ".mewcode" / "permissions.local.yaml",
        ),
        mode=permission_mode,
        shell_dialect=config.shell_dialect,
        mcp_policy=mcp_policy,
        sandbox_manager=sandbox_manager,
    )

    instructions = load_instructions(work_dir)
    registry = create_default_registry(
        shell_dialect=config.shell_dialect,
        process_executor=sandbox_manager.executor,
        file_worker=file_worker,
    )
    registry.register(ToolSearchTool(registry, protocol=provider.protocol))

    agent = Agent(
        client=client,
        registry=registry,
        protocol=provider.protocol,
        work_dir=work_dir,
        permission_checker=checker,
        context_window=provider.get_context_window(),
        instructions_content=instructions,
        hook_engine=hook_engine,
        task_supervisor=task_supervisor,
    )

    wt_cfg = config.worktree or WorktreeConfig()
    wt_manager = WorktreeManager(
        repo_root=work_dir,
        symlink_directories=wt_cfg.symlink_directories,
    )
    trace_manager = TraceManager()
    task_manager = TaskManager(task_supervisor)
    agent_loader = AgentLoader(work_dir, enable_verification=config.enable_verification_agent)
    agent_loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)

    agent_tool = AgentTool(
        agent_loader=agent_loader,
        task_manager=task_manager,
        trace_manager=trace_manager,
        parent_agent=agent,
        enable_fork=config.enable_fork,
        provider_config=provider,
        worktree_manager=wt_manager,
        team_manager=team_manager,
    )
    registry.register(agent_tool)
    registry.register(TeamCreateTool(
        team_manager=team_manager,
        parent_agent=agent,
        teammate_mode="in-process",
        is_interactive=False,
        enable_coordinator_mode=config.enable_coordinator_mode,
    ))
    registry.register(TeamDeleteTool(team_manager=team_manager, parent_agent=agent))

    def drain_notifications() -> list[str]:
        notes: list[str] = []
        for t in task_manager.poll_completed():
            notes.append(
                f"<task-notification>\n<task_id>{t.id}</task_id>\n"
                f"<status>{t.status}</status>\n<result>{t.result}</result>\n"
                f"</task-notification>"
            )
        notes.extend(team_manager.drain_lead_mailbox())
        return notes

    def drain_mailbox_only() -> list[str]:
        return team_manager.drain_lead_mailbox()

    agent.notification_fn = drain_mailbox_only

    conv = ConversationManager()
    last_result = await agent.run_to_completion(prompt, conv)
    print(last_result, flush=True)

    if not team_manager._teams:
        return

    import sys
    for i in range(90):
        await asyncio.sleep(2)
        running = {k: not t.done() for k, t in task_manager._async_tasks.items()}
        completed_ids = [t.id for t in task_manager._tasks.values() if t.status != "running"]
        print(f"[poll {i}] running={running} completed={completed_ids} teams={list(team_manager._teams.keys())} queue_size={task_manager._notify_queue.qsize()}", file=sys.stderr, flush=True)
        notes = drain_notifications()
        if not notes:
            has_running = any(v for v in running.values())
            if not has_running:
                print(f"[poll {i}] no running tasks, breaking", file=sys.stderr, flush=True)
                break
            continue
        for note in notes:
            conv.add_system_reminder(note)
        last_result = await agent.run_to_completion(
            "Teammate notifications received. Process them and continue.", conv
        )
        print(last_result, flush=True)


async def _run_prompt_with_worker_cleanup(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    prompt: str,
    file_worker,
) -> None:
    from mewcode.runtime.background_tasks import BackgroundTaskSupervisor

    task_supervisor = BackgroundTaskSupervisor()
    if hook_engine is not None:
        hook_engine.set_task_supervisor(task_supervisor)
    try:
        await _run_prompt(
            config,
            permission_mode,
            hook_engine,
            sandbox_manager,
            prompt,
            file_worker,
            task_supervisor,
        )
    finally:
        await task_supervisor.shutdown(timeout=3.0)
        if file_worker is not None:
            await file_worker.close()


if __name__ == "__main__":
    main()
