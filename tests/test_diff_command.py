from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from mewcode.commands.handlers.diff import handle_diff
from mewcode.permissions.dangerous import is_safe_command
from mewcode.tools.base import ToolResult


@pytest.mark.parametrize("suffix", [
    "diff --no-ext-diff --no-textconv --ignore-submodules=all",
    "diff --cached --no-ext-diff --no-textconv --ignore-submodules=all",
    "ls-files --others --exclude-standard",
])
def test_fixed_diff_commands_are_proven_read_only(suffix):
    assert is_safe_command("git -c core.fsmonitor=false " + suffix, "bash")


@pytest.mark.parametrize("command", [
    "git -c core.fsmonitor=evil diff --no-ext-diff --no-textconv",
    "git -c alias.x=evil x",
    "git -c core.fsmonitor=false commit -am change",
    "git -c core.fsmonitor=false diff --no-ext-diff --no-textconv; touch changed",
])
def test_read_only_override_does_not_allow_arbitrary_config_or_writes(command):
    assert not is_safe_command(command, "bash")


@pytest.mark.asyncio
async def test_diff_uses_existing_tool_lifecycle_and_stops_on_rejection():
    agent = SimpleNamespace(_execute_tool_noninteractive=AsyncMock(
        return_value=ToolResult("Permission denied", True)))
    ui = SimpleNamespace(add_system_message=MagicMock())
    await handle_diff(SimpleNamespace(agent=agent, ui=ui, args=""))
    agent._execute_tool_noninteractive.assert_awaited_once()
    call = agent._execute_tool_noninteractive.call_args.args[0]
    assert call.tool_name == "Bash"
    assert "Permission denied" in ui.add_system_message.call_args.args[0]
