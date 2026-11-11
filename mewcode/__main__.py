from __future__ import annotations

from mewcode.teams.mailbox import consume_messages

import argparse
import asyncio
from dataclasses import replace
from contextlib import ExitStack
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
    secure_atomic_write_text,
    secure_open_append_text,
)
from mewcode.permissions import PermissionMode
from mewcode.project_trust import ProjectTrustStore, ensure_project_trusted
from mewcode.sandbox import SandboxConfig, SandboxManager, SandboxUnavailableError
from mewcode.worktree.launch import (
    LaunchContext,
    prepare_launch_context,
    resume_launch_context,
)
from mewcode.worktree.manager import WorktreeError, WorktreeManager
from mewcode.worktree.paths import managed_worktree_root


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mewcode", description="MewCode AI coding assistant"
    )
    parser.add_argument(
        "-C",
        "--cd",
        metavar="DIR",
        help="Use DIR as the workspace root",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="Run the session in a new managed Git worktree",
    )
    parser.add_argument(
        "--worktree-base",
        default="HEAD",
        metavar="REF",
        help="Git ref used to create the managed worktree (default: HEAD)",
    )
    parser.add_argument(
        "--mode",
        choices=[m.value for m in PermissionMode],
        default=None,
        help="Permission mode for this launch (default: default)",
    )
    parser.add_argument(
        "--allow-no-sandbox", action="store_true",
        help="Allow this launch to continue if the OS sandbox is unavailable",
    )
    parser.add_argument(
        "--trust-project",
        action="store_true",
        help="Trust the selected project's executable configuration after review",
    )
    parser.add_argument(
        "-p",
        metavar="PROMPT",
        default=None,
        help="Run non-interactively: execute the prompt and print the result to stdout",
    )
    parser.add_argument(
        "--events-jsonl",
        metavar="PATH",
        default=None,
        help=(
            "With -p: write one JSON line per model call (token usage and cache "
            "hits), tool call and tool result to a new file at PATH"
        ),
    )
    parser.add_argument(
        "--internal-team-child", action="store_true", help=argparse.SUPPRESS
    )
    commands = parser.add_subparsers(dest="command")
    worktree_command = commands.add_parser(
        "worktree", help="Manage existing MewCode worktrees"
    )
    worktree_actions = worktree_command.add_subparsers(
        dest="worktree_action", required=True
    )
    worktree_actions.add_parser("list", help="List managed worktrees")
    resume = worktree_actions.add_parser("resume", help="Resume a managed worktree")
    resume.add_argument("worktree_id")
    remove = worktree_actions.add_parser("remove", help="Remove a managed worktree")
    remove.add_argument("worktree_id")
    remove.add_argument("--force", action="store_true")
    return parser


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


class _LaunchTransaction:
    def __init__(self) -> None:
        self.context: LaunchContext | None = None

    def track(self, context: LaunchContext) -> LaunchContext:
        self.context = context
        return context

    def rollback(self) -> None:
        if self.context is not None:
            _discard_failed_launch(self.context)


def main() -> None:
    transaction = _LaunchTransaction()
    try:
        _main(transaction)
    finally:
        transaction.rollback()


