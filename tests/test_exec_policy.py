"""结构化 Shell exec policy：token 前缀、决策和可执行文件约束。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import mewcode.permissions.rules as rules_module
from mewcode.permissions import (
    DangerousCommandDetector,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    RuleEngine,
)
from mewcode.shell_analysis import ShellDialect
from mewcode.tools.bash import Bash


def make_checker(project: Path, rules_dir: Path) -> PermissionChecker:
    return PermissionChecker(
        detector=DangerousCommandDetector(),
        sandbox=PathSandbox(str(project)),
        rule_engine=RuleEngine(
            project_rules_path=rules_dir.parent / "permissions.yaml"
        ),
        mode=PermissionMode.DEFAULT,
        shell_dialect=ShellDialect.BASH,
    )


def write_rules(rules_dir: Path, source: str) -> Path:
    rules_dir.mkdir(parents=True, exist_ok=True)
    target = rules_dir / "policy.rules"
    target.write_text(source, encoding="utf-8")
    return target


class TestStructuredExecPolicy:
    def test_allow_prompt_and_forbidden_decisions(self, tmp_path: Path) -> None:
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            """
prefix_rule(pattern=["mew", "--version"], decision="allow")
prefix_rule(pattern=["mew", "inspect"], decision="prompt")
prefix_rule(pattern=["mew", "destroy"], decision="forbidden")
""",
        )
        checker = make_checker(tmp_path, rules_dir)

        allowed = checker.check(Bash(ShellDialect.BASH), {"command": "mew --version"})
        prompted = checker.check(Bash(ShellDialect.BASH), {"command": "mew inspect"})
        forbidden = checker.check(Bash(ShellDialect.BASH), {"command": "mew destroy"})

        assert allowed.effect == "allow"
        assert prompted.effect == "ask"
        assert forbidden.effect == "deny"

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("mew --version", "allow"),
            ('mew "--version"', "allow"),
            ("mew --version --json", "allow"),
            ("mew --version-extra", "ask"),
            ("mew --version && echo changed", "ask"),
            ("mew --version | echo changed", "ask"),
            ("mew --version > output.txt", "ask"),
            ('mew "$FLAG"', "ask"),
        ],
    )
    def test_prefix_matches_tokens_only_for_one_static_command(
        self, tmp_path: Path, command: str, expected: str
    ) -> None:
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            'prefix_rule(pattern=["mew", "--version"], decision="allow")\n',
        )

        decision = make_checker(tmp_path, rules_dir).check(
            Bash(ShellDialect.BASH), {"command": command}
        )

        assert decision.effect == expected

    def test_host_executable_restricts_resolved_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        allowed_dir = tmp_path / "approved"
        denied_dir = tmp_path / "other"
        allowed_dir.mkdir()
        denied_dir.mkdir()
        allowed_executable = allowed_dir / "mew.exe"
        denied_executable = denied_dir / "mew.exe"
        allowed_executable.write_text("placeholder", encoding="utf-8")
        denied_executable.write_text("placeholder", encoding="utf-8")
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            f"""
prefix_rule(
    pattern=["mew", "--version"],
    decision="allow",
    host_executable=host_executable("mew", paths=[{str(allowed_dir)!r}]),
)
""",
        )
        checker = make_checker(tmp_path, rules_dir)
        monkeypatch.setattr(
            rules_module,
            "shutil",
            SimpleNamespace(which=lambda _name: str(allowed_executable)),
            raising=False,
        )

        allowed = checker.check(Bash(ShellDialect.BASH), {"command": "mew --version"})

        monkeypatch.setattr(
            rules_module,
            "shutil",
            SimpleNamespace(which=lambda _name: str(denied_executable)),
            raising=False,
        )
        denied = checker.check(Bash(ShellDialect.BASH), {"command": "mew --version"})

        assert allowed.effect == "allow"
        assert denied.effect == "ask"

    def test_invalid_policy_is_ignored_without_executing_python(
        self, tmp_path: Path
    ) -> None:
        marker = tmp_path / "executed.txt"
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            (
                "prefix_rule(pattern=__import__('pathlib').Path("
                f"{str(marker)!r}).write_text('bad'), decision='allow')\n"
            ),
        )

        decision = make_checker(tmp_path, rules_dir).check(
            Bash(ShellDialect.BASH), {"command": "mew --version"}
        )

        assert decision.effect == "ask"
        assert marker.exists() is False


class TestExecPolicyCompatibility:
    def test_unknown_command_still_asks_without_policy(self, tmp_path: Path) -> None:
        checker = make_checker(tmp_path, tmp_path / ".mewcode" / "rules")

        decision = checker.check(Bash(ShellDialect.BASH), {"command": "mew --version"})

        assert decision.effect == "ask"

    def test_legacy_yaml_rule_still_works(self, tmp_path: Path) -> None:
        legacy = tmp_path / ".mewcode" / "permissions.yaml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('- rule: "Bash(mew *)"\n  effect: allow\n', encoding="utf-8")
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(project_rules_path=legacy),
            mode=PermissionMode.DEFAULT,
            shell_dialect=ShellDialect.BASH,
        )

        decision = checker.check(Bash(ShellDialect.BASH), {"command": "mew --version"})

        assert decision.effect == "allow"


class TestExecPolicyHardBoundaries:
    @pytest.mark.parametrize(
        ("command", "mode", "reason"),
        [
            ("cat ../outside.txt", PermissionMode.DEFAULT, "沙箱"),
            ("rm -rf /", PermissionMode.DEFAULT, "危险命令"),
            ("mew --version", PermissionMode.PLAN, "Plan mode"),
        ],
    )
    def test_allow_prefix_cannot_bypass_hard_boundary(
        self,
        tmp_path: Path,
        command: str,
        mode: PermissionMode,
        reason: str,
    ) -> None:
        project = tmp_path / "project"
        project.mkdir()
        tokens = command.split()
        rules_dir = project / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            f"prefix_rule(pattern={tokens!r}, decision='allow')\n",
        )
        checker = make_checker(project, rules_dir)
        checker.mode = mode

        decision = checker.check(Bash(ShellDialect.BASH), {"command": command})

        assert decision.effect == "deny"
        assert reason in decision.reason

    @pytest.mark.parametrize("mode", [PermissionMode.DONT_ASK, PermissionMode.PLAN])
    def test_prompt_rule_becomes_deny_in_noninteractive_mode(
        self, tmp_path: Path, mode: PermissionMode
    ) -> None:
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            'prefix_rule(pattern=["mew", "inspect"], decision="prompt")\n',
        )
        checker = make_checker(tmp_path, rules_dir)
        checker.mode = mode

        decision = checker.check(Bash(ShellDialect.BASH), {"command": "mew inspect"})

        assert decision.effect == "deny"
