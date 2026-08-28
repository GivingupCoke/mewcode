from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mewcode.permissions.modes import PermissionMode
from mewcode.permissions.protected import protected_control_paths
from mewcode.sandbox.backend import (
    SandboxBackend,
    UnsandboxedBackend,
    select_backend,
)
from mewcode.sandbox.executor import SandboxExecutor
from mewcode.sandbox.policy import SandboxConfig, SandboxMode, SandboxPolicy


class SandboxUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True)
class SandboxStatus:
    backend: str
    enforced: bool
    warning: str = ""


class SandboxManager:
    def __init__(
        self,
        workspace_root: str | Path,
        config: SandboxConfig | None = None,
        *,
        backend: SandboxBackend | None = None,
    ) -> None:
        self.config = config or SandboxConfig()
        self._workspace_root = Path(workspace_root).expanduser().resolve(strict=False)
        self._candidate_backend = backend
        self._backend: SandboxBackend | None = None
        self._executor: SandboxExecutor | None = None
        self._session_tmp: Path | None = None
        self._policy: SandboxPolicy | None = None
        self._status: SandboxStatus | None = None

    def initialize(self) -> SandboxStatus:
        if self._status is not None:
            return self._status

        candidate = self._candidate_backend or select_backend()
        warning = ""
        if not self.config.enabled:
            backend: SandboxBackend = UnsandboxedBackend("sandbox disabled by config")
            warning = "OS sandbox is disabled by configuration"
        else:
            availability = candidate.probe()
            if availability.available:
                backend = candidate
            elif self.config.required:
                raise SandboxUnavailableError(
                    f"Required sandbox backend '{candidate.name}' is unavailable: "
                    f"{availability.reason}"
                )
            else:
                warning = (
                    f"OS sandbox unavailable ({candidate.name}: {availability.reason}); "
                    "running without OS enforcement because sandbox.required=false"
                )
                backend = UnsandboxedBackend(warning)

        self._session_tmp = Path(tempfile.mkdtemp(prefix="mewcode-session-"))
        self._backend = backend
        self._executor = SandboxExecutor(backend)
        self._policy = self._build_policy()
        self._status = SandboxStatus(
            backend=backend.name,
            enforced=backend.enforced,
            warning=warning,
        )
        return self._status

    @property
    def executor(self) -> SandboxExecutor:
        if self._executor is None:
            raise RuntimeError("SandboxManager.initialize() must be called first")
        return self._executor

    @property
    def backend(self) -> SandboxBackend:
        if self._backend is None:
            raise RuntimeError("SandboxManager.initialize() must be called first")
        return self._backend

    @property
    def session_tmp(self) -> Path:
        if self._session_tmp is None:
            raise RuntimeError("SandboxManager.initialize() must be called first")
        return self._session_tmp

    @property
    def status(self) -> SandboxStatus:
        if self._status is None:
            raise RuntimeError("SandboxManager.initialize() must be called first")
        return self._status

    def policy_for(
        self,
        mode: PermissionMode | str,
        *,
        workspace_root: str | Path | None = None,
    ) -> SandboxPolicy:
        if self._policy is None:
            raise RuntimeError("SandboxManager.initialize() must be called first")
        permission_mode = PermissionMode(mode)
        if permission_mode is PermissionMode.BYPASS:
            root = workspace_root if workspace_root is not None else self._workspace_root
            return SandboxPolicy.unrestricted(root, session_tmp=self._session_tmp)
        if permission_mode is PermissionMode.PLAN:
            sandbox_mode = SandboxMode.READ_ONLY
        else:
            sandbox_mode = SandboxMode.WORKSPACE_WRITE
        policy = (
            self._build_policy(workspace_root)
            if workspace_root is not None
            else self._policy
        )
        return policy.with_mode(sandbox_mode)

    def rebind_workspace(self, workspace_root: str | Path) -> None:
        self._workspace_root = Path(workspace_root).expanduser().resolve(strict=False)
        if self._session_tmp is not None:
            self._policy = self._build_policy()

    def close(self) -> None:
        path = self._session_tmp
        if path is None or not path.exists():
            return
        if not path.name.startswith("mewcode-session-"):
            raise RuntimeError(f"Refusing to remove unexpected sandbox temp path: {path}")
        shutil.rmtree(path)

    def _build_policy(
        self, workspace_root: str | Path | None = None
    ) -> SandboxPolicy:
        assert self._session_tmp is not None
        workspace = (
            Path(workspace_root).expanduser().resolve(strict=False)
            if workspace_root is not None
            else self._workspace_root
        )
        mewcode_dir = workspace / ".mewcode"
        home = Path.home().resolve(strict=False)
        user_mewcode_dir = home / ".mewcode"
        control_paths = protected_control_paths(workspace)
        protected = (
            mewcode_dir / "rules",
            mewcode_dir / "hooks",
            workspace / "AGENTS.md",
            workspace / "MEWCODE.md",
            *control_paths,
        )
        deny_read = (
            home / ".ssh",
            home / ".aws",
            home / ".kube",
            home / ".gnupg",
            home / ".config" / "gcloud",
            home / ".docker" / "config.json",
            home / ".npmrc",
            home / ".pypirc",
        )
        return SandboxPolicy(
            workspace_roots=(workspace,),
            session_tmp=self._session_tmp.resolve(strict=False),
            protected_paths=tuple(path.resolve(strict=False) for path in protected),
            protected_directories=(
                mewcode_dir.resolve(strict=False),
                user_mewcode_dir.resolve(strict=False),
            ),
            deny_read=tuple(path.resolve(strict=False) for path in deny_read),
            network_access=self.config.network_access,
        )