def _main(transaction: _LaunchTransaction) -> None:
    parser = _build_parser()
    args = parser.parse_args()
    events_jsonl: Path | None = None
    if args.events_jsonl is not None:
        if args.p is None:
            parser.error("--events-jsonl requires -p")
        # Resolve against the launch directory before -C changes cwd.
        events_jsonl = Path(args.events_jsonl).expanduser().absolute()

    child_context = None
    launch_context: LaunchContext | None = None
    selected_dir = Path(args.cd).expanduser() if args.cd else Path.cwd()
    try:
        selected_dir = selected_dir.resolve(strict=True)
        if not selected_dir.is_dir():
            raise NotADirectoryError(str(selected_dir))
        os.chdir(selected_dir)
    except OSError as e:
        parser.error(f"cannot use workspace {selected_dir}: {e}")

    if args.command == "worktree" and args.worktree_action in {"list", "remove"}:
        try:
            repository_root = prepare_launch_context_sync(selected_dir).repository_root
            manager = WorktreeManager(
                str(repository_root),
                worktree_dir=str(managed_worktree_root(repository_root)),
            )
            if args.worktree_action == "list":
                for worktree in manager.list_worktrees():
                    print(
                        f"{worktree.id}\t{worktree.logical_name}\t"
                        f"{worktree.head_commit}\t{worktree.path}"
                    )
            else:
                asyncio.run(manager.remove(args.worktree_id, force=args.force))
        except (OSError, ValueError, WorktreeError) as e:
            print(f"Worktree error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    project_root = selected_dir
    hooks = []
    config = None
    if args.internal_team_child:
        try:
            child_context = _load_internal_team_child_context(os.environ)
            worktree = Path(str(child_context["worktree"]))
            os.chdir(worktree)
            project_root = Path(str(child_context["parent_project_root"]))
            launch_context = transaction.track(
                LaunchContext(
                    repository_root=project_root.resolve(),
                    workspace_root=worktree.resolve(),
                    repository_id="",
                    managed_worktree_id=worktree.name,
                    worktree_root=worktree.resolve(),
                    source_cwd=project_root.resolve(),
                )
            )
        except (KeyError, ValueError, OSError) as e:
            print(f"Internal team child error: {e}", file=sys.stderr)
            sys.exit(2)
    else:
        try:
            source_context = asyncio.run(
                prepare_launch_context(
                    selected_dir,
                    use_worktree=False,
                )
            )
            project_root = source_context.repository_root
        except (OSError, ValueError, WorktreeError) as e:
            print(f"Worktree error: {e}", file=sys.stderr)
            sys.exit(1)

    try:
        trust_store = ProjectTrustStore()
        if args.trust_project:
            trust_store.trust(project_root)
        else:
            ensure_project_trusted(project_root, store=trust_store)
        if child_context is not None:
            config_root = Path(str(child_context["worktree"]))
            config = load_config(
                project_root=config_root,
                local_project_root=project_root,
                trust_store=trust_store,
            )
            hooks = load_project_hooks(config_root)
        elif not args.worktree and args.command != "worktree":
            config = load_config(project_root=project_root, trust_store=trust_store)
            hooks = load_project_hooks(project_root)
    except (ConfigError, UntrustedProjectError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except HookConfigError as e:
        print(f"Hook config error: {e}", file=sys.stderr)
        sys.exit(1)

    if not args.internal_team_child:
        try:
            if args.command == "worktree" and args.worktree_action == "resume":
                launch_context = transaction.track(
                    asyncio.run(
                        resume_launch_context(selected_dir, args.worktree_id)
                    )
                )
            else:
                launch_context = transaction.track(
                    asyncio.run(
                        prepare_launch_context(
                            selected_dir,
                            use_worktree=args.worktree,
                            base_ref=args.worktree_base,
                        )
                    )
                )
            os.chdir(launch_context.workspace_root)
            if launch_context.managed_worktree_id is not None:
                assert launch_context.worktree_root is not None
                config = load_config(
                    project_root=launch_context.worktree_root,
                    local_project_root=project_root,
                    trust_store=trust_store,
                )
                hooks = load_project_hooks(launch_context.worktree_root)
        except (OSError, ValueError, WorktreeError) as e:
            if launch_context is not None:
                _discard_failed_launch(launch_context)
            print(f"Worktree error: {e}", file=sys.stderr)
            sys.exit(1)
        except (ConfigError, UntrustedProjectError) as e:
            assert launch_context is not None
            _discard_failed_launch(launch_context)
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        except HookConfigError as e:
            assert launch_context is not None
            _discard_failed_launch(launch_context)
            print(f"Hook config error: {e}", file=sys.stderr)
            sys.exit(1)

    if launch_context is None:
        raise RuntimeError("launch context was not initialized")
    if config is None:
        raise RuntimeError("runtime config was not initialized")

    try:
        _configure_project_logging(Path.cwd())
    except OSError as e:
        _discard_failed_launch(launch_context)
        print(f"Error: cannot safely open project log: {e}", file=sys.stderr)
        sys.exit(1)

    mode_str = (
        child_context["permission_mode"]
        if child_context is not None
        else (args.mode if args.mode else PermissionMode.DEFAULT.value)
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
        selected.model = str(child_context["model"] or selected.model)
        config.providers = [selected]

    sandbox_config = config.sandbox
    if child_context is not None:
        sandbox_config = _team_child_sandbox_config(child_context, sandbox_config)
    try:
        sandbox_manager = SandboxManager(
            Path.cwd(), sandbox_config
        )
        sandbox_status = _initialize_sandbox(
            sandbox_manager, permission_mode,
            allow_no_sandbox=args.allow_no_sandbox and child_context is None,
            interactive=child_context is None and args.p is None and sys.stdin.isatty(),
        )
    except SandboxUnavailableError as e:
        _discard_failed_launch(launch_context)
        print(f"Sandbox error: {e}", file=sys.stderr)
        sys.exit(1)
    except BaseException:
        _discard_failed_launch(launch_context)
        raise
    if sandbox_status.warning:
        print(f"Warning: {sandbox_status.warning}", file=sys.stderr)
    try:
        from mewcode.file_worker import FileWorkerClient
        file_worker = (
            FileWorkerClient(sandbox_manager.backend)
            if sandbox_manager.file_worker_enabled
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
                project_root=(launch_context.worktree_root or project_root),
                state_store=HookStateStore(),
            )
            if hooks
            else None
        )
    except BaseException:
        _discard_failed_launch(launch_context)
        sandbox_manager.close()
        raise

    prompt = (
        str(child_context["prompt"])
        if child_context is not None
        else args.p
    )
    if prompt is not None:
        try:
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
                        launch_context=launch_context,
                        events_jsonl=events_jsonl,
                    )
                )
            except BaseException:
                _discard_failed_launch(launch_context)
                raise
        finally:
            sandbox_manager.close()
        return

    try:
        try:
            asyncio.run(_run_line_terminal(
                config,
                permission_mode,
                hook_engine,
                sandbox_manager,
                file_worker,
                launch_context=launch_context,
            ))
        except BaseException:
            _discard_failed_launch(launch_context)
            raise
    finally:
        if file_worker is not None:
            file_worker.terminate_nowait()
        sandbox_manager.close()


