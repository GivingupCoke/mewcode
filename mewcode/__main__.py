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

    from mewcode.app import MewCodeApp
    from mewcode.driver import NoAltScreenDriver

    app = MewCodeApp(
        providers=config.providers,
        permission_mode=permission_mode,
        shell_dialect=config.shell_dialect,
        mcp_servers=config.mcp_servers,
        mcp_policy_config=config.mcp_policy,
        hook_engine=hook_engine,
        enable_fork=config.enable_fork,
        enable_verification_agent=config.enable_verification_agent,
        worktree_config=config.worktree,
        teammate_mode=config.teammate_mode,
        enable_coordinator_mode=config.enable_coordinator_mode,
        driver_class=NoAltScreenDriver,
        sandbox_manager=sandbox_manager,
        file_worker=file_worker,
    )
    try:
        app.run()
    finally:
        if file_worker is not None:
            file_worker.terminate_nowait()
        sandbox_manager.close()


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
