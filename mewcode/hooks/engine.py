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
    ) -> None:
        self.hooks: list[Hook] = hooks or []
        self.process_executor = process_executor
        self.sandbox_policy = sandbox_policy
        self.working_directory = working_directory
        self.shell_dialect = shell_dialect
        self.task_supervisor = task_supervisor or BackgroundTaskSupervisor()
        self._prompt_messages: list[str] = []
        self._notifications: list[HookNotification] = []


    def find_matching_hooks(self, event: str, ctx: HookContext) -> list[Hook]:
        matched: list[Hook] = []
        for hook in self.hooks:
            if hook.event != event:
                continue
            if not hook.should_run():
                continue
            if hook.condition is not None and not hook.condition.evaluate(ctx):
                continue
            matched.append(hook)
        return matched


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