def _discard_failed_launch(context: LaunchContext) -> None:
    try:
        asyncio.run(context.discard_if_unclaimed())
    except (OSError, WorktreeError) as e:
        print(
            f"Warning: failed to remove incomplete worktree: {e}",
            file=sys.stderr,
        )


def prepare_launch_context_sync(selected_dir: Path) -> LaunchContext:
    return asyncio.run(prepare_launch_context(selected_dir, use_worktree=False))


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
    if environment.get("MEWCODE_INHERITED_SANDBOX") == "1":
        raise ValueError("inherited controller sandbox is no longer supported")
    network = environment.get("MEWCODE_TEAM_TOOL_NETWORK_ACCESS", "0")
    if network not in {"0", "1"}:
        raise ValueError("invalid team tool network policy")
    result["tool_network_access"] = network == "1"
    return result


def _initialize_sandbox(manager, mode, *, allow_no_sandbox=False, interactive=False):
    if allow_no_sandbox:
        manager.allow_unsandboxed()
    try:
        return manager.initialize(mode)
    except SandboxUnavailableError as exc:
        if not interactive:
            raise
        try:
            answer = input(f"系统沙箱不可用：{exc}\n本次无沙箱继续，保留权限审批？[y/N] ")
        except (EOFError, KeyboardInterrupt):
            raise exc from None
        if answer.strip().lower() not in {"y", "yes"}:
            raise
        manager.allow_unsandboxed()
        return manager.initialize(mode)


def _team_child_sandbox_config(context, config: SandboxConfig) -> SandboxConfig:
    """Prepare a required tool boundary, including a later exit from full access."""
    return replace(config, enabled=True, required=True,
                   network_access=bool(context.get("tool_network_access", config.network_access)))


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
                        working_directory=str(work_dir),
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


async def _run_line_terminal(
    config, permission_mode, hook_engine, sandbox_manager, file_worker,
    *, launch_context: LaunchContext | None = None,
) -> None:
    with ExitStack() as ownership_stack:
        await _run_line_terminal_owned(
            config, permission_mode, hook_engine, sandbox_manager, file_worker,
            launch_context=launch_context, ownership_stack=ownership_stack,
        )


