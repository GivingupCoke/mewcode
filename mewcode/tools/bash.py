# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from mewcode.runtime.process_tasks import (
    ProcessStartOutcomeUnknownError,
    ProcessTaskManager,
)
from mewcode.runtime.cancellation import CancellationResult, CancellationStatus
from mewcode.sandbox import (
    ProcessCancellationError,
    ProcessExecutor,
    SandboxExecutor,
    SandboxPolicy,
)
from mewcode.shell_analysis import (
    ShellDialect,
    analyze_shell_command,
    default_shell_dialect,
    shell_argv,
    shell_environment,
)
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult


class Params(BaseModel):
    command: str = Field(description="Shell command to execute")
    execution_mode: Literal[
        "foreground", "managed_background", "detached_background"
    ] = Field(
        default="foreground",
        description=(
            "foreground waits until completion; managed_background remains owned "
            "by this MewCode session; detached_background is only for a user-requested "
            "independent process that survives MewCode exit"
        ),
    )
    timeout: int | None = Field(
        default=None,
        gt=0,
        description="Optional foreground deadline in seconds; omitted means no fixed deadline",
    )
    task_name: str = Field(
        default="shell task",
        description="Short display name for a managed background task",
    )


class Bash(Tool[Params]):
    name = "Bash"
    description = "Execute a shell command and return stdout and stderr."
    params_model = Params
    category = "command"

    def __init__(
        self,
        dialect: ShellDialect | str | None = None,
        *,
        process_executor: ProcessExecutor | None = None,
        process_task_manager: ProcessTaskManager | None = None,
    ) -> None:
        self.dialect = ShellDialect(dialect or default_shell_dialect())
        self.process_executor = process_executor or SandboxExecutor()
        self.process_task_manager = process_task_manager or ProcessTaskManager(
            self.process_executor
        )
        self.last_cancellation: CancellationResult | None = None

    async def execute(self, params: Params) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(
        self,
        params: Params,
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        self.last_cancellation = None
        environment = (
            context.environment_dict()
            if context is not None
            else shell_environment(self.dialect)
        )
        working_directory = Path(
            str(context.resolve_path("."))
            if context is not None and context.working_directory
            else "."
        )
        policy = (
            context.sandbox_policy
            if context is not None and context.sandbox_policy is not None
            else SandboxPolicy.unrestricted(working_directory)
        )

        try:
            if self.dialect is ShellDialect.BASH:
                analysis = analyze_shell_command(params.command, self.dialect)
                if (
                    analysis.ast is not None
                    and "background" in analysis.ast.constructs
                ):
                    return ToolResult(
                        output=(
                            "Error: shell background syntax is not allowed; "
                            "select execution_mode instead"
                        ),
                        is_error=True,
                    )
            argv = shell_argv(self.dialect, params.command)
            if params.execution_mode == "managed_background":
                record = await self.process_task_manager.start_managed(
                    argv,
                    command=params.command,
                    name=params.task_name,
                    policy=policy,
                    cwd=working_directory,
                    env=environment,
                    activity_callback=(
                        context.activity_callback if context is not None else None
                    ),
                )
                return ToolResult(
                    output=(
                        f"Managed background task started: {record.name} "
                        f"(task_id={record.id})"
                    )
                )
            if params.execution_mode == "detached_background":
                await self.process_task_manager.start_detached(
                    argv,
                    policy=policy,
                    cwd=working_directory,
                    env=environment,
                )
                return ToolResult(output="Detached background process started")

            run_kwargs = {
                "policy": policy,
                "cwd": working_directory,
                "env": environment,
                "timeout": params.timeout,
            }
            activity_callback = (
                context.activity_callback if context is not None else None
            )
            if activity_callback is not None:
                try:
                    supports_activity = (
                        "activity_callback"
                        in inspect.signature(self.process_executor.run).parameters
                    )
                except (TypeError, ValueError):
                    supports_activity = False
                if supports_activity:
                    run_kwargs["activity_callback"] = activity_callback
            completed = await self.process_executor.run(argv, **run_kwargs)
        except ProcessCancellationError as exc:
            self.last_cancellation = CancellationResult(
                (
                    CancellationStatus.CONFIRMED
                    if exc.confirmed
                    else CancellationStatus.UNKNOWN
                ),
                message=(
                    "The owned local process tree exited"
                    if exc.confirmed
                    else "The owned local process tree did not confirm exit"
                ),
            )
            raise
        except asyncio.CancelledError:
            self.last_cancellation = CancellationResult(
                CancellationStatus.UNKNOWN,
                message="Local cancellation did not report process-tree exit",
            )
            raise
        except ProcessStartOutcomeUnknownError as exc:
            return ToolResult(output=f"Error: {exc}", is_error=True)
        except TimeoutError:
            return ToolResult(
                output=f"Error: command timed out after {params.timeout}s",
                is_error=True,
            )
        except Exception as e:  # noqa: BLE001 - tool failures become ToolResult
            return ToolResult(output=f"Error executing command: {e}", is_error=True)

        parts: list[str] = []
        if completed.stdout:
            parts.append(f"STDOUT:\n{completed.stdout.decode(errors='replace')}")
        if completed.stderr:
            parts.append(f"STDERR:\n{completed.stderr.decode(errors='replace')}")
        if not parts:
            parts.append("(no output)")

        output = "\n".join(parts)
        return ToolResult(output=output, is_error=completed.returncode != 0)
