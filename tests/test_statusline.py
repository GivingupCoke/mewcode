from __future__ import annotations

from pathlib import Path

import yaml
import pytest

from mewcode.conversation import ConversationManager


DEFAULT_ITEMS = [
    "model",
    "current-dir",
    "context-used",
    "run-state",
    "permissions",
    "approval-mode",
]


def test_statusline_defaults_are_stable_and_show_all_user_facing_items() -> None:
    from mewcode.statusline import StatusLine

    statusline = StatusLine(
        model="gpt-test",
        current_dir="~/project",
        permissions="Workspace",
        approval_mode="Ask for approval",
    )

    assert statusline.items == DEFAULT_ITEMS
    assert statusline.render() == (
        "gpt-test · ~/project · Context 0% used · Ready · Workspace · Ask for approval"
    )


def test_statusline_context_used_uses_conversation_current_tokens_not_cumulative_api_tokens() -> None:
    from mewcode.statusline import StatusLine

    conversation = ConversationManager()
    conversation.add_user_message("current prompt")
    conversation.record_usage_anchor(input_tokens=120, output_tokens=30)

    rendered = StatusLine(
        model="gpt-test",
        current_dir="~/project",
        conversation=conversation,
        context_window=1_000,
        cumulative_input_tokens=9_999,
        cumulative_output_tokens=9_999,
    ).render()

    assert "15%" in rendered
    assert "2000%" not in rendered


def test_statusline_config_missing_or_corrupt_uses_defaults_but_empty_hides_statusline(
    tmp_path: Path,
) -> None:
    from mewcode.statusline import load_statusline_config

    missing = load_statusline_config(tmp_path / "missing.yaml")
    empty_path = tmp_path / "empty.yaml"
    empty_path.write_text("items: []\n", encoding="utf-8")

    assert missing.items == DEFAULT_ITEMS
    assert missing.warnings == []
    assert load_statusline_config(empty_path).items == []


