"""Disable executable filters on statically identified Shell Git status calls."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import shlex

from mewcode.git_filters import FILTER_CONFIG_QUERY, disabled_filter_args
from mewcode.permissions.resources import _literal_powershell, analyze_inline_shell_command
from mewcode.sandbox import ProcessExecutor, SandboxPolicy
from mewcode.shell_analysis import ShellDialect, ShellRisk, analyze_shell_command


def _status_index(argv: list[str]) -> int | None:
    index = 1
    value_options = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
    while index < len(argv):
        arg = argv[index]
        if arg in value_options:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return index if arg == "status" else None
    return None


def _shell_arguments(argv: list[str], dialect: ShellDialect) -> str:
    if dialect is ShellDialect.BASH:
        return shlex.join(argv)
    return " ".join("'" + value.replace("'", "''") + "'" for value in argv)


async def guard_git_status(
    command: str, *, dialect: ShellDialect, executor: ProcessExecutor,
    policy: SandboxPolicy, cwd: Path, environment: Mapping[str, str],
    _depth: int = 0,
) -> str:
    analysis = analyze_shell_command(command, dialect, environment=environment)
    if analysis.ast is None:
        return command  # The permission checker owns parse-failure rejection.
    offset = len(command) - len(command.lstrip())
    replacements: list[tuple[int, int, str]] = []
    for node in analysis.ast.commands:
        argv = list(node.argv)
        inline = analyze_inline_shell_command(
            argv, powershell_literals=dialect is ShellDialect.POWERSHELL,
        )
        if inline is not None and inline.source is not None and not node.dynamic:
            if _depth >= 4:
                raise ValueError("Nested Shell command exceeds the Git status guard limit")
            guarded = await guard_git_status(
                inline.source, dialect=ShellDialect.BASH, executor=executor,
                policy=policy, cwd=cwd, environment=environment, _depth=_depth + 1,
            )
            if guarded != inline.source:
                if len(analysis.ast.commands) > 1 and analysis.risk is not ShellRisk.READ_ONLY:
                    raise ValueError("Run Git status separately from commands that can change its repository or configuration")
                if dialect is ShellDialect.POWERSHELL:
                    literals = [_literal_powershell(value) for value in argv]
                    if any(value is None for value in literals):
                        raise ValueError("Nested Git status requires static Shell arguments")
                    argv = [value for value in literals if value is not None]
                for index, value in enumerate(argv):
                    if value == inline.source:
                        if index >= len(node.argument_spans):
                            raise ValueError("Cannot locate nested Git status arguments")
                        start, end = node.argument_spans[index]
                        replacements.append((offset + start, offset + end, _shell_arguments([guarded], dialect)))
                        break
            continue
        if not argv or Path(argv[0].strip("'\"")).name.lower() not in {"git", "git.exe"}:
            continue
        if dialect is ShellDialect.POWERSHELL:
            literals = [_literal_powershell(value) for value in argv]
            if any(value is None for value in literals):
                if "status" in argv:
                    raise ValueError("Git status requires static arguments to disable filters")
                continue
            argv = [value for value in literals if value is not None]
        index = _status_index(argv)
        if index is None:
            continue
        if node.dynamic or node.end <= node.start or analysis.ast.source[node.start:node.end] != node.text:
            raise ValueError("Git status requires a static command to disable filters")
        if len(analysis.ast.commands) > 1 and analysis.risk is not ShellRisk.READ_ONLY:
            raise ValueError("Run Git status separately from commands that can change its repository or configuration")
        filters = await executor.run(
            (argv[0], *argv[1:index], *FILTER_CONFIG_QUERY),
            policy=policy, cwd=cwd, env=environment, timeout=10,
        )
        if filters.returncode not in {0, 1}:
            raise ValueError("Cannot inspect Git status filters; status was not executed")
        disabled = disabled_filter_args(filters.stdout.decode("utf-8"))
        # Append after caller -c options so they cannot re-enable a filter.
        # Also suppress fsmonitor on status calls requiring explicit approval.
        if index >= len(node.argument_spans):
            raise ValueError("Cannot locate Git status arguments")
        # Insert options at the actual argument span, retaining redirections,
        # quoting, pathspec expansion and all other user-written Shell syntax.
        start = offset + node.argument_spans[index][0]
        overrides = _shell_arguments(["-c", "core.fsmonitor=false", *disabled], dialect)
        replacements.append((start, start, overrides + " "))
    for start, end, replacement in sorted(replacements, reverse=True):
        command = command[:start] + replacement + command[end:]
    return command
