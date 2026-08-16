# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import asyncio

from pydantic import BaseModel, Field

from mewcode.shell_analysis import (
    ShellDialect,
    default_shell_dialect,
    shell_argv,
    shell_environment,
)
from mewcode.tools.base import Tool, ToolExecutionContext, ToolResult

MAX_TIMEOUT = 600


class Params(BaseModel):
    command: str = Field(description="Shell command to execute")
    timeout: int = Field(default=120, description="Timeout in seconds (max 600)")


class Bash(Tool):
    name = "Bash"
    description = "Execute a shell command and return stdout and stderr."
    params_model = Params
    category = "command"

    def __init__(self, dialect: ShellDialect | str | None = None) -> None:
        self.dialect = ShellDialect(dialect or default_shell_dialect())

    async def execute(self, params: Params) -> ToolResult:
        return await self.execute_authorized(params)

    async def execute_authorized(
        self,
        params: Params,
        context: ToolExecutionContext | None = None,
    ) -> ToolResult:
        timeout = min(params.timeout, MAX_TIMEOUT)
        environment = (
            context.environment_dict()
            if context is not None
            else shell_environment(self.dialect)
        )

        try:
            argv = shell_argv(self.dialect, params.command)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return ToolResult(output=f"Error: command timed out after {timeout}s", is_error=True)
        except Exception as e:
            return ToolResult(output=f"Error executing command: {e}", is_error=True)

        parts: list[str] = []
        if stdout:
            parts.append(f"STDOUT:\n{stdout.decode(errors='replace')}")
        if stderr:
            parts.append(f"STDERR:\n{stderr.decode(errors='replace')}")
        if not parts:
            parts.append("(no output)")

        output = "\n".join(parts)
        return ToolResult(output=output, is_error=proc.returncode != 0)