def test_statusline_config_preserves_first_seen_valid_order_and_deduplicates(
    tmp_path: Path,
) -> None:
    from mewcode.statusline import load_statusline_config

    path = tmp_path / "statusline.yaml"
    path.write_text(
        yaml.safe_dump(
            {"items": ["run-state", "model", "model", "unknown", "context-used"]},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    loaded = load_statusline_config(path)
    assert loaded.items == ["run-state", "model", "context-used"]
    assert any("unknown" in warning and "duplicate" in warning for warning in loaded.warnings)


def test_statusline_config_corrupt_yaml_falls_back_to_defaults(tmp_path: Path) -> None:
    from mewcode.statusline import load_statusline_config

    path = tmp_path / "statusline.yaml"
    path.write_text("items: [model, :broken\n", encoding="utf-8")

    loaded = load_statusline_config(path)
    assert loaded.items == DEFAULT_ITEMS
    assert loaded.warnings


def test_statusline_config_persistence_replaces_the_file_as_one_valid_document(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfig, save_statusline_config

    path = tmp_path / "statusline.yaml"
    save_statusline_config(path, StatusLineConfig(items=["model", "run-state"]))

    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "items": ["model", "run-state"]
    }
    assert not list(tmp_path.glob(".statusline.yaml.*"))


def test_statusline_picker_keeps_all_six_rows_and_supports_live_single_key_editing(
    tmp_path: Path,
) -> None:
    from mewcode.statusline import DEFAULT_STATUS_ITEMS, StatusLinePicker

    picker = StatusLinePicker(tmp_path / "statusline.yaml")
    assert [row.key for row in picker.snapshot().rows] == DEFAULT_STATUS_ITEMS
    assert all(row.enabled for row in picker.snapshot().rows)

    picker.handle_key("down")
    assert picker.snapshot().selected_key == "current-dir"
    before = picker.snapshot()
    picker.handle_key("space")
    disabled = picker.snapshot()
    assert [row.key for row in disabled.rows] == DEFAULT_STATUS_ITEMS
    assert disabled.rows[1].enabled is False
    assert disabled.preview != before.preview
    picker.handle_key("space")
    assert picker.snapshot().rows[1].enabled is True

    picker.handle_key("right")
    assert [row.key for row in picker.snapshot().rows if row.enabled][:3] == [
        "model", "context-used", "current-dir"
    ]
    picker.handle_key("left")
    assert picker.snapshot().preview == picker.preview()


def test_statusline_picker_enter_saves_and_escape_performs_zero_writes(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfig, StatusLinePicker, save_statusline_config

    path = tmp_path / "statusline.yaml"
    save_statusline_config(path, StatusLineConfig(items=["model", "current-dir"]))
    original = path.read_bytes()

    cancelled = StatusLinePicker(path)
    cancelled.handle_key("down")
    cancelled.handle_key("space")
    assert cancelled.handle_key("escape") is False
    assert path.read_bytes() == original

    saved = StatusLinePicker(path)
    saved.handle_key("down")
    saved.handle_key("space")
    assert saved.handle_key("enter") is True
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["items"] == ["model"]


def test_statusline_picker_save_failure_keeps_old_value_and_picker_open(tmp_path: Path, monkeypatch) -> None:
    import mewcode.statusline as statusline_module
    from mewcode.statusline import StatusLineConfig, StatusLinePicker, save_statusline_config

    path = tmp_path / "statusline.yaml"
    save_statusline_config(path, StatusLineConfig(items=["model", "current-dir"]))
    original = path.read_bytes()
    monkeypatch.setattr(statusline_module.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("disk full")))

    picker = StatusLinePicker(path)
    picker.handle_key("down")
    picker.handle_key("space")
    assert picker.handle_key("enter") is False
    assert picker.error == "disk full"
    assert picker.snapshot().open is True
    assert path.read_bytes() == original


def test_statusline_runtime_follows_agent_workspace_run_state_sandbox_mode_and_clamps_context() -> None:
    from mewcode.statusline import StatusLine

    conversation = ConversationManager()
    agent = type("Agent", (), {})()
    agent.work_dir = "/workspace/one"
    agent.permission_mode = type("Mode", (), {"value": "default"})()
    manager = type("Sandbox", (), {})()
    manager.status = type("Status", (), {"enforced": True})()
    manager.policy_for = lambda mode, workspace_root: object()
    agent.permission_checker = type("Checker", (), {"sandbox_manager": manager})()

    statusline = StatusLine(agent=agent, conversation=conversation, model="gpt-test", context_window=100)
    conversation.current_tokens = lambda: 150
    statusline.run_state = "Working"
    assert "/workspace/one" in statusline.render()
    assert "Context 100% used" in statusline.render()
    assert "Working" in statusline.render()
    assert "Workspace" in statusline.render()

    agent.work_dir = "/workspace/two"
    agent.permission_mode.value = "bypass"
    manager.status.enforced = False
    conversation.current_tokens = lambda: -20
    rendered = statusline.render()
    assert "/workspace/two" in rendered
    assert "Context 0% used" in rendered
    assert "UNSANDBOXED" in rendered
    assert "No approval" in rendered


def test_statusline_narrow_terminal_keeps_safety_items_and_stays_one_line() -> None:
    from mewcode.statusline import StatusLine

    rendered = StatusLine(
        model="gpt-test",
        current_dir="/a/very/long/project/path",
        permissions="Workspace",
        approval_mode="Ask for approval",
    ).render(width=32)

    assert "Workspace" in rendered
    assert "Ask approval" in rendered
    assert "\n" not in rendered
    assert len(rendered) <= 32


@pytest.mark.parametrize(
    ("mode", "policy_mode", "approval"),
    [
        ("default", "workspace-write", "Ask for approval"),
        ("acceptEdits", "workspace-write", "Accept edits"),
        ("plan", "read-only", "Plan mode"),
        ("bypassPermissions", "full-access", "No approval"),
        ("custom", "workspace-write", "Ask for approval"),
        ("dontAsk", "workspace-write", "Don't ask"),
    ],
)
def test_statusline_uses_real_permission_mode_and_sandbox_policy(
    mode: str, policy_mode: str, approval: str
) -> None:
    from mewcode.statusline import StatusLine

    conversation = ConversationManager()
    agent = type("Agent", (), {})()
    agent.work_dir = "/workspace/project"
    agent.permission_mode = type("Mode", (), {"value": mode})()
    manager = type("Sandbox", (), {})()
    manager.status = type("Status", (), {"enforced": True})()
    manager.policy_for = lambda _mode, workspace_root: type(
        "Policy", (), {"mode": policy_mode}
    )()
    agent.permission_checker = type("Checker", (), {"sandbox_manager": manager})()

    rendered = StatusLine(
        model="gpt-test", agent=agent, conversation=conversation, context_window=100
    ).render()

    assert approval in rendered
    assert policy_mode in rendered

    manager.status.enforced = False
    assert "UNSANDBOXED" in StatusLine(agent=agent).render()


def test_statusline_width_uses_display_cells_for_cjk_combining_and_zwj() -> None:
    from prompt_toolkit.utils import get_cwidth
    from mewcode.statusline import StatusLine

    rendered = StatusLine(
        model="模型👩‍💻",
        current_dir="/项目/e\u0301",
        permissions="Workspace",
        approval_mode="Ask for approval",
    ).render(width=18)

    assert "\n" not in rendered
    assert get_cwidth(rendered) <= 18


@pytest.mark.parametrize("value", ["模型", "e\u0301", "👩‍💻"])
def test_statusline_fast_path_respects_display_width(value: str) -> None:
    from prompt_toolkit.utils import get_cwidth
    from mewcode.statusline import StatusLine

    rendered = StatusLine(model=value, items=["model"]).render(width=2)
    assert get_cwidth(rendered) <= 2


def test_statusline_narrow_priority_preserves_security_state_before_directory() -> None:
    from mewcode.statusline import StatusLine

    rendered = StatusLine(
        model="gpt-test",
        current_dir="/home/user/projects/mewcode-line-terminal-ui",
        permissions="Workspace",
        approval_mode="Ask for approval",
        items=["current-dir", "model", "context-used", "run-state", "permissions", "approval-mode"],
    ).render(width=111)

    assert "Workspace" in rendered
    assert "Ask for approval" in rendered
    assert "Context" in rendered
    assert "mewcode-line-terminal-ui" in rendered
    assert "…" not in rendered or "mewcode-line-terminal-ui" in rendered


@pytest.mark.parametrize("width", [28, 32, 40, 48])
def test_statusline_true_narrow_width_keeps_complete_safety_fields(width: int) -> None:
    from prompt_toolkit.utils import get_cwidth
    from mewcode.statusline import StatusLine

    rendered = StatusLine(
        model="gpt-test",
        current_dir="/home/user/projects/mewcode-line-terminal-ui",
        permissions="Workspace",
        approval_mode="Ask for approval",
    ).render(width=width)

    assert "Workspace" in rendered
    assert "Ask approval" in rendered
    assert "Ask appro…" not in rendered
    assert get_cwidth(rendered) <= width


def test_statusline_narrow_selection_keeps_user_item_order() -> None:
    from mewcode.statusline import StatusLine

    rendered = StatusLine(
        permissions="Workspace",
        approval_mode="Ask for approval",
        items=["approval-mode", "permissions", "model", "current-dir"],
    ).render(width=28)

    assert rendered.index("Ask approval") < rendered.index("Workspace")


def test_statusline_command_is_registered_and_visible_in_command_values() -> None:
    from mewcode.commands.handlers import register_all_commands
    from mewcode.commands.registry import CommandRegistry
    from mewcode.line_terminal import LineTerminalRunner

    agent = type(
        "Agent",
        (),
        {
            "registry": type("Registry", (), {"get": lambda self, _name: None})(),
            "permission_mode": type("Mode", (), {"value": "default"})(),
            "total_input_tokens": 0,
            "total_output_tokens": 0,
            "permission_checker": None,
            "context_window": 1000,
        },
    )()

    registry = CommandRegistry()
    register_all_commands(registry)
    assert registry.find("statusline") is None

    runner = LineTerminalRunner(
        agent, command_registry=registry, input_fn=lambda _prompt: None
    )
    assert runner.command_registry.find("statusline") is not None
    assert "/statusline" in runner._command_values()


def test_slash_menu_and_statusline_occupy_separate_non_overlapping_layout_rows() -> None:
    from prompt_toolkit.layout import ConditionalContainer, HSplit
    from mewcode.line_terminal import _create_prompt_application

    app, _buffer, menu = _create_prompt_application(
        ["/statusline"],
        {"/statusline": "Configure status line"},
        statusline=lambda: "gpt-test | ~/project",
    )
    root = app.layout.container
    assert isinstance(root, HSplit)
    assert len(root.children) == 3
    assert isinstance(root.children[1], ConditionalContainer)

    menu.update("/")
    assert root.children[1].content.height() == 1
    assert root.children[2].content.height() == 1
