from __future__ import annotations

from pathlib import Path

import yaml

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

    assert load_statusline_config(path).items == ["run-state", "model", "context-used"]


def test_statusline_config_corrupt_yaml_falls_back_to_defaults(tmp_path: Path) -> None:
    from mewcode.statusline import load_statusline_config

    path = tmp_path / "statusline.yaml"
    path.write_text("items: [model, :broken\n", encoding="utf-8")

    assert load_statusline_config(path).items == DEFAULT_ITEMS


def test_statusline_config_persistence_replaces_the_file_as_one_valid_document(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfig, save_statusline_config

    path = tmp_path / "statusline.yaml"
    save_statusline_config(path, StatusLineConfig(items=["model", "run-state"]))

    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
        "items": ["model", "run-state"]
    }
    assert not list(tmp_path.glob(".statusline.yaml.*"))


def test_statusline_config_session_space_toggles_and_preview_updates_realtime(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfigSession

    session = StatusLineConfigSession(
        tmp_path / "statusline.yaml",
        items=["model", "current-dir", "context-used"],
    )
    session.cursor = 1

    assert session.preview() == "model · current-dir · context-used"
    session.handle_key("space")

    assert session.items == ["model", "context-used"]
    assert session.preview() == "model · context-used"


def test_statusline_config_session_left_right_reorders_items(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfigSession

    session = StatusLineConfigSession(
        tmp_path / "statusline.yaml",
        items=["model", "current-dir", "context-used"],
    )
    session.cursor = 1

    session.handle_key("right")
    assert session.items == ["model", "context-used", "current-dir"]
    session.handle_key("left")
    assert session.items == ["model", "current-dir", "context-used"]


def test_statusline_config_session_escape_cancels_without_persisting(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfig, StatusLineConfigSession, save_statusline_config

    path = tmp_path / "statusline.yaml"
    save_statusline_config(path, StatusLineConfig(items=["model"]))
    session = StatusLineConfigSession(path)
    session.handle_key("space")

    assert session.handle_key("escape") is False
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["items"] == ["model"]


def test_statusline_config_session_enter_saves_current_selection(tmp_path: Path) -> None:
    from mewcode.statusline import StatusLineConfigSession

    path = tmp_path / "statusline.yaml"
    session = StatusLineConfigSession(path, items=["run-state", "model"])

    assert session.handle_key("enter") is True
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["items"] == [
        "run-state",
        "model",
    ]


def test_statusline_command_is_registered_and_visible_in_command_values() -> None:
    from mewcode.commands.handlers import register_all_commands
    from mewcode.commands.registry import CommandRegistry
    from mewcode.line_terminal import LineTerminalRunner

    registry = CommandRegistry()
    register_all_commands(registry)
    runner = LineTerminalRunner.__new__(LineTerminalRunner)
    runner.command_registry = registry

    assert registry.find("statusline") is not None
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
    assert root.children[2].height == 1
