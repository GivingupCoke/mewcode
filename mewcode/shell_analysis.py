"""Shell 方言解析、AST 摘要和只读风险分析。"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Any

import bashlex


class ShellDialect(str, Enum):
    """受支持且能保证“解析器与执行器一致”的 Shell 方言。"""

    BASH = "bash"
    POWERSHELL = "powershell"


class ShellRisk(str, Enum):
    READ_ONLY = "read_only"
    NEEDS_CONFIRMATION = "needs_confirmation"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ShellCommandNode:
    text: str
    argv: tuple[str, ...]
    dynamic: bool = False


@dataclass(frozen=True)
class ShellAst:
    """解析器原生 AST 的安全相关、无环摘要。"""

    dialect: ShellDialect
    source: str
    commands: tuple[ShellCommandNode, ...]
    redirections: tuple[str, ...] = ()
    constructs: tuple[str, ...] = ()
    environment_reads: tuple[str, ...] = ()


@dataclass(frozen=True)
class ShellAnalysis:
    risk: ShellRisk
    reasons: tuple[str, ...]
    ast: ShellAst | None
    accesses: tuple["ResourceAccess", ...] = ()
    resources_complete: bool = True


def default_shell_dialect() -> ShellDialect:
    return ShellDialect.POWERSHELL if os.name == "nt" else ShellDialect.BASH


def resolve_shell_executable(dialect: ShellDialect) -> str | None:
    if dialect is ShellDialect.BASH:
        if os.name == "nt":
            git = shutil.which("git")
            if git:
                git_bash = Path(git).parent.parent / "bin" / "bash.exe"
                if git_bash.is_file():
                    return str(git_bash)
        executable = shutil.which("bash")
        if executable and os.name == "nt":
            system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
            wsl_launcher = system_root / "System32" / "bash.exe"
            if Path(executable).resolve() == wsl_launcher.resolve():
                return None
        return executable
    return shutil.which("pwsh") or shutil.which("powershell")


def shell_argv(dialect: ShellDialect, command: str) -> tuple[str, ...]:
    executable = resolve_shell_executable(dialect)
    if executable is None:
        raise RuntimeError(f"{dialect.value} interpreter is not installed")
    if dialect is ShellDialect.BASH:
        return executable, "-c", command
    return executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command


def shell_environment(dialect: ShellDialect) -> dict[str, str]:
    """只继承 Shell 启动所需的非敏感环境，避免密钥泄露给子进程。"""
    del dialect  # Bash 和 PowerShell 使用同一条最小环境继承策略。
    allowed_names = {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
        "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
        "TEMP", "TMP", "LANG", "LC_ALL", "TERM",
    }
    return {
        key: value
        for key, value in os.environ.items()
        if key.upper() in allowed_names
    }


def _node_text(source: str, node: Any) -> str:
    start, end = node.pos
    return source[start:end]


def _walk_bash(node: Any):
    yield node
    for name in ("parts", "list", "redirects"):
        for child in getattr(node, name, ()) or ():
            yield from _walk_bash(child)
    for name in ("command", "body", "output", "heredoc"):
        child = getattr(node, name, None)
        if getattr(child, "kind", None):
            yield from _walk_bash(child)


def _parse_bash(source: str) -> ShellAst:
    roots = bashlex.parse(source)
    commands: list[ShellCommandNode] = []
    redirections: list[str] = []
    constructs: list[str] = []
    environment_reads: list[str] = []
    seen: set[int] = set()

    for root in roots:
        for node in _walk_bash(root):
            identity = id(node)
            if identity in seen:
                continue
            seen.add(identity)
            kind = node.kind
            if kind == "redirect":
                redirections.append(_node_text(source, node))
            elif kind == "parameter":
                name = str(getattr(node, "value", "")).strip()
                if name:
                    environment_reads.append(name)
            elif kind in {"assignment", "function", "if", "for", "while", "until"}:
                constructs.append(kind)
            elif kind == "operator" and getattr(node, "op", "") == "&":
                constructs.append("background")
            elif kind == "command":
                words = [part for part in node.parts if part.kind == "word"]
                dynamic = any(getattr(word, "parts", ()) for word in words)
                argv = tuple(word.word for word in words)
                commands.append(
                    ShellCommandNode(
                        text=_node_text(source, node),
                        argv=argv,
                        dynamic=dynamic or not argv,
                    )
                )

    return ShellAst(
        dialect=ShellDialect.BASH,
        source=source,
        commands=tuple(commands),
        redirections=tuple(redirections),
        constructs=tuple(constructs),
        environment_reads=tuple(dict.fromkeys(environment_reads)),
    )


_POWERSHELL_PARSER = r"""
$source = [Console]::In.ReadToEnd()
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput(
    $source, [ref]$tokens, [ref]$parseErrors
)

$commands = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst]
}, $true) | ForEach-Object {
    $name = $_.GetCommandName()
    [pscustomobject]@{
        text = $_.Extent.Text
        argv = @($_.CommandElements | ForEach-Object { $_.Extent.Text })
        dynamic = [string]::IsNullOrWhiteSpace($name)
    }
})

