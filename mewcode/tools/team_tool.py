"""Teammate tools stay bound to the team that spawned them."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel

from mewcode.teams.manager import TeamManager
from mewcode.tools.base import ToolResult


class TeamBinding:
    def __init__(self, team_manager: TeamManager, team_name: str) -> None:
        self._team_manager = team_manager
        self._team_name = team_name
        # Lead tools have no fixed team and override _team at dispatch.
        self._bound_team = (
            team_manager.loaded_team(team_name)
            if team_name and isinstance(team_manager, TeamManager) else None
        )

    def _team(self, params: BaseModel) -> str | ToolResult:
        if self._bound_team is not None and self._team_manager.loaded_team(self._team_name) is not self._bound_team:
            return ToolResult("Team was closed or replaced. This teammate can no longer use it.", True)
        return self._team_name


def matches_task_retry(original: Mapping[str, object], team: str, board: str, digest: str) -> bool:
    # Legacy TaskCreate recorded a board but no digest of actor and arguments.
    return (
        original.get("team") == team
        and original.get("board") == board
        and original.get("digest", digest) == digest
    )