async def _run_line_terminal_owned(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    file_worker,
    *,
    launch_context: LaunchContext | None = None,
    ownership_stack: ExitStack,
) -> None:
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
    from mewcode.runtime.process_tasks import ProcessTaskManager
    from mewcode.skills import SkillExecutor, SkillLoader
    from mewcode.teams.manager import TeamManager
    from mewcode.tools import create_default_registry
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.exit_plan_mode import ExitPlanModeTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.tools.load_skill import LoadSkill, LoadSkillTools
    from mewcode.tools.task_stop import TaskStopTool
    from mewcode.tools.team_create import TeamCreateTool
    from mewcode.tools.team_delete import TeamDeleteTool
    from mewcode.worktree import WorktreeManager

    task_supervisor = BackgroundTaskSupervisor()
    process_task_manager = ProcessTaskManager(sandbox_manager.executor)
    if hook_engine is not None:
        hook_engine.set_task_supervisor(task_supervisor)

    client = create_client(provider)
    await resolve_context_window(provider)
    work_dir = os.getcwd()
    source_root = (
        str(launch_context.repository_root)
        if launch_context is not None
        and launch_context.managed_worktree_id is not None
        else work_dir
    )
    source_workspace = (
        str(launch_context.source_cwd)
        if launch_context is not None
        and launch_context.managed_worktree_id is not None
        and launch_context.source_cwd is not None
        else source_root
    )
    target_control_root = (
        str(launch_context.worktree_root)
        if launch_context is not None and launch_context.worktree_root is not None
        else work_dir
    )
    checker = PermissionChecker(
        detector=DangerousCommandDetector(), sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
            project_rules_path=Path(work_dir) / ".mewcode" / "rules.yaml",
            local_rules_path=Path(source_root)
            / ".mewcode"
            / "rules.local.yaml",
        ), mode=permission_mode, shell_dialect=config.shell_dialect,
        mcp_policy=MCPToolPolicy(config.mcp_policy), sandbox_manager=sandbox_manager,
        control_roots=(source_root, target_control_root),
    )
    registry = create_default_registry(
        shell_dialect=config.shell_dialect, process_executor=sandbox_manager.executor,
        process_task_manager=process_task_manager,
        file_worker=file_worker,
    )
    # Keep the normal tool lifecycle complete in the line frontend.
    skill_loader = SkillLoader(
        work_dir, fallback_project_root=source_workspace
    )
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
    session_manager = SessionManager(
        work_dir,
        repository_root=(
            launch_context.repository_root if launch_context is not None else work_dir
        ),
        managed_worktree_id=(
            launch_context.managed_worktree_id
            if launch_context is not None
            else None
        ),
    )
    session = session_manager.create()
    ownership_stack.callback(session.close)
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
        instructions_content=load_instructions(
            work_dir, fallback_root=source_workspace
        ), hook_engine=hook_engine,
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
    wt_manager = WorktreeManager(repo_root=work_dir)
    task_manager = TaskManager(task_supervisor)
    trace_manager = TraceManager()
    loader = AgentLoader(
        work_dir,
        enable_verification=config.enable_verification_agent,
        fallback_project_root=source_workspace,
    )
    loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)
    ownership_stack.callback(team_manager.close)
    registry.register(AgentTool(agent_loader=loader, task_manager=task_manager, trace_manager=trace_manager,
                                parent_agent=agent, enable_fork=config.enable_fork, provider_config=provider,
                                provider_configs=config.providers,
                                worktree_manager=wt_manager, team_manager=team_manager))
    registry.register(TeamCreateTool(team_manager=team_manager, parent_agent=agent,
                                     teammate_mode=config.teammate_mode, is_interactive=True,
                                     enable_coordinator_mode=config.enable_coordinator_mode))
    registry.register(TeamDeleteTool(team_manager=team_manager, parent_agent=agent))
    registry.register(TaskStopTool(team_manager))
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
    command_registry.register_sync(create_tasks_command(task_manager))
    command_registry.register_sync(create_trace_command(trace_manager, agent.agent_id))
    register_skill_commands(command_registry, skill_loader, skill_executor)
    runner = LineTerminalRunner(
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
            "process_task_manager": process_task_manager,
        },
        project_path=work_dir,
        model=provider.model,
        permission_mode=permission_mode.value,
    )
    if launch_context is not None:
        launch_context.claim()
    try:
        await runner.run()
    finally:
        async def cleanup_line_runtime() -> None:
            await process_task_manager.shutdown()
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
                    await team_manager.delete_team(team_name)
                except Exception as e:
                    logging.getLogger(__name__).warning(
                        "Preserving team '%s' during shutdown: %s", team_name, e
                    )
            if boundary_sync is not None:
                await boundary_sync.close()
            if mcp_manager is not None:
                await mcp_manager.shutdown()
            if file_worker is not None:
                await file_worker.close()

        try:
            await asyncio.wait_for(cleanup_line_runtime(), timeout=15.0)
        except TimeoutError:
            logging.getLogger(__name__).error(
                "Line runtime cleanup timed out after 15 seconds"
            )
            if file_worker is not None:
                file_worker.terminate_nowait()
        finally:
            session.close()