$redirections = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FileRedirectionAst]
}, $true) | ForEach-Object { $_.Extent.Text })

$constructs = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -or
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -or
    $node -is [System.Management.Automation.Language.ForEachStatementAst] -or
    $node -is [System.Management.Automation.Language.ForStatementAst] -or
    $node -is [System.Management.Automation.Language.WhileStatementAst] -or
    $node -is [System.Management.Automation.Language.DoWhileStatementAst] -or
    $node -is [System.Management.Automation.Language.DoUntilStatementAst] -or
    $node -is [System.Management.Automation.Language.TrapStatementAst] -or
    $node -is [System.Management.Automation.Language.VariableExpressionAst] -or
    $node -is [System.Management.Automation.Language.InvokeMemberExpressionAst] -or
    $node -is [System.Management.Automation.Language.ScriptBlockExpressionAst]
}, $true) | ForEach-Object { $_.GetType().Name })

$environmentReads = @($ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $node.VariablePath.UserPath -like 'env:*'
}, $true) | ForEach-Object { $_.VariablePath.UserPath.Substring(4) })

[pscustomobject]@{
    errors = @($parseErrors | ForEach-Object { $_.Message })
    commands = $commands
    redirections = $redirections
    constructs = $constructs
    environment_reads = $environmentReads
} | ConvertTo-Json -Depth 6 -Compress
"""


def _parse_powershell(source: str) -> ShellAst:
    executable = resolve_shell_executable(ShellDialect.POWERSHELL)
    if executable is None:
        raise RuntimeError("PowerShell parser is not installed")

    encoded = base64.b64encode(_POWERSHELL_PARSER.encode("utf-16-le")).decode("ascii")
    completed = subprocess.run(
        [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        input=source,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "native parser failed"
        raise ValueError(detail)
    payload = json.loads(completed.stdout.lstrip("\ufeff"))
    errors = payload.get("errors") or []
    if errors:
        raise ValueError("; ".join(str(error) for error in errors))

    raw_commands = payload.get("commands") or []
    commands = tuple(
        ShellCommandNode(
            text=str(item.get("text", "")),
            argv=tuple(str(part) for part in (item.get("argv") or [])),
            dynamic=bool(item.get("dynamic", False)),
        )
        for item in raw_commands
    )
    return ShellAst(
        dialect=ShellDialect.POWERSHELL,
        source=source,
        commands=commands,
        redirections=tuple(str(item) for item in (payload.get("redirections") or [])),
        constructs=tuple(str(item) for item in (payload.get("constructs") or [])),
        environment_reads=tuple(
            dict.fromkeys(str(item) for item in (payload.get("environment_reads") or []))
        ),
    )


@lru_cache(maxsize=512)
def analyze_shell_command(
    command: str,
    dialect: ShellDialect | str | None = None,
) -> ShellAnalysis:
    from mewcode.permissions.dangerous import is_safe_argv
    from mewcode.permissions.resources import (
        AccessKind,
        ResourceAccess,
        analyze_command_resources,
    )

    selected = ShellDialect(dialect or default_shell_dialect())
    source = command.strip()
    if not source:
        return ShellAnalysis(ShellRisk.UNKNOWN, ("Parse failed: empty command",), None)
    try:
        ast = _parse_bash(source) if selected is ShellDialect.BASH else _parse_powershell(source)
    except Exception as exc:
        return ShellAnalysis(ShellRisk.UNKNOWN, (f"Parse failed: {exc}",), None)

    reasons: list[str] = []
    resources_complete = True
    accesses: list[ResourceAccess] = [
        ResourceAccess(
            kind=AccessKind.ENV_READ,
            target=name,
            source_command="shell variable expansion",
        )
        for name in ast.environment_reads
    ]
    if ast.redirections:
        reasons.append("Shell redirection can read or write data")
    if ast.constructs:
        reasons.append(f"Complex shell construct: {', '.join(ast.constructs)}")
    if not ast.commands:
        reasons.append("AST contains no statically identifiable command")

    for node in ast.commands:
        if node.dynamic:
            reasons.append(f"Dynamic shell expression: {node.text}")
        elif not is_safe_argv(list(node.argv), selected):
            reasons.append(f"Command is not in the read-only policy: {node.text}")
        resource_analysis = analyze_command_resources(list(node.argv), selected)
        accesses.extend(resource_analysis.accesses)
        if not resource_analysis.complete:
            resources_complete = False
            reasons.append(
                f"Resource access is not statically identifiable: {resource_analysis.reason}"
            )

    unique_accesses = tuple(dict.fromkeys(accesses))

    if reasons:
        return ShellAnalysis(
            ShellRisk.NEEDS_CONFIRMATION,
            tuple(reasons),
            ast,
            unique_accesses,
            resources_complete,
        )
    return ShellAnalysis(
        ShellRisk.READ_ONLY, (), ast, unique_accesses, resources_complete
    )
