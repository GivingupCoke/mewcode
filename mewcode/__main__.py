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
    from mewcode.commands import CommandRegistry
    from mewcode.commands.handlers import register_all_commands
    from mewcode.commands.handlers.skill_register import register_skill_commands
    from mewcode.commands.handlers.tasks import create_tasks_command
    from mewcode.commands.handlers.trace import create_trace_command
    from mewcode.line_terminal import LineTerminalRunner
    from mewcode.mcp import MCPManager
    from mewcode.permissions import MCPToolPolicy
    from mewcode.runtime.assembly import (
        build_agent_runtime,
        install_execution_boundary_sync,
    )
    from mewcode.runtime.background_tasks import BackgroundTaskSupervisor

    provider = config.providers[0]
    task_supervisor = BackgroundTaskSupervisor()
    if hook_engine is not None:
        hook_engine.set_task_supervisor(task_supervisor)
    work_dir = os.getcwd()
    runtime = await build_agent_runtime(
        config,
        permission_mode,
        hook_engine,
        sandbox_manager,
        file_worker,
        task_supervisor,
        work_dir=work_dir,
        launch_context=launch_context,
        ownership_stack=ownership_stack,
        interactive=True,
    )
    agent = runtime.agent
    session = runtime.session
    process_task_manager = runtime.process_task_manager
    task_manager = runtime.task_manager
    team_manager = runtime.team_manager

    mcp_manager = None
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
            runtime.registry, request_server_trust=request_mcp_trust
        )
        for error in errors:
            print(f"[error] MCP: {error}", flush=True)
    boundary_sync = install_execution_boundary_sync(
        agent,
        sandbox_manager,
        file_worker=file_worker,
        mcp_manager=mcp_manager,
    )
    command_registry = CommandRegistry()
    register_all_commands(command_registry)
    command_registry.register_sync(create_tasks_command(task_manager))
    command_registry.register_sync(
        create_trace_command(runtime.trace_manager, agent.agent_id)
    )
    register_skill_commands(
        command_registry, runtime.skill_loader, runtime.skill_executor
    )
    runner = LineTerminalRunner(
        agent,
        session=session,
        session_manager=runtime.session_manager,
        memory_manager=runtime.memory_manager,
        mcp_manager=mcp_manager,
        file_worker=file_worker,
        hook_engine=hook_engine,
        command_registry=command_registry,
        config={
            "skill_loader": runtime.skill_loader,
            "skill_executor": runtime.skill_executor,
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

    from mewcode.conversation import ConversationManager
    from mewcode.runtime.assembly import (
        build_agent_runtime,
        install_execution_boundary_sync,
    )

    runtime = await build_agent_runtime(
        config,
        permission_mode,
        hook_engine,
        sandbox_manager,
        file_worker,
        task_supervisor,
        work_dir=os.getcwd(),
        launch_context=launch_context,
        ownership_stack=ownership_stack,
        interactive=False,
        child_context=child_context,
    )
    agent = runtime.agent
    session = runtime.session
    task_manager = runtime.task_manager
    team_manager = runtime.team_manager
    boundary_sync = install_execution_boundary_sync(
        agent, sandbox_manager, file_worker=file_worker
    )

    async def close_runtime() -> None:
        session.close()
        await runtime.process_task_manager.shutdown()
        if boundary_sync is not None:
            await boundary_sync.close()
        await agent.close()

    if child_context is not None:
        ready = Path(str(child_context["ready_file"]))
        secure_atomic_write_text(ready, "ready\n", root=ready.parent)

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
        await close_runtime()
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
            await close_runtime()
        return

    if not team_manager._teams:
        await close_runtime()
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
        notes = runtime.drain_notifications()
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
    await close_runtime()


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
