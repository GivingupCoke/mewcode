# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Mapping
from urllib.request import Request, urlopen
from urllib.error import URLError

from mewcode.hooks.models import Action, ActionResult, HookContext
from mewcode.sandbox import (
    ProcessExecutor,
    SandboxExecutor,
    SandboxPolicy,
)
from mewcode.shell_analysis import (
    ShellDialect,
    default_shell_dialect,
    shell_argv,
    shell_environment,
)

log = logging.getLogger(__name__)


async def execute_command(
    action: Action,
    ctx: HookContext,
    *,
    process_executor: ProcessExecutor | None = None,
    sandbox_policy: SandboxPolicy | None = None,
    working_directory: str | Path = ".",
    shell_dialect: ShellDialect | str | None = None,
    environment: Mapping[str, str] | None = None,
) -> ActionResult:
    command = ctx.expand(action.command)
    dialect = ShellDialect(shell_dialect or default_shell_dialect())
    cwd = Path(working_directory).expanduser().resolve(strict=False)
    policy = sandbox_policy or SandboxPolicy.unrestricted(cwd)
    executor = process_executor or SandboxExecutor()
    child_environment = dict(environment or shell_environment(dialect))
    if policy.mode.value != "full-access":
        session_tmp = str(policy.session_tmp)
        child_environment.update(
            {"TMPDIR": session_tmp, "TMP": session_tmp, "TEMP": session_tmp}
        )
    try:
        completed = await executor.run(
            shell_argv(dialect, command),
            policy=policy,
            cwd=cwd,
            env=child_environment,
            timeout=action.timeout,
        )
        output = b"\n".join(
            part for part in (completed.stdout, completed.stderr) if part
        ).decode(errors="replace").strip()
        return ActionResult(output=output, success=completed.returncode == 0)
    except asyncio.TimeoutError:
        return ActionResult(
            output=f"Command timed out after {action.timeout}s: {command}",
            success=False,
        )
    except Exception as e:
        return ActionResult(output=f"Command execution error: {e}", success=False)


async def execute_prompt(action: Action, ctx: HookContext) -> ActionResult:
    message = ctx.expand(action.message)
    return ActionResult(output=message, success=True)


async def execute_http(action: Action, ctx: HookContext) -> ActionResult:
    url = ctx.expand(action.url)
    body = ctx.expand(action.body) if action.body else None
    method = action.method or "POST"

    headers = dict(action.headers)
    for k, v in headers.items():
        headers[k] = ctx.expand(v)
    if body and "Content-Type" not in headers:
        headers["Content-Type"] = "application/json"


    def _do_request() -> ActionResult:
        try:
            data = body.encode() if body else None
            req = Request(url, data=data, headers=headers, method=method)
            with urlopen(req, timeout=30) as resp:
                resp_body = resp.read().decode(errors="replace")[:500]
                return ActionResult(
                    output=f"HTTP {resp.status}: {resp_body}",
                    success=200 <= resp.status < 300,
                )
        except URLError as e:
            return ActionResult(output=f"HTTP error: {e}", success=False)
        except Exception as e:
            return ActionResult(output=f"HTTP error: {e}", success=False)

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _do_request)


async def execute_agent(action: Action, ctx: HookContext) -> ActionResult:
    prompt = ctx.expand(action.prompt)
    log.info("Agent executor stub called with prompt: %s", prompt[:100])
    return ActionResult(
        output="agent executor not yet implemented",
        success=True,
    )


_EXECUTOR_MAP = {
    "command": execute_command,
    "prompt": execute_prompt,
    "http": execute_http,
    "agent": execute_agent,
}


async def execute_action(
    action: Action,
    ctx: HookContext,
    *,
    process_executor: ProcessExecutor | None = None,
    sandbox_policy: SandboxPolicy | None = None,
    working_directory: str | Path = ".",
    shell_dialect: ShellDialect | str | None = None,
) -> ActionResult:
    executor = _EXECUTOR_MAP.get(action.type)
    if executor is None:
        return ActionResult(
            output=f"Unknown action type: {action.type}",
            success=False,
        )
    if action.type == "command":
        return await execute_command(
            action,
            ctx,
            process_executor=process_executor,
            sandbox_policy=sandbox_policy,
            working_directory=working_directory,
            shell_dialect=shell_dialect,
        )
    return await executor(action, ctx)
