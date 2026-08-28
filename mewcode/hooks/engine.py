# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass
from pathlib import Path

from mewcode.hooks.executors import execute_action
from mewcode.hooks.models import ActionResult, Hook, HookContext, ToolRejectedError
from mewcode.hooks.loader import hook_fingerprint, project_fingerprint
from mewcode.hooks.state import HookStateStore
from mewcode.permissions import PermissionMode
from mewcode.sandbox import ProcessExecutor, SandboxPolicy
from mewcode.runtime.background_tasks import BackgroundTaskSupervisor, TaskKind
from mewcode.shell_analysis import ShellDialect

log = logging.getLogger(__name__)


@dataclass
class HookNotification:
    hook_id: str
    event: str
    output: str
    success: bool


class HookEngine:
    def __init__(
        self,
        hooks: list[Hook] | None = None,
        *,
        process_executor: ProcessExecutor | None = None,
        sandbox_policy: SandboxPolicy | None = None,
        working_directory: str | Path = ".",
        shell_dialect: ShellDialect | str | None = None,
        task_supervisor: BackgroundTaskSupervisor | None = None,
        authorization_required: bool = False,
        project_root: str | Path | None = None,
        state_store: HookStateStore | None = None,
    ) -> None:
        self.hooks: list[Hook] = hooks or []
        self.process_executor = process_executor
        self.sandbox_policy = sandbox_policy
        self.working_directory = working_directory
        self.shell_dialect = shell_dialect
        self.task_supervisor = task_supervisor or BackgroundTaskSupervisor()
        self._prompt_messages: list[str] = []
        self._notifications: list[HookNotification] = []
        self.permission_mode = PermissionMode.DEFAULT
        self.authorization_required = (
            authorization_required or project_root is not None or state_store is not None
        )
        self.project_root = (
            Path(project_root).expanduser().resolve(strict=False)
            if project_root is not None
            else None
        )
        self.state_store = state_store
        self._session_allowed: set[str] = set()
        self._session_denied: set[str] = set()


    def find_matching_hooks(self, event: str, ctx: HookContext) -> list[Hook]:
        matched: list[Hook] = []
        for hook in self.hooks:
            if hook.event != event:
                continue
            if not self._is_authorized(hook):
                continue
            if not hook.should_run():
                continue
            if hook.condition is not None and not hook.condition.evaluate(ctx):
                continue
            matched.append(hook)
        return matched

    def _is_authorized(self, hook: Hook) -> bool:
        if not self.authorization_required:
            return True
        if self.permission_mode is PermissionMode.BYPASS:
            return True
        if hook.id in self._session_denied:
            return False
        if self.permission_mode is not PermissionMode.DONT_ASK and hook.id in self._session_allowed:
            return True
        if self.project_root is None or self.state_store is None:
            return False
        return self.state_store.is_allowed(
            project_fingerprint(self.project_root),
            hook.id,
            hook_fingerprint(hook),
        )

    def pending_authorizations(self) -> list[Hook]:
        """Return configured Hooks that still need a session decision."""
        if not self.authorization_required or self.permission_mode is PermissionMode.BYPASS:
            return []
        return [
            hook
            for hook in self.hooks
            if hook.id not in self._session_denied and not self._is_authorized(hook)
        ]

    def allow_for_session(self, hook_id: str) -> None:
        self._session_denied.discard(hook_id)
        self._session_allowed.add(hook_id)

    def deny_for_session(self, hook_id: str) -> None:
        self._session_allowed.discard(hook_id)
        self._session_denied.add(hook_id)

    def persist_allow(self, hook: Hook) -> bool:
        if self.project_root is None or self.state_store is None:
            return False
        return self.state_store.allow_always(
            project_fingerprint(self.project_root),
            hook.id,
            hook_fingerprint(hook),
        )

    def set_permission_mode(self, mode: PermissionMode | str) -> None:
        # BYPASS is evaluated directly and never populates the session grant
        # set, so returning to a normal mode cannot leak its authorization.
        self.permission_mode = PermissionMode(mode)

    def set_project_root(self, project_root: str | Path) -> None:
        resolved = Path(project_root).expanduser().resolve(strict=False)
        if self.project_root != resolved:
            self._session_allowed.clear()
            self._session_denied.clear()
        self.project_root = resolved

    def replace_hooks(
        self,
        hooks: list[Hook],
        *,
        project_root: str | Path | None = None,
    ) -> None:
        """Atomically replace project hooks and discard old session decisions."""

        resolved = (
            Path(project_root).expanduser().resolve(strict=False)
            if project_root is not None
            else self.project_root
        )
        self.hooks = list(hooks)
        self.project_root = resolved
        self._session_allowed.clear()
        self._session_denied.clear()


    async def run_hooks(
        self,
        event: str,
        ctx: HookContext,
        *,
        force_sync: bool = False,
    ) -> None:
        matched = self.find_matching_hooks(event, ctx)
        for hook in matched:
            hook.mark_executed()
            if hook.async_exec and not force_sync:
                context_snapshot = copy.deepcopy(ctx)
                self.task_supervisor.start(
                    lambda h=hook, c=context_snapshot: self._run_async(h, c),
                    kind=TaskKind.HOOK,
                    name=f"hook:{event}:{hook.id}",
                    owner=hook.id,
                    key=f"hook:{event}:{hook.id}",
                )
            else:
                await self._run_single(hook, ctx)

    async def _run_async(self, hook: Hook, ctx: HookContext) -> None:
        # 先让出一次事件循环，避免调用方结束/取消时卡在子进程创建竞态中。
        await asyncio.sleep(0)
        await self._run_single(hook, ctx)


    async def _run_single(self, hook: Hook, ctx: HookContext) -> None:
        try:
            result = await self._execute_action(hook, ctx)
            if hook.action.type == "prompt" and result.success:
                self._prompt_messages.append(result.output)
            self._notifications.append(
                HookNotification(
                    hook_id=hook.id,
                    event=hook.event,
                    output=result.output,
                    success=result.success,
                )
            )
            if not result.success:
                log.warning(
                    "Hook '%s' action failed: %s", hook.id, result.output
                )
        except Exception as e:
            log.warning("Hook '%s' execution error: %s", hook.id, e)
            self._notifications.append(
                HookNotification(
                    hook_id=hook.id,
                    event=hook.event,
                    output=str(e),
                    success=False,
                )
            )


    async def run_pre_tool_hooks(
        self, ctx: HookContext
    ) -> ToolRejectedError | None:
        matched = self.find_matching_hooks("pre_tool_use", ctx)
        for hook in matched:
            hook.mark_executed()
            try:
                result = await self._execute_action(hook, ctx)
                self._notifications.append(
                    HookNotification(
                        hook_id=hook.id,
                        event="pre_tool_use",
                        output=result.output,
                        success=result.success,
                    )
                )
                if hook.reject or not result.success:
                    return ToolRejectedError(
                        tool=ctx.tool_name,
                        reason=result.output,
                        hook_id=hook.id,
                    )
            except Exception as e:
                log.warning("Hook '%s' execution error: %s", hook.id, e)
                self._notifications.append(
                    HookNotification(
                        hook_id=hook.id,
                        event="pre_tool_use",
                        output=str(e),
                        success=False,
                    )
                )
                return ToolRejectedError(
                    tool=ctx.tool_name,
                    reason=f"pre_tool_use Hook '{hook.id}' failed: {e}",
                    hook_id=hook.id,
                )
        return None

    async def _execute_action(self, hook: Hook, ctx: HookContext) -> ActionResult:
        return await execute_action(
            hook.action,
            ctx,
            process_executor=self.process_executor,
            sandbox_policy=self.sandbox_policy,
            working_directory=self.working_directory,
            shell_dialect=self.shell_dialect,
        )

    def get_prompt_messages(self) -> list[str]:
        messages = list(self._prompt_messages)
        self._prompt_messages.clear()
        return messages


    def drain_notifications(self) -> list[HookNotification]:
        notifications = list(self._notifications)
        self._notifications.clear()
        return notifications

    def set_execution_boundary(
        self,
        *,
        working_directory: str | Path,
        sandbox_policy: SandboxPolicy | None,
    ) -> None:
        self.working_directory = working_directory
        self.sandbox_policy = sandbox_policy

    def set_task_supervisor(
        self, task_supervisor: BackgroundTaskSupervisor
    ) -> None:
        self.task_supervisor = task_supervisor
