"""Derive child-agent permissions without weakening a Plan parent."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from mewcode.permissions.modes import PermissionMode
from mewcode.shell_analysis import ShellDialect


class ShellDialectCarrier(Protocol):
    shell_dialect: ShellDialect


@dataclass(frozen=True)
class ChildPermissionSettings:
    mode: PermissionMode
    shell_dialect: ShellDialect | None


def derive_child_permission_settings(
    parent_mode: PermissionMode,
    parent_checker: ShellDialectCarrier | None,
    requested_mode: PermissionMode,
) -> ChildPermissionSettings:
    """Plan is an upper bound; the child also analyzes the dialect it executes."""
    mode = PermissionMode.PLAN if parent_mode is PermissionMode.PLAN else requested_mode
    dialect = parent_checker.shell_dialect if parent_checker is not None else None
    return ChildPermissionSettings(mode=mode, shell_dialect=dialect)
