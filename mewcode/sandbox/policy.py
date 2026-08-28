from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
import tempfile


class SandboxMode(str, Enum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_ACCESS = "full-access"


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool = True
    required: bool = False
    network_access: bool = False


@dataclass(frozen=True)
class SandboxPolicy:
    workspace_roots: tuple[Path, ...]
    session_tmp: Path
    protected_paths: tuple[Path, ...] = ()
    protected_directories: tuple[Path, ...] = ()
    deny_read: tuple[Path, ...] = ()
    additional_writable_paths: tuple[Path, ...] = ()
    network_access: bool = False
    mode: SandboxMode = SandboxMode.WORKSPACE_WRITE

    def with_mode(self, mode: SandboxMode) -> SandboxPolicy:
        return replace(self, mode=mode)

    @property
    def writable_roots(self) -> tuple[Path, ...]:
        if self.mode is SandboxMode.FULL_ACCESS:
            return ()
        if self.mode is SandboxMode.READ_ONLY:
            return (self.session_tmp, *self.additional_writable_paths)
        return (
            *self.workspace_roots,
            self.session_tmp,
            *self.additional_writable_paths,
        )

    @classmethod
    def unrestricted(
        cls,
        cwd: str | Path,
        *,
        session_tmp: str | Path | None = None,
    ) -> SandboxPolicy:
        root = Path(cwd).expanduser().resolve(strict=False)
        temp_root = (
            Path(session_tmp).expanduser().resolve(strict=False)
            if session_tmp is not None
            else Path(tempfile.mkdtemp(prefix="mewcode-full-access-"))
        )
        if temp_root == root:
            raise ValueError("full-access session_tmp must be dedicated to the session")
        return cls(
            workspace_roots=(root,),
            session_tmp=temp_root,
            protected_paths=(),
            protected_directories=(),
            deny_read=(),
            network_access=True,
            mode=SandboxMode.FULL_ACCESS,
        )
