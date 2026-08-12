"""资源级权限：文件路径、敏感文件、环境变量和模式上限。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from mewcode.permissions import (
    DangerousCommandDetector,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    RuleEngine,
)
from mewcode.shell_analysis import ShellDialect, analyze_shell_command, shell_environment
from mewcode.tools.bash import Bash
from mewcode.tools.glob import Glob
from mewcode.tools.grep import Grep
from mewcode.tools.read_file import ReadFile


def make_checker(
    project: Path,
    *,
    dialect: ShellDialect = ShellDialect.BASH,
    mode: PermissionMode = PermissionMode.DEFAULT,
    rule_engine: RuleEngine | None = None,
) -> PermissionChecker:
    return PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(str(project)),
        rule_engine=rule_engine or RuleEngine(),
        mode=mode,
        shell_dialect=dialect,
    )


class TestDedicatedToolPaths:
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            (Glob(), {"pattern": "*.txt", "path": "../outside"}),
            (Grep(), {"pattern": "secret", "path": "../outside", "include": "*.txt"}),
        ],
    )
    def test_search_tools_check_path_not_pattern(
        self, tmp_path: Path, tool: object, arguments: dict[str, str]
    ) -> None:
        project = tmp_path / "project"
        project.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()

        decision = make_checker(project).check(tool, arguments)  # type: ignore[arg-type]

        assert decision.effect == "deny"
        assert "沙箱" in decision.reason

    def test_system_temp_is_not_implicitly_allowed(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        unrelated_temp_file = tmp_path / "another-app" / "secret.txt"

        allowed, _ = PathSandbox(str(project)).check(str(unrelated_temp_file))

        assert allowed is False

    def test_explicit_session_temp_is_allowed(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        session_temp = tmp_path / "mewcode-session"
        session_temp.mkdir()

        allowed, _ = PathSandbox(
            str(project), extra_allowed=[str(session_temp)]
        ).check(str(session_temp / "tool-output.txt"))

        assert allowed is True

    def test_sensitive_project_file_requires_confirmation(self, tmp_path: Path) -> None:
        sensitive = tmp_path / ".env"
        sensitive.write_text("TOKEN=secret", encoding="utf-8")

        decision = make_checker(tmp_path).check(
            ReadFile(), {"file_path": str(sensitive)}
        )

        assert decision.effect == "ask"
        assert "敏感" in decision.reason


class TestShellResourceAuthorization:
    def test_bash_can_read_static_project_file(self, tmp_path: Path) -> None:
        (tmp_path / "README.md").write_text("hello", encoding="utf-8")

        decision = make_checker(tmp_path).check(
            Bash(ShellDialect.BASH), {"command": "cat README.md"}
        )

        assert decision.effect == "allow"

    def test_bash_cannot_read_outside_project(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret", encoding="utf-8")

        decision = make_checker(project).check(
            Bash(ShellDialect.BASH),
            {"command": "cat ../outside/secret.txt"},
        )

        assert decision.effect == "deny"
        assert "沙箱" in decision.reason

    def test_explicit_rule_cannot_override_shell_path_sandbox(
        self, tmp_path: Path
    ) -> None:
        project = tmp_path / "project"
        project.mkdir()
        rules = tmp_path / "rules.yaml"
        rules.write_text(
            '- rule: "Bash(cat *)"\n  effect: allow\n', encoding="utf-8"
        )
        checker = make_checker(
            project,
            rule_engine=RuleEngine(project_rules_path=rules),
        )

        decision = checker.check(
            Bash(ShellDialect.BASH),
            {"command": "cat ../outside/secret.txt"},
        )

        assert decision.effect == "deny"

    def test_sensitive_project_file_via_shell_requires_confirmation(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")

        decision = make_checker(tmp_path).check(
            Bash(ShellDialect.BASH), {"command": "cat .env"}
        )

        assert decision.effect == "ask"
        assert "敏感" in decision.reason

    @pytest.mark.skipif(
        not (__import__("shutil").which("pwsh") or __import__("shutil").which("powershell")),
        reason="PowerShell parser is not installed",
    )
    def test_powershell_static_file_uses_same_sandbox(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()

        decision = make_checker(
            project, dialect=ShellDialect.POWERSHELL
        ).check(
            Bash(ShellDialect.POWERSHELL),
            {"command": "Get-Content '../outside/secret.txt'"},
        )

        assert decision.effect == "deny"
        assert "沙箱" in decision.reason

    def test_analysis_reports_file_access(self) -> None:
        analysis = analyze_shell_command("cat README.md", ShellDialect.BASH)

        assert [(access.kind.value, access.target) for access in analysis.accesses] == [
            ("file_read", "README.md")
        ]


class TestEnvironmentAuthorization:
    @pytest.mark.parametrize(
        "command",
        [
            "printenv OPENAI_API_KEY",
            "echo $ANTHROPIC_API_KEY",
        ],
    )
    def test_bash_sensitive_environment_reads_are_denied(
        self, tmp_path: Path, command: str
    ) -> None:
        decision = make_checker(tmp_path).check(
            Bash(ShellDialect.BASH), {"command": command}
        )

        assert decision.effect == "deny"
        assert "环境变量" in decision.reason

    @pytest.mark.skipif(
        not (__import__("shutil").which("pwsh") or __import__("shutil").which("powershell")),
        reason="PowerShell parser is not installed",
    )
    @pytest.mark.parametrize(
        "command",
        [
            "Get-Item env:OPENAI_API_KEY",
            "Write-Output $env:ANTHROPIC_API_KEY",
        ],
    )
    def test_powershell_sensitive_environment_reads_are_denied(
        self, tmp_path: Path, command: str
    ) -> None:
        decision = make_checker(
            tmp_path, dialect=ShellDialect.POWERSHELL
        ).check(Bash(ShellDialect.POWERSHELL), {"command": command})

        assert decision.effect == "deny"
        assert "环境变量" in decision.reason

    def test_shell_child_environment_excludes_host_secrets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
        monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")

        environment = shell_environment(ShellDialect.BASH)

        assert "OPENAI_API_KEY" not in environment
        assert "GITHUB_TOKEN" not in environment
        if "PATH" in os.environ:
            assert environment["PATH"] == os.environ["PATH"]


class TestPermissionModeUpperBounds:
    def test_custom_mode_does_not_auto_allow_safe_shell(self, tmp_path: Path) -> None:
        decision = make_checker(tmp_path, mode=PermissionMode.CUSTOM).check(
            Bash(ShellDialect.BASH), {"command": "pwd"}
        )

        assert decision.effect == "ask"

    def test_plan_mode_denies_shell_even_when_read_only(self, tmp_path: Path) -> None:
        decision = make_checker(tmp_path, mode=PermissionMode.PLAN).check(
            Bash(ShellDialect.BASH), {"command": "pwd"}
        )

        assert decision.effect == "deny"


class TestHardenedGitReadOnlyPolicy:
    @pytest.mark.parametrize(
        "command",
        [
            "git status",
            "git diff --stat",
            "git log -1",
        ],
    )
    def test_git_commands_with_implicit_side_effects_are_not_auto_allowed(
        self, tmp_path: Path, command: str
    ) -> None:
        decision = make_checker(tmp_path).check(
            Bash(ShellDialect.BASH), {"command": command}
        )

        assert decision.effect == "ask"

    @pytest.mark.parametrize(
        "command",
        [
            "git --no-optional-locks status --short",
            "git diff --no-ext-diff --no-textconv --stat",
            "git log --no-ext-diff --no-textconv -1",
        ],
    )
    def test_explicitly_hardened_git_queries_can_be_auto_allowed(
        self, tmp_path: Path, command: str
    ) -> None:
        decision = make_checker(tmp_path).check(
            Bash(ShellDialect.BASH), {"command": command}
        )

        assert decision.effect == "allow"