async def _run_prompt(
    config, permission_mode, hook_engine, sandbox_manager, prompt: str,
    file_worker, task_supervisor, child_context=None,
    launch_context: LaunchContext | None = None,
    events_jsonl: Path | None = None,
) -> None:
    with ExitStack() as ownership_stack:
        await _run_prompt_owned(
            config, permission_mode, hook_engine, sandbox_manager, prompt,
            file_worker, task_supervisor, child_context, launch_context,
            ownership_stack=ownership_stack,
            events_jsonl=events_jsonl,
        )


def _open_event_log(
    path: Path, *, config, permission_mode, sandbox_manager, ownership_stack: ExitStack
):
    """Create the -p event log and close it with the run's final status."""
    from mewcode.runtime.event_log import JsonlEventWriter

    writer = JsonlEventWriter(path, permission_mode=permission_mode)
    provider = config.providers[0]
    status = sandbox_manager.status
    writer.start(
        model=str(provider.model),
        provider=str(provider.name),
        workspace=os.getcwd(),
        sandbox_backend=str(status.backend),
        sandbox_enforced=bool(status.enforced),
    )

    def _close(exc_type, exc, traceback) -> bool:
        del traceback
        if exc is None:
            writer.finish(status="ok")
        elif isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
            writer.finish(status="cancelled", error=exc_type.__name__)
        else:
            writer.finish(status="error", error=str(exc) or exc_type.__name__)
        return False

    ownership_stack.push(_close)
    return writer


