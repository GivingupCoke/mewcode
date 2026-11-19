"""Disable executable filters on statically identified Shell Git status calls.

The filter configuration is queried before the command runs, and every
configured filter is disabled on each ``git status`` in it. A compound command
is fine as long as it is known where the status may run and which Git
configuration it reads: its other parts were authorized on their own (by the
user, an allow rule, Full Access, or the sandbox, which keeps ``.git/config``
read-only), and a plain ``git status`` never makes a command provably
read-only, so refusing them protects nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
import shlex

from mewcode.git_filters import FILTER_CONFIG_QUERY, disabled_filter_args
from mewcode.permissions.resources import _literal_powershell, analyze_inline_shell_command
from mewcode.sandbox import ProcessExecutor, SandboxPolicy
from mewcode.shell_analysis import (
    ShellAst,
    ShellCommandNode,
    ShellDialect,
    ShellRisk,
    analyze_shell_command,
)

_SEPARATELY = "Run Git status separately from commands that can change its repository or configuration"
_MAX_DIRECTORY_CHANGES = 3
# Commands that may change the directory or the Git configuration in ways the
# guard cannot follow.
_SCRIPT_COMMANDS = frozenset({"source", ".", "eval"})
_STACK_COMMANDS = frozenset({"pushd", "popd"})
# ``env`` is absent: it changes only the command it runs.
_ENVIRONMENT_COMMANDS = frozenset(
    {"export", "declare", "typeset", "readonly", "local", "unset"}
)
_GIT_ASSIGNMENT = re.compile(r"(?:^|[\s;&|(])GIT_[A-Za-z0-9_]*=")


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
    compound = len(analysis.ast.commands) > 1
    replacements: list[tuple[int, int, str]] = []
    statuses: list[tuple[ShellCommandNode, list[str], int]] = []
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
                # The nested shell's directory follows the outer command,
                # which is not tracked; keep the whole command read-only.
                if compound and analysis.risk is not ShellRisk.READ_ONLY:
                    raise ValueError(_SEPARATELY)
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
        statuses.append((node, argv, index))
    directories = [Path(cwd)]
    if statuses:
        # Still checked for a lone status: a GIT_* assignment changes the
        # configuration it reads.
        candidates = _status_directories(analysis.ast, dialect, cwd, environment)
        if compound:
            directories = candidates
        if compound and dialect is ShellDialect.POWERSHELL and analysis.risk is not ShellRisk.READ_ONLY:
            # PowerShell keeps the earlier rule; its cd forms are not tracked.
            raise ValueError(_SEPARATELY)
    for node, argv, index in statuses:
        keys: list[str] = []
        for directory in directories:
            filters = await executor.run(
                (argv[0], *argv[1:index], *FILTER_CONFIG_QUERY),
                policy=policy, cwd=directory, env=environment, timeout=10,
            )
            if filters.returncode not in {0, 1}:
                raise ValueError("Cannot inspect Git status filters; status was not executed")
            keys.append(filters.stdout.decode("utf-8"))
        # A filter defined in only one of the directories is harmless to
        # disable in the others.
        disabled = disabled_filter_args("\0".join(keys))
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


def _status_directories(
    ast: ShellAst, dialect: ShellDialect, cwd: Path, environment: Mapping[str, str],
) -> list[Path]:
    """Every directory a git status in ``ast`` may run in.

    The parsed command does not keep subshells and pipelines apart, so a
    ``cd`` may or may not apply to a later status: each directory reachable
    by applying any of the ``cd`` commands in order is included. A directory
    that does not exist yet is replaced by its nearest existing parent, where
    Git's repository discovery would start.
    """
    if dialect is not ShellDialect.BASH:
        return [Path(cwd)]
    if "function" in ast.constructs:
        raise ValueError("Run git status outside Shell functions so its directory is known")
    if "assignment" in ast.constructs and _GIT_ASSIGNMENT.search(ast.source):
        raise ValueError(
            "Run git status without setting GIT_* variables; they change which "
            "configuration it reads"
        )
    directories = [Path(cwd)]
    changes = 0
    for node in ast.commands:
        if not node.argv:
            continue
        name = node.argv[0]
        if name in _SCRIPT_COMMANDS:
            raise ValueError(f"Run git status separately from `{name}`, which can change its directory or configuration")
        if name in _STACK_COMMANDS:
            raise ValueError(f"Use `cd <directory>` instead of `{name}` before git status")
        if name in _ENVIRONMENT_COMMANDS and any(
            arg.startswith("GIT_") for arg in node.argv[1:]
        ):
            raise ValueError(
                "Run git status without setting GIT_* variables; they change which "
                "configuration it reads"
            )
        if name != "cd":
            continue
        target = _cd_target(node, environment)
        changes += 1
        if changes > _MAX_DIRECTORY_CHANGES:
            raise ValueError(f"Use at most {_MAX_DIRECTORY_CHANGES} cd commands before git status")
        for directory in list(directories):
            moved = Path(os.path.normpath(os.path.join(directory, target)))
            if moved not in directories:
                directories.append(moved)
    existing: list[Path] = []
    for directory in directories:
        nearest = _nearest_existing(directory)
        if nearest not in existing:
            existing.append(nearest)
    return existing


def _cd_target(node: ShellCommandNode, environment: Mapping[str, str]) -> str:
    arguments = node.argv[1:]
    if node.dynamic or len(arguments) != 1 or arguments[0] == "-" or arguments[0].startswith(("-", "~")):
        raise ValueError(
            f"Git status cannot tell which directory `{node.text.strip()}` enters; "
            "cd to a literal path or run git status separately"
        )
    target = arguments[0]
    if not os.path.isabs(target) and environment.get("CDPATH"):
        raise ValueError(
            "CDPATH can redirect a relative cd; cd to an absolute path before git status"
        )
    return target


def _nearest_existing(directory: Path) -> Path:
    for candidate in (directory, *directory.parents):
        if candidate.is_dir():
            return candidate
    return Path(directory.anchor)
