# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

from mewcode.teams.mailbox import consume_messages

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any, cast

from mewcode.config import ConfigError, UntrustedProjectError, load_config
from mewcode.hooks import (
    HookConfigError,
    HookEngine,
    HookStateStore,
    load_project_hooks,
)
from mewcode.path_security import (
    absolute_path,
    ensure_secure_directory,
    is_link_like,
    secure_open_append_text,
)
from mewcode.permissions import PermissionMode
from mewcode.project_trust import ProjectTrustStore, ensure_project_trusted
from mewcode.sandbox import SandboxManager, SandboxUnavailableError


def _configure_project_logging(project_dir: Path) -> None:
    root = absolute_path(project_dir)
    log_dir = root / ".mewcode"
    if is_link_like(log_dir):
        raise OSError(f"refusing symlinked log directory: {log_dir}")
    ensure_secure_directory(log_dir, root=root)
    log_path = log_dir / "debug.log"
    if is_link_like(log_path):
        raise OSError(f"refusing symlinked log file: {log_path}")
    stream = secure_open_append_text(log_path, root=root)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
        stream=stream,
        force=True,
    )


def main() -> None:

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
    parser.add_argument("--internal-team-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    child_context = None
    project_root = Path.cwd()
    if args.internal_team_child:
        try:
            child_context = _load_internal_team_child_context(os.environ)
            worktree = Path(child_context["worktree"])
            os.chdir(worktree)
            project_root = Path(child_context["parent_project_root"])
            if (
                child_context["inherited_sandbox"]
                and child_context["permission_mode"] != PermissionMode.BYPASS.value
            ):
                _verify_inherited_team_sandbox(child_context)
        except (KeyError, ValueError, OSError) as e:
            print(f"Internal team child error: {e}", file=sys.stderr)
            sys.exit(2)

    try:
        trust_store = ProjectTrustStore()
        if args.trust_project:
            trust_store.trust(project_root)
        else:
            ensure_project_trusted(project_root, store=trust_store)
        config = load_config(project_root=project_root, trust_store=trust_store)
    except (ConfigError, UntrustedProjectError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        _configure_project_logging(Path.cwd())
    except OSError as e:
        print(f"Error: cannot safely open project log: {e}", file=sys.stderr)
        sys.exit(1)

    mode_str = (
        child_context["permission_mode"]
        if child_context is not None
        else (args.mode if args.mode else config.permission_mode)
    )
    permission_mode = PermissionMode(mode_str)

    if child_context is not None:
        selected = next(
            (p for p in config.providers if p.name == child_context["provider_name"]),
            None,
        )
        if selected is None:
            print("Internal team child error: configured provider was not found", file=sys.stderr)
            sys.exit(2)
        selected.model = child_context["model"] or selected.model
        config.providers = [selected]

    try:
        hooks = load_project_hooks(project_root)
    except HookConfigError as e:
        print(f"Hook config error: {e}", file=sys.stderr)
        sys.exit(1)

    inherited_backend = None
    if child_context is not None and child_context["inherited_sandbox"]:
        from mewcode.sandbox import InheritedSandboxBackend

        inherited_backend = InheritedSandboxBackend()
    elif child_context is not None and permission_mode is not PermissionMode.BYPASS:
        print("Internal team child error: required inherited sandbox is missing", file=sys.stderr)
        sys.exit(2)
    sandbox_manager = SandboxManager(Path.cwd(), config.sandbox, backend=inherited_backend)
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
            authorization_required=True,
            project_root=project_root,
            state_store=HookStateStore(),
        )
        if hooks
        else None
    )

    prompt = child_context["prompt"] if child_context is not None else args.p
    if prompt is not None:
        try:
            asyncio.run(
                _run_prompt_with_worker_cleanup(
                    config,
                    permission_mode,
                    hook_engine,
                    sandbox_manager,
                    prompt,
                    file_worker,
                    child_context=child_context,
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


def _load_internal_team_child_context(environment) -> dict[str, str | bool]:
    if environment.get("MEWCODE_INTERNAL_TEAM_CHILD") != "1":
        raise ValueError("missing internal child marker")
    required = {
        "permission_mode": "MEWCODE_PERMISSION_MODE",
        "team_name": "MEWCODE_TEAM_NAME",
        "teammate_name": "MEWCODE_TEAMMATE_NAME",
        "agent_id": "MEWCODE_TEAM_AGENT_ID",
        "agent_type": "MEWCODE_TEAM_AGENT_TYPE",
        "worktree": "MEWCODE_TEAM_WORKTREE",
        "team_dir": "MEWCODE_TEAM_DIR",
        "parent_project_root": "MEWCODE_PARENT_PROJECT_ROOT",
        "provider_name": "MEWCODE_PROVIDER_NAME",
        "model": "MEWCODE_MODEL",
        "prompt": "MEWCODE_TEAM_PROMPT",
        "ready_file": "MEWCODE_TEAM_READY_FILE",
    }
    result: dict[str, str | bool] = {}
    for key, env_name in required.items():
        value = environment.get(env_name)
        if value is None or "\x00" in value:
            raise ValueError(f"missing or invalid {env_name}")
        result[key] = value
    for key in ("worktree", "team_dir", "parent_project_root", "ready_file"):
        if not Path(str(result[key])).is_absolute():
            raise ValueError(f"{key} must be an absolute path")
    PermissionMode(str(result["permission_mode"]))
    result["inherited_sandbox"] = environment.get("MEWCODE_INHERITED_SANDBOX") == "1"
    result["outer_sandbox_backend"] = environment.get(
        "MEWCODE_OUTER_SANDBOX_BACKEND", ""
    )
    return result


def _verify_inherited_team_sandbox(context) -> None:
    """Reject a forged inherited marker outside the current Bubblewrap boundary."""
    if context.get("outer_sandbox_backend") != "bubblewrap" or not sys.platform.startswith("linux"):
        raise ValueError("unsupported inherited sandbox boundary")
    readonly_flag = getattr(os, "ST_RDONLY", 1)
    project_flags = os.statvfs(str(context["parent_project_root"])).f_flag
    worktree_flags = os.statvfs(str(context["worktree"])).f_flag
    team_flags = os.statvfs(str(context["team_dir"])).f_flag
    if not project_flags & readonly_flag:
        raise ValueError("inherited sandbox did not make the parent project read-only")
    if worktree_flags & readonly_flag or team_flags & readonly_flag:
        raise ValueError("inherited sandbox did not expose required writable roots")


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


def _configure_agent_notifications(
    agent,
    task_manager,
    team_manager,
    *,
    consume_lead_mailbox: bool,
):
    """Bind task notifications and, for the lead only, team mailbox delivery."""

    def drain_notifications() -> list[str]:
        notes = [
            f"<task-notification>\n<task_id>{task.id}</task_id>\n"
            f"<status>{task.status}</status>\n<result>{task.result}</result>\n"
            "</task-notification>"
            for task in task_manager.poll_completed()
        ]
        if consume_lead_mailbox:
            notes.extend(team_manager.drain_lead_mailbox())
        return notes

    agent.notification_fn = drain_notifications
    return drain_notifications


def _write_team_child_event(
    team_manager,
    child_context,
    *,
    event_type: str,
    result: str,
) -> None:
    from mewcode.teams.mailbox import create_message

    team_name = str(child_context["team_name"])
    agent_id = str(child_context["agent_id"])
    teammate_name = str(child_context["teammate_name"])
    team = team_manager.get_team(team_name)
    mailbox = team_manager.get_mailbox(team_name)
    if team is None or mailbox is None:
        return
    mailbox.write(
        team.lead_agent_id,
        create_message(
            from_agent=teammate_name,
            to_agent=team.lead_agent_id,
            content=result,
            summary=f"{teammate_name} {event_type}",
            message_type="teammate_event",
            metadata={
                "event_type": event_type,
                "agent_id": agent_id,
                "result": result,
            },
        ),
    )



async def _run_team_child_mailbox_loop(
    agent,
    conversation,
    team_manager,
    child_context,
    initial_result: str,
) -> None:
    team_name = str(child_context["team_name"])
    agent_id = str(child_context["agent_id"])
    mailbox = team_manager.get_mailbox(team_name)
    if mailbox is None:
        raise RuntimeError(f"Mailbox unavailable for team '{team_name}'")

    _write_team_child_event(
        team_manager,
        child_context,
        event_type="turn_completed",
        result=initial_result or "(teammate returned no output)",
    )
    while True:
        await asyncio.sleep(1)
        with consume_messages(mailbox, agent_id) as messages:
            if not messages:
                continue
            if any(message.message_type == "shutdown_request" for message in messages):
                _write_team_child_event(
                    team_manager,
                    child_context,
                    event_type="worker_stopped",
                    result="Teammate stopped",
                )
                return
            prompt = "\n\n".join(
                f"[Message from {message.from_agent}] {message.content}"
                for message in messages
            )
            _write_team_child_event(
                team_manager,
                child_context,
                event_type="turn_started",
                result="",
            )
            try:
                result = await agent.run_to_completion(prompt, conversation)
            except BaseException as error:
                _write_team_child_event(
                    team_manager,
                    child_context,
                    event_type="turn_failed",
                    result=f"Error: {error}",
                )
                raise
            _write_team_child_event(
                team_manager,
                child_context,
                event_type="turn_completed",
                result=result or "(teammate returned no output)",
            )



async def _run_line_terminal(config, permission_mode, hook_engine, sandbox_manager, file_worker) -> None:
    """Build the normal Agent execution chain behind the append-only frontend."""
    from mewcode.line_terminal import LineTerminalRunner

    provider = config.providers[0]
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.client import create_client, resolve_context_window
    from mewcode.commands import CommandRegistry
    from mewcode.commands.handlers import register_all_commands
    from mewcode.commands.handlers.skill_register import register_skill_commands
    from mewcode.commands.handlers.tasks import create_tasks_command
    from mewcode.commands.handlers.trace import create_trace_command
    from mewcode.commands.handlers.worktree import create_worktree_command
    from mewcode.config import WorktreeConfig
    from mewcode.file_worker.history import RemoteFileHistory
    from mewcode.filehistory import (
        FileHistory,
        rebind_session_file_runtime,
    )
    from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
    from mewcode.langgraph_runtime.models import create_langchain_chat_model
    from mewcode.mcp import MCPManager
    from mewcode.memory import SessionManager, cleanup_expired_sessions
    from mewcode.memory.auto_memory import MemoryManager
    from mewcode.memory.instructions import load_instructions
    from mewcode.permissions import (
        DangerousCommandDetector,
        MCPToolPolicy,
        PathSandbox,
        PermissionChecker,
        RuleEngine,
    )
    from mewcode.runtime.background_tasks import BackgroundTaskSupervisor
    from mewcode.skills import SkillExecutor, SkillLoader
    from mewcode.teams.manager import TeamManager
    from mewcode.tools import create_default_registry
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.enter_worktree import EnterWorktreeTool
    from mewcode.tools.exit_plan_mode import ExitPlanModeTool
    from mewcode.tools.exit_worktree import ExitWorktreeTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.tools.load_skill import LoadSkill, LoadSkillTools
    from mewcode.tools.team_create import TeamCreateTool
    from mewcode.tools.team_delete import TeamDeleteTool
    from mewcode.worktree import WorktreeManager

    task_supervisor = BackgroundTaskSupervisor()
    if hook_engine is not None:
        hook_engine.set_task_supervisor(task_supervisor)

    client = create_client(provider)
    await resolve_context_window(provider)
    work_dir = os.getcwd()
    checker = PermissionChecker(
        detector=DangerousCommandDetector(), sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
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
        file_history = FileHistory(work_dir, session.session_id)
    for tool in registry.list_tools():
        if hasattr(tool, "file_history"):
            cast(Any, tool).file_history = file_history
    agent = LangChainRuntimeAgent(
        model=create_langchain_chat_model(provider),
        client=client, registry=registry, protocol=provider.protocol, work_dir=work_dir,
        permission_checker=checker, context_window=provider.get_context_window(),
        instructions_content=load_instructions(work_dir), hook_engine=hook_engine,
        memory_manager=memory_manager, session_id=session.session_id,
        task_supervisor=task_supervisor,
        max_iterations=config.max_iterations,
    )
    await cleanup_expired_sessions(session_manager, agent)
    runtime = rebind_session_file_runtime(
        agent=agent,
        registry=registry,
        workspace_root=work_dir,
        session_id=session.session_id,
        file_worker=file_worker,
        context_provider=(
            lambda: __import__(
                "mewcode.tools.base", fromlist=["ToolExecutionContext"]
            ).ToolExecutionContext(
                working_directory=agent.work_dir,
                sandbox_policy=sandbox_manager.policy_for(
                    agent.permission_mode, workspace_root=agent.work_dir
                ),
            )
        ),
    )
    file_history = runtime.root_history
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
    task_manager = TaskManager(task_supervisor)
    trace_manager = TraceManager()
    loader = AgentLoader(work_dir, enable_verification=config.enable_verification_agent)
    loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)
    registry.register(AgentTool(agent_loader=loader, task_manager=task_manager, trace_manager=trace_manager,
                                parent_agent=agent, enable_fork=config.enable_fork, provider_config=provider,
                                worktree_manager=wt_manager, team_manager=team_manager))
    registry.register(TeamCreateTool(team_manager=team_manager, parent_agent=agent,
                                     teammate_mode=config.teammate_mode, is_interactive=True,
                                     enable_coordinator_mode=config.enable_coordinator_mode))
    registry.register(TeamDeleteTool(team_manager=team_manager, parent_agent=agent))
    agent._team_manager = team_manager
    _configure_agent_notifications(
        agent,
        task_manager,
        team_manager,
        consume_lead_mailbox=True,
    )
    from mewcode.tools.synthetic_output import SyntheticOutputTool
    registry.register(SyntheticOutputTool())
    agent_catalog = loader.list_agents()
    if agent_catalog:
        agent.set_agent_catalog(
            "## Available Sub-Agent Types\n\n"
            + "\n".join(f"- {name}: {desc}" for name, desc in agent_catalog)
            + "\n\nUse subagent_type to select a role. context_mode='fresh' "
            "(default) starts without parent conversation history; "
            "context_mode='fork' inherits the current conversation and requires "
            "enable_fork=true.",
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
                "task_supervisor": task_supervisor,
            },
            project_path=work_dir,
            model=provider.model,
            permission_mode=permission_mode.value,
        ).run()
    finally:
        pending_tasks = await task_manager.shutdown()
        pending_tasks.extend(
            task.id for task in await task_supervisor.shutdown()
        )
        if pending_tasks:
            logging.getLogger(__name__).warning(
                "Preserving team state because %d background task(s) did not stop",
                len(pending_tasks),
            )
        await agent.close()
        for team_name in list(team_manager._teams):
            try:
                team_manager.delete_team(team_name)
            except Exception as e:
                logging.getLogger(__name__).warning(
                    "Preserving team '%s' during shutdown: %s", team_name, e
                )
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
    child_context=None,
) -> None:
    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.client import create_client, resolve_context_window
    from mewcode.config import WorktreeConfig
    from mewcode.conversation import ConversationManager
    from mewcode.file_worker.history import RemoteFileHistory
    from mewcode.filehistory import (
        FileHistory,
        rebind_session_file_runtime,
    )
    from mewcode.langgraph_runtime.agent import LangChainRuntimeAgent
    from mewcode.langgraph_runtime.models import create_langchain_chat_model
    from mewcode.memory import SessionManager, cleanup_expired_sessions
    from mewcode.memory.instructions import load_instructions
    from mewcode.permissions import (
        DangerousCommandDetector,
        MCPToolPolicy,
        PathSandbox,
        PermissionChecker,
        RuleEngine,
    )
    from mewcode.teams.manager import TeamManager
    from mewcode.tools import create_default_registry
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.tools.team_create import TeamCreateTool
    from mewcode.tools.team_delete import TeamDeleteTool
    from mewcode.worktree import WorktreeManager

    provider = config.providers[0]
    client = create_client(provider)
    # 第 2 层：尽力从 provider 自动拉取模型的 context window（缓存在 provider 上）。
    # 不会抛异常或阻塞启动；失败则退化到映射表。
    await resolve_context_window(provider)
    work_dir = os.getcwd()
    project_root = (
        str(child_context["parent_project_root"])
        if child_context is not None
        else work_dir
    )
    mcp_policy = MCPToolPolicy(config.mcp_policy)
    checker = PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
            project_rules_path=Path(project_root) / ".mewcode" / "permissions.yaml",
            local_rules_path=Path(project_root) / ".mewcode" / "permissions.local.yaml",
        ),
        mode=permission_mode,
        shell_dialect=config.shell_dialect,
        mcp_policy=mcp_policy,
        sandbox_manager=sandbox_manager,
    )

    instructions = load_instructions(project_root)
    registry = create_default_registry(
        shell_dialect=config.shell_dialect,
        process_executor=sandbox_manager.executor,
        file_worker=file_worker,
    )
    registry.register(ToolSearchTool(registry, protocol=provider.protocol))
    session_manager = SessionManager(work_dir)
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
        file_history = FileHistory(work_dir, session.session_id)

    wt_cfg = config.worktree or WorktreeConfig()
    wt_manager = WorktreeManager(
        repo_root=work_dir,
        symlink_directories=wt_cfg.symlink_directories,
    )
    trace_manager = TraceManager()
    task_manager = TaskManager(task_supervisor)
    agent_loader = AgentLoader(project_root, enable_verification=config.enable_verification_agent)
    agent_loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)

    runtime_max_iterations = config.max_iterations
    if child_context is not None:
        from mewcode.agents.parser import AgentDef
        from mewcode.agents.tool_filter import build_teammate_tools
        from mewcode.teams.registry import AgentNameRegistry
        from mewcode.tools.agent_tool import TEAMMATE_ADDENDUM

        loaded_team = team_manager.get_team(str(child_context["team_name"]))
        if loaded_team is None:
            raise RuntimeError("independent teammate team metadata is unavailable")
        names = AgentNameRegistry.instance()
        names.register("lead", loaded_team.lead_agent_id)
        for loaded_member in loaded_team.members:
            names.register(loaded_member.name, loaded_member.agent_id)

        definition = agent_loader.get(str(child_context["agent_type"])) or AgentDef(
            agent_type=str(child_context["agent_type"]),
            when_to_use="Independent team member",
            system_prompt="",
            disallowed_tools=[],
            model="inherit",
            max_turns=100,
            permission_mode="dontAsk",
            source="builtin",
        )
        registry = build_teammate_tools(
            parent_registry=registry,
            team_manager=team_manager,
            team_name=str(child_context["team_name"]),
            agent_id=str(child_context["agent_id"]),
            agent_name=str(child_context["teammate_name"]),
            backend_type="tmux",
            definition=definition,
        )
        instructions = (definition.system_prompt or instructions) + TEAMMATE_ADDENDUM
        runtime_max_iterations = definition.max_turns

    agent = LangChainRuntimeAgent(
        model=create_langchain_chat_model(provider),
        client=client,
        registry=registry,
        protocol=provider.protocol,
        work_dir=work_dir,
        permission_checker=checker,
        context_window=provider.get_context_window(),
        instructions_content=instructions,
        hook_engine=hook_engine,
        task_supervisor=task_supervisor,
        session_id=session.session_id,
        max_iterations=runtime_max_iterations,
    )
    await cleanup_expired_sessions(session_manager, agent)
    runtime = rebind_session_file_runtime(
        agent=agent,
        registry=registry,
        workspace_root=work_dir,
        session_id=session.session_id,
        file_worker=file_worker,
        context_provider=(
            lambda: __import__(
                "mewcode.tools.base", fromlist=["ToolExecutionContext"]
            ).ToolExecutionContext(
                working_directory=agent.work_dir,
                sandbox_policy=sandbox_manager.policy_for(
                    agent.permission_mode, workspace_root=agent.work_dir
                ),
            )
        ),
    )
    file_history = runtime.root_history

    if child_context is not None:
        agent.agent_id = str(child_context["agent_id"])
        agent.team_name = str(child_context["team_name"])
        agent._team_manager = team_manager

    if child_context is None:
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
            teammate_mode=config.teammate_mode,
            is_interactive=False,
            enable_coordinator_mode=config.enable_coordinator_mode,
        ))
        registry.register(TeamDeleteTool(team_manager=team_manager, parent_agent=agent))

    if child_context is not None:
        ready = Path(str(child_context["ready_file"]))
        temporary = ready.with_name(f".{ready.name}.{os.getpid()}.tmp")
        temporary.write_text("ready\n", encoding="utf-8")
        os.replace(temporary, ready)

    drain_notifications = _configure_agent_notifications(
        agent,
        task_manager,
        team_manager,
        consume_lead_mailbox=child_context is None,
    )

    conv = ConversationManager()
    try:
        last_result = await agent.run_to_completion(prompt, conv)
    except BaseException:
        session.close()
        await agent.close()
        raise
    print(last_result, flush=True)

    if child_context is not None:
        from mewcode.teams.mailbox import create_message

        team = team_manager.get_team(str(child_context["team_name"]))
        mailbox = team_manager.get_mailbox(str(child_context["team_name"]))
        if team is not None and mailbox is not None:
            mailbox.write(
                team.lead_agent_id,
                create_message(
                    from_agent=str(child_context["teammate_name"]),
                    to_agent=team.lead_agent_id,
                    content=last_result or "(teammate returned no output)",
                    summary=f"{child_context['teammate_name']} completed",
                ),
            )
        session.close()
        await agent.close()
        return

    if not team_manager._teams:
        session.close()
        await agent.close()
        return

    for _ in range(90):
        await asyncio.sleep(2)
        running = {k: not t.done() for k, t in task_manager._async_tasks.items()}
        notes = drain_notifications()
        if not notes:
            has_running = any(v for v in running.values())
            if not has_running:
                break
            continue
        for note in notes:
            conv.add_system_reminder(note)
        last_result = await agent.run_to_completion(
            "Teammate notifications received. Process them and continue.", conv
        )
        print(last_result, flush=True)
    session.close()
    await agent.close()


async def _run_prompt_with_worker_cleanup(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    prompt: str,
    file_worker,
    child_context=None,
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
            child_context=child_context,
        )
    finally:
        await task_supervisor.shutdown(timeout=3.0)
        if file_worker is not None:
            await file_worker.close()


if __name__ == "__main__":
    main()