async def _run_prompt_owned(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    prompt: str,
    file_worker,
    task_supervisor,
    child_context=None,
    launch_context: LaunchContext | None = None,
    *, ownership_stack: ExitStack,
    events_jsonl: Path | None = None,
) -> None:
    event_sink = None
    if events_jsonl is not None:
        event_sink = _open_event_log(
            events_jsonl,
            config=config,
            permission_mode=permission_mode,
            sandbox_manager=sandbox_manager,
            ownership_stack=ownership_stack,
        ).write_event

    from mewcode.agents.loader import AgentLoader
    from mewcode.agents.task_manager import TaskManager
    from mewcode.agents.trace import TraceManager
    from mewcode.client import create_client, resolve_context_window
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
    from mewcode.runtime.process_tasks import ProcessTaskManager
    from mewcode.teams.manager import TeamManager
    from mewcode.tools import create_default_registry
    from mewcode.tools.agent_tool import AgentTool
    from mewcode.tools.impl.tool_search import ToolSearchTool
    from mewcode.tools.task_stop import TaskStopTool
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
        else (
            str(launch_context.repository_root)
            if launch_context is not None
            and launch_context.managed_worktree_id is not None
            else work_dir
        )
    )
    source_workspace = (
        str(launch_context.source_cwd)
        if launch_context is not None
        and launch_context.managed_worktree_id is not None
        and launch_context.source_cwd is not None
        else project_root
    )
    target_control_root = (
        str(launch_context.worktree_root)
        if launch_context is not None and launch_context.worktree_root is not None
        else work_dir
    )
    mcp_policy = MCPToolPolicy(config.mcp_policy)
    checker = PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(work_dir),
        rule_engine=RuleEngine(
            project_rules_path=Path(work_dir) / ".mewcode" / "rules.yaml",
            local_rules_path=Path(project_root) / ".mewcode" / "rules.local.yaml",
        ),
        mode=permission_mode,
        mode_ceiling=permission_mode if child_context is not None else None,
        shell_dialect=config.shell_dialect,
        mcp_policy=mcp_policy,
        sandbox_manager=sandbox_manager,
        control_roots=(project_root, target_control_root),
    )

    project_instructions = load_instructions(
        work_dir, fallback_root=source_workspace
    )
    instructions = project_instructions
    process_task_manager = ProcessTaskManager(sandbox_manager.executor)
    registry = create_default_registry(
        shell_dialect=config.shell_dialect,
        process_executor=sandbox_manager.executor,
        process_task_manager=process_task_manager,
        file_worker=file_worker,
    )
    registry.register(ToolSearchTool(registry, protocol=provider.protocol))
    session_manager = SessionManager(
        work_dir,
        repository_root=(
            launch_context.repository_root
            if launch_context is not None
            else project_root
        ),
        managed_worktree_id=(
            launch_context.managed_worktree_id
            if launch_context is not None
            else None
        ),
    )
    session = session_manager.create()
    ownership_stack.callback(session.close)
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

    wt_manager = WorktreeManager(repo_root=work_dir)
    trace_manager = TraceManager()
    task_manager = TaskManager(task_supervisor)
    agent_loader = AgentLoader(
        work_dir,
        enable_verification=config.enable_verification_agent,
        fallback_project_root=source_workspace,
    )
    agent_loader.load_all()
    team_manager = TeamManager(worktree_manager=wt_manager, trace_manager=trace_manager)
    ownership_stack.callback(team_manager.close)

    runtime_max_iterations = config.max_iterations
    if child_context is not None:
        from mewcode.agents.parser import AgentDef
        from mewcode.agents.tool_filter import build_teammate_tools
        from mewcode.teams.registry import AgentNameRegistry
        from mewcode.tools.agent_tool import (
            TEAMMATE_ADDENDUM,
            compose_child_instructions,
        )

        loaded_team = team_manager.get_team(
            str(child_context["team_name"]), recover_orphans=False
        )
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
        instructions = compose_child_instructions(
            project_instructions,
            definition.system_prompt,
            TEAMMATE_ADDENDUM,
        )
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
        project_instructions_content=project_instructions,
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
            provider_configs=config.providers,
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
        registry.register(TaskStopTool(team_manager))

    if child_context is not None:
        ready = Path(str(child_context["ready_file"]))
        secure_atomic_write_text(ready, "ready\n", root=ready.parent)

    drain_notifications = _configure_agent_notifications(
        agent,
        task_manager,
        team_manager,
        consume_lead_mailbox=child_context is None,
    )
    conv = ConversationManager()
    if launch_context is not None:
        launch_context.claim()
    try:
        last_result = await agent.run_to_completion(prompt, conv, event_sink=event_sink)
    except BaseException as error:
        if child_context is not None:
            _write_team_child_event(
                team_manager,
                child_context,
                event_type="turn_failed",
                result=f"Error: {error}",
            )
        session.close()
        await process_task_manager.shutdown()
        await agent.close()
        raise
    print(last_result, flush=True)

    if child_context is not None:
        try:
            await _run_team_child_mailbox_loop(
                agent,
                conv,
                team_manager,
                child_context,
                last_result,
            )
        finally:
            session.close()
            await process_task_manager.shutdown()
            await agent.close()
        return

    if not team_manager._teams:
        session.close()
        await process_task_manager.shutdown()
        await agent.close()
        return

    for _ in range(90):
        await asyncio.sleep(2)
        running = {
            task_id: not task.done()
            for task_id, task in task_manager._async_tasks.items()
            if not getattr(
                getattr(task_manager.get(task_id), "agent", None),
                "team_name",
                "",
            )
        }
        notes = drain_notifications()
        if not notes:
            has_running = any(running.values()) or team_manager.has_running_members()
            if not has_running:
                break
            continue
        for note in notes:
            conv.add_system_reminder(note)
        last_result = await agent.run_to_completion(
            "Teammate notifications received. Process them and continue.", conv,
            event_sink=event_sink,
        )
        print(last_result, flush=True)
    session.close()
    await process_task_manager.shutdown()
    await agent.close()


async def _run_prompt_with_worker_cleanup(
    config,
    permission_mode,
    hook_engine,
    sandbox_manager,
    prompt: str,
    file_worker,
    child_context=None,
    launch_context: LaunchContext | None = None,
    events_jsonl: Path | None = None,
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
            launch_context=launch_context,
            events_jsonl=events_jsonl,
        )
    finally:
        await task_supervisor.shutdown(timeout=3.0)
        if file_worker is not None:
            await file_worker.close()


if __name__ == "__main__":
    main()
