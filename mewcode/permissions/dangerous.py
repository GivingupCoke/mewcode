# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mewcode.shell_analysis import ShellDialect

_DANGEROUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"rm\s+-[a-z]*r[a-z]*f[a-z]*\s+/\s*$"), "递归强制删除根目录"),
    (re.compile(r"mkfs\."), "格式化磁盘"),
    (re.compile(r"dd\s+if=.*of=/dev/"), "直接写磁盘设备"),
    (re.compile(r"chmod\s+-R\s+777\s+/"), "递归修改根目录权限"),
    (re.compile(r":\(\)\{\s*:\|:&\s*\};:"), "fork bomb"),
    (re.compile(r"curl\s+.*\|\s*(ba)?sh"), "管道执行远程脚本"),
    (re.compile(r"wget\s+.*\|\s*(ba)?sh"), "管道执行远程脚本"),
    (re.compile(r">\s*/dev/sd"), "覆盖磁盘设备"),
]


# These programs do not execute another program or expose a known write option.
_SAFE_READ_ONLY_PROGRAMS = frozenset({
    "ls", "dir", "pwd", "echo", "cat", "head", "tail", "wc",
    "which", "whereis", "whoami", "uname", "cal", "uptime", "free",
    "printenv", "stat", "readlink", "realpath", "basename", "dirname", "tr",
    "grep", "egrep", "fgrep", "true", "false",
})

_POWERSHELL_READ_ONLY_PROGRAMS = frozenset({
    "get-content", "get-item", "get-childitem", "get-location", "resolve-path",
    "test-path", "select-string", "measure-object", "sort-object", "format-list",
    "format-table", "out-string", "convertto-json", "write-output", "write-host",
})

_SAFE_EXACT_COMMANDS = frozenset({
    ("hostname",),
    ("date",),
    ("node", "-v"),
    ("npm", "-v"),
    ("python", "--version"),
    ("cargo", "--version"),
    ("rustc", "--version"),
    ("java", "-version"),
    ("java", "--version"),
})

_GIT_UNSAFE_READ_OPTIONS = frozenset({"--ext-diff", "--textconv"})
_GIT_UNSAFE_READ_PREFIXES = ("--output=",)


def _contains_all(args: list[str], required: frozenset[str]) -> bool:
    return required.issubset(args)


def _has_unsafe_git_read_option(args: list[str]) -> bool:
    return any(
        arg in _GIT_UNSAFE_READ_OPTIONS
        or arg == "--output"
        or arg.startswith(_GIT_UNSAFE_READ_PREFIXES)
        for arg in args
    )


def _is_safe_git_list_command(kind: str, args: list[str]) -> bool:
    if not args:
        return True

    if kind == "branch" and args == ["--show-current"]:
        return True

    list_flags = {"--list"}
    if kind == "tag":
        list_flags.add("-l")
    if not any(flag in args for flag in list_flags):
        return False

    allowed_flags = {
        "--list", "-l", "-a", "--all", "-r", "--remotes", "-v", "-vv",
        "--ignore-case", "--omit-empty", "--no-color",
    }
    allowed_prefixes = (
        "--color=", "--format=", "--sort=", "--contains=",
        "--no-contains=", "--merged=", "--no-merged=", "--points-at=",
        "--column=", "--no-column",
    )
    for arg in args:
        if not arg.startswith("-"):
            continue  # Pattern used with --list/-l.
        if arg in allowed_flags or arg.startswith(allowed_prefixes):
            continue
        return False
    return True


def _is_safe_git(args: list[str]) -> bool:
    if not args:
        return False

    no_optional_locks = False
    if args[0] == "--no-optional-locks":
        no_optional_locks = True
        args = args[1:]
    if not args:
        return False

    subcommand, *rest = args
    if _has_unsafe_git_read_option(rest):
        return False
    if subcommand == "status":
        # status 可以刷新 index；显式禁用 optional locks 才可自动放行。
        return no_optional_locks
    if subcommand in {"diff", "log", "show", "blame"}:
        # 同时禁止外部 diff 驱动和 textconv 过滤器执行任意程序。
        return _contains_all(rest, frozenset({"--no-ext-diff", "--no-textconv"}))
    if subcommand in {"rev-parse", "ls-files"}:
        return True
    if subcommand in {"branch", "tag"}:
        return _is_safe_git_list_command(subcommand, rest)
    if subcommand == "remote":
        return rest in ([], ["-v"], ["--verbose"])
    if subcommand == "stash":
        return rest == ["list"]
    return False


def _is_safe_go(args: list[str]) -> bool:
    if not args:
        return False
    subcommand, *rest = args
    if subcommand == "version":
        return True
    if subcommand != "env":
        return False
    return not any(arg in {"-w", "-u"} or "=" in arg for arg in rest)


def is_safe_argv(tokens: list[str], dialect: ShellDialect | None = None) -> bool:
    if not tokens:
        return False

    program = tokens[0].strip("'\"").lower()
    args = tokens[1:]
    normalized = (program, *args)

    if program in _SAFE_READ_ONLY_PROGRAMS:
        return True
    selected_dialect = getattr(dialect, "value", dialect)
    if (
        selected_dialect == "powershell"
        and program in _POWERSHELL_READ_ONLY_PROGRAMS
    ):
        return True
    if normalized in _SAFE_EXACT_COMMANDS:
        return True
    if program == "git":
        return _is_safe_git(args)
    if program == "go":
        return _is_safe_go(args)
    if program == "pip":
        return bool(args) and args[0] == "list"
    return False


def is_safe_command(command: str, dialect: ShellDialect | str | None = None) -> bool:
    """兼容入口：通过选定方言的 AST 判断整个 Shell 表达式。"""
    from mewcode.shell_analysis import ShellRisk, analyze_shell_command

    return analyze_shell_command(command, dialect).risk is ShellRisk.READ_ONLY


class DangerousCommandDetector:


    def __init__(self, extra_patterns: list[tuple[str, str]] | None = None) -> None:
        self._patterns = list(_DANGEROUS_PATTERNS)
        if extra_patterns:
            for regex_str, reason in extra_patterns:
                self._patterns.append((re.compile(regex_str), reason))


    def detect(self, command: str) -> tuple[bool, str]:
        for pattern, reason in self._patterns:
            if pattern.search(command):
                return True, reason
        return False, ""
