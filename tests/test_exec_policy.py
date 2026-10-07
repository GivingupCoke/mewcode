"""结构化 Shell exec policy：token 前缀、决策和可执行文件约束。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import mewcode.permissions.rules as rules_module
from mewcode.permissions import (
    DangerousCommandDetector,
    HostExecutable,
    PathSandbox,
    PermissionChecker,
    PermissionMode,
    PrefixRule,
    RuleEngine,
    build_shell_prefix_rule,
    parse_exec_policy,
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

    @pytest.mark.parametrize(
        "command",
        [
            "bash -c 'mew --version > output.txt'",
            "bash -c 'mew --version && echo changed'",
            "bash -c 'mew --version | tee output.txt'",
        ],
    )
    def test_prefix_allow_rejects_complex_inline_shell(
        self, tmp_path: Path, command: str
    ) -> None:
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            'prefix_rule(pattern=["bash"], decision="allow")\n',
        )

        decision = make_checker(tmp_path, rules_dir).check(
            Bash(ShellDialect.BASH), {"command": command}
        )

        assert decision.effect == "ask"

    @pytest.mark.parametrize(
        ("decision_name", "expected"),
        [("prompt", "ask"), ("forbidden", "deny")],
    )
    def test_prefix_prompt_and_forbidden_keep_top_level_matching(
        self, tmp_path: Path, decision_name: str, expected: str
    ) -> None:
        rules_dir = tmp_path / ".mewcode" / "rules"
        write_rules(
            rules_dir,
            f'prefix_rule(pattern=["bash"], decision="{decision_name}")\n',
        )

        decision = make_checker(tmp_path, rules_dir).check(
            Bash(ShellDialect.BASH),
            {"command": "bash -c 'mew --version > output.txt'"},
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

    def test_invalid_policy_fails_closed_without_executing_python(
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

        assert decision.effect == "deny"
        assert marker.exists() is False

    @pytest.mark.parametrize(
        "source",
        [
            "assignment = 1",
            "other_rule()",
            "prefix_rule(['mew'], decision='allow')",
            "prefix_rule(pattern=['mew'])",
            "prefix_rule(pattern=['mew'], decision='sometimes')",
            "prefix_rule(pattern=[], decision='allow')",
            "prefix_rule(pattern=[1], decision='allow')",
            "prefix_rule(pattern=make_pattern(), decision='allow')",
            "prefix_rule(pattern=['mew'], decision='allow', extra=True)",
            "prefix_rule(pattern=['mew'], decision='allow', **{})",
            ("prefix_rule(pattern=['mew'], decision='allow', host_executable='mew')"),
            (
                "prefix_rule(pattern=['mew'], decision='allow', "
                "host_executable=other('mew', paths=['/bin']))"
            ),
            (
                "prefix_rule(pattern=['mew'], decision='allow', "
                "host_executable=host_executable())"
            ),
            (
                "prefix_rule(pattern=['mew'], decision='allow', "
                "host_executable=host_executable('mew', name='mew', "
                "paths=['/bin']))"
            ),
            (
                "prefix_rule(pattern=['mew'], decision='allow', "
                "host_executable=host_executable('mew', paths=['relative']))"
            ),
        ],
    )
    def test_invalid_dsl_shapes_are_rejected(self, source: str) -> None:
        with pytest.raises(ValueError):
            parse_exec_policy(source)

    def test_complex_command_cannot_be_persisted_as_prefix(self) -> None:
        rule = build_shell_prefix_rule(
            "mew --version && echo changed", ShellDialect.BASH
        )

        assert rule is None

    @pytest.mark.parametrize(
        "command",
        [
            "bash -c 'mew --version > output.txt'",
            "bash -c 'mew --version && echo changed'",
            "bash -c 'mew --version | tee output.txt'",
        ],
    )
    def test_complex_inline_shell_cannot_be_persisted_as_prefix(
        self, command: str
    ) -> None:
        assert build_shell_prefix_rule(command, ShellDialect.BASH) is None

    def test_static_inline_shell_can_be_persisted_as_prefix(self) -> None:
        rule = build_shell_prefix_rule(
            "bash -c 'mew --version'", ShellDialect.BASH
        )

        assert rule == PrefixRule(
            ("bash", "-c", "mew --version"), "allow"
        )

    def test_host_executable_accepts_exact_file_and_rejects_missing_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executable = tmp_path / "mew.exe"
        executable.write_text("placeholder", encoding="utf-8")
        constraint = HostExecutable("mew", (str(executable),))
        monkeypatch.setattr(
            rules_module,
            "shutil",
            SimpleNamespace(which=lambda _name: None),
        )

        assert constraint.matches(str(executable)) is True
        assert constraint.matches("other") is False
        assert constraint.matches("mew") is False

    def test_local_prefix_rule_is_deduplicated_and_cleared(
        self, tmp_path: Path
    ) -> None:
        local_yaml = tmp_path / ".mewcode" / "permissions.local.yaml"
        engine = RuleEngine(local_rules_path=local_yaml)
        rule = PrefixRule(("mew", "--version"), "allow")

        assert engine.append_local_prefix_rule(rule) is True
        assert engine.append_local_prefix_rule(rule) is True
        auto_rules = tmp_path / ".mewcode" / "rules" / "auto.rules"
        assert auto_rules.read_text(encoding="utf-8").count("prefix_rule(") == 1
        assert engine.clear_local_rules() is True
        assert auto_rules.read_text(encoding="utf-8") == ""

    def test_malformed_auto_rule_is_not_overwritten(self, tmp_path: Path) -> None:
        local_yaml = tmp_path / ".mewcode" / "permissions.local.yaml"
        auto_rules = tmp_path / ".mewcode" / "rules" / "auto.rules"
        auto_rules.parent.mkdir(parents=True)
        auto_rules.write_text("not valid policy", encoding="utf-8")
        engine = RuleEngine(local_rules_path=local_yaml)

        appended = engine.append_local_prefix_rule(
            PrefixRule(("mew", "--version"), "allow")
        )

        assert appended is False
        assert auto_rules.read_text(encoding="utf-8") == "not valid policy"

    def test_engine_without_local_path_cannot_persist_prefix(self) -> None:
        assert (
            RuleEngine().append_local_prefix_rule(PrefixRule(("mew",), "allow"))
            is False
        )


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

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("mew --version > output.txt", "ask"),
            ("mew --version && echo changed", "ask"),
        ],
    )
    def test_legacy_yaml_allow_does_not_authorize_complex_shell(
        self, tmp_path: Path, command: str, expected: str
    ) -> None:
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

        decision = checker.check(Bash(ShellDialect.BASH), {"command": command})

        assert decision.effect == expected

    def test_legacy_yaml_deny_still_matches_complex_shell_text(
        self, tmp_path: Path
    ) -> None:
        legacy = tmp_path / ".mewcode" / "permissions.yaml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('- rule: "Bash(mew *)"\n  effect: deny\n', encoding="utf-8")
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(project_rules_path=legacy),
            mode=PermissionMode.DEFAULT,
            shell_dialect=ShellDialect.BASH,
        )

        decision = checker.check(
            Bash(ShellDialect.BASH), {"command": "mew --version > output.txt"}
        )

        assert decision.effect == "deny"

    @pytest.mark.parametrize(
        "command",
        [
            "bash -c 'mew --version > output.txt'",
            "bash -c 'mew --version && echo changed'",
            "bash -c 'mew --version | tee output.txt'",
        ],
    )
    def test_legacy_yaml_allow_does_not_authorize_complex_inline_shell(
        self, tmp_path: Path, command: str
    ) -> None:
        legacy = tmp_path / ".mewcode" / "permissions.yaml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('- rule: "Bash(bash *)"\n  effect: allow\n', encoding="utf-8")
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(project_rules_path=legacy),
            mode=PermissionMode.DEFAULT,
            shell_dialect=ShellDialect.BASH,
        )

        decision = checker.check(Bash(ShellDialect.BASH), {"command": command})

        assert decision.effect == "ask"

    def test_legacy_yaml_allow_keeps_static_inline_shell_compatibility(
        self, tmp_path: Path
    ) -> None:
        legacy = tmp_path / ".mewcode" / "permissions.yaml"
        legacy.parent.mkdir(parents=True)
        legacy.write_text('- rule: "Bash(bash *)"\n  effect: allow\n', encoding="utf-8")
        checker = PermissionChecker(
            detector=DangerousCommandDetector(),
            sandbox=PathSandbox(str(tmp_path)),
            rule_engine=RuleEngine(project_rules_path=legacy),
            mode=PermissionMode.DEFAULT,
            shell_dialect=ShellDialect.BASH,
        )

        decision = checker.check(
            Bash(ShellDialect.BASH), {"command": "bash -c 'mew --version'"}
        )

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
