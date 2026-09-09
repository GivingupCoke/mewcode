# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mewcode.runtime.background_tasks import BackgroundTaskSupervisor, TaskKind

if TYPE_CHECKING:
    from mewcode.runtime.agent_protocol import RuntimeAgent

log = logging.getLogger(__name__)


@dataclass
class ProgressInfo:
    tool_call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    last_activity: str = ""


@dataclass
class BackgroundTask:
    id: str
    name: str
    agent: RuntimeAgent
    task: str
    status: str = "running"
    result: str = ""
    start_time: float = field(default_factory=time.monotonic)
    end_time: float | None = None
    cancel: Callable[[], bool] | None = None
    progress: ProgressInfo = field(default_factory=ProgressInfo)


class TaskManager:


    def __init__(
        self,
        task_supervisor: BackgroundTaskSupervisor | None = None,
    ) -> None:
        self._tasks: dict[str, BackgroundTask] = {}
        self._notify_queue: asyncio.Queue[str] = asyncio.Queue()
        self._async_tasks: dict[str, asyncio.Task[None]] = {}
        self.task_supervisor = task_supervisor or BackgroundTaskSupervisor()

    @staticmethod
    async def _close_agent_scope(
        agent: RuntimeAgent, status: str = "completed"
    ) -> None:
        close_agent = getattr(agent, "close", None)
        if callable(close_agent):
            try:
                close_signature = inspect.signature(close_agent)
            except (TypeError, ValueError):
                close_signature = None
            if close_signature is None or "status" in close_signature.parameters:
                try:
                    result = close_agent(status=status)
                    if inspect.isawaitable(result):
                        await result
                    return
                except Exception as exc:  # noqa: BLE001 - cleanup is best effort
                    log.warning("Could not close background Agent: %s", exc)
                    return

        close_scope = getattr(agent, "close_execution_scope", None)
        if not callable(close_scope):
            return
        try:
            try:
                signature = inspect.signature(close_scope)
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
                result = close_scope()
            else:
                result = close_scope(status=status)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            log.warning("Could not close background Agent execution scope: %s", exc)


    def launch(
        self,
        agent: RuntimeAgent,
        task: str,
        name: str = "",
        fork_conversation: Any = None,
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        bg = BackgroundTask(
            id=task_id,
            name=name or task_id,
            agent=agent,
            task=task,
        )
        self._tasks[task_id] = bg

        managed = self.task_supervisor.start(
            lambda: self._run_background(task_id, fork_conversation),
            kind=TaskKind.SUBAGENT,
            name=f"subagent:{bg.name}",
            owner=getattr(agent, "agent_id", ""),
            task_id=task_id,
        )
        async_task = managed.asyncio_task
        assert async_task is not None
        self._async_tasks[task_id] = async_task

        bg.cancel = lambda: self.task_supervisor.cancel(task_id)
        return task_id


    async def _run_background(
        self, task_id: str, fork_conversation: Any = None
    ) -> None:
        bg = self._tasks.get(task_id)
        if bg is None:
            return

        try:
            if fork_conversation is not None:
                result = await bg.agent.run_to_completion("", fork_conversation)
            else:
                result = await bg.agent.run_to_completion(bg.task)
            bg.result = result
            bg.status = "completed"

            if bg.agent.team_name and bg.agent._team_manager:
                mailbox = bg.agent._team_manager.get_mailbox(bg.agent.team_name)
                if mailbox:
                    from mewcode.teams.mailbox import create_message
                    msg = create_message(
                        from_agent=bg.name,
                        to_agent="lead",
                        content=f"[idle] {bg.name}: completed initial task",
                        summary=f"{bg.name} idle",
                    )
                    mailbox.write("lead", msg)

                    for _ in range(60):
                        await asyncio.sleep(1)
                        msgs = mailbox.consume(bg.agent.agent_id)
                        if not msgs:
                            continue
                        prompt = "\n\n".join(
                            f"[Message from {m.from_agent}] {m.content}" for m in msgs
                        )
                        result = await bg.agent.run_to_completion(prompt)
                        bg.result = result
                        msg = create_message(
                            from_agent=bg.name,
                            to_agent="lead",
                            content=f"[idle] {bg.name}: completed follow-up",
                            summary=f"{bg.name} idle",
                        )
                        mailbox.write("lead", msg)

        except asyncio.CancelledError:
            bg.status = "cancelled"
            bg.result = "Task was cancelled"
            raise
        except Exception as e:
            log.error("Background task %s failed: %s", task_id, e)
            bg.status = "failed"
            bg.result = f"Error: {e}"
            raise
        finally:
            await self._close_agent_scope(bg.agent, bg.status)
            bg.end_time = time.monotonic()
            bg.progress.input_tokens = bg.agent.total_input_tokens
            bg.progress.output_tokens = bg.agent.total_output_tokens
            self._async_tasks.pop(task_id, None)
            await self._notify_queue.put(task_id)


    def adopt_running(
        self,
        agent: RuntimeAgent,
        task_description: str,
        partial_result: str = "",
        name: str = "",
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        bg = BackgroundTask(
            id=task_id,
            name=name or task_id,
            agent=agent,
            task=task_description,
            result=partial_result,
        )
        self._tasks[task_id] = bg

        managed = self.task_supervisor.start(
            lambda: self._continue_background(task_id),
            kind=TaskKind.SUBAGENT,
            name=f"subagent:{bg.name}",
            owner=getattr(agent, "agent_id", ""),
            task_id=task_id,
        )
        async_task = managed.asyncio_task
        assert async_task is not None
        self._async_tasks[task_id] = async_task
        bg.cancel = lambda: self.task_supervisor.cancel(task_id)
        return task_id


    async def _continue_background(self, task_id: str) -> None:
        bg = self._tasks.get(task_id)
        if bg is None:
            return

        try:
            result = await bg.agent.run_to_completion(bg.task)
            bg.result = (bg.result + "\n" + result).strip() if bg.result else result
            bg.status = "completed"
        except asyncio.CancelledError:
            bg.status = "cancelled"
            raise
        except Exception as e:
            log.error("Background task %s failed: %s", task_id, e)
            bg.status = "failed"
            bg.result = f"Error: {e}"
            raise
        finally:
            await self._close_agent_scope(bg.agent, bg.status)
            bg.end_time = time.monotonic()
            bg.progress.input_tokens = bg.agent.total_input_tokens
            bg.progress.output_tokens = bg.agent.total_output_tokens
            self._async_tasks.pop(task_id, None)
            await self._notify_queue.put(task_id)

    def get(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def list_tasks(self) -> list[BackgroundTask]:
        return list(self._tasks.values())

    def cancel(self, task_id: str) -> bool:
        bg = self._tasks.get(task_id)
        if bg is None or bg.status != "running":
            return False
        return self.task_supervisor.cancel(task_id)

    async def shutdown(self, *, timeout: float = 3.0) -> list[str]:
        """Cancel and await all sub-agent tasks owned by this manager."""
        active = list(self._async_tasks.items())
        if not active:
            return []
        for task_id, _ in active:
            self.task_supervisor.cancel(task_id)
        done, pending = await asyncio.wait(
            [task for _, task in active], timeout=max(timeout, 0.0)
        )
        for task in done:
            try:
                task.result()
            except asyncio.CancelledError:
                pass
        pending_set = set(pending)
        return [task_id for task_id, task in active if task in pending_set]

    def poll_completed(self) -> list[BackgroundTask]:
        completed: list[BackgroundTask] = []
        while not self._notify_queue.empty():
            try:
                task_id = self._notify_queue.get_nowait()
                bg = self._tasks.get(task_id)
                if bg is not None:
                    completed.append(bg)
            except asyncio.QueueEmpty:
                break
        return completed
