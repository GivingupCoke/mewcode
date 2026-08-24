from __future__ import annotations

import platform
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from mewcode.sandbox.policy import SandboxMode, SandboxPolicy


@dataclass(frozen=True)
class BackendAvailability:
    available: bool
    reason: str = ""


class SandboxBackend(ABC):
    name = "unknown"
    enforced = True

    @abstractmethod
    def probe(self) -> BackendAvailability: ...

    @abstractmethod
    def build_command(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
    ) -> tuple[str, ...]: ...


class UnsandboxedBackend(SandboxBackend):
    name = "unsandboxed"
    enforced = False

    def __init__(self, reason: str = "sandbox disabled") -> None:
        self.reason = reason

    def probe(self) -> BackendAvailability:
        return BackendAvailability(True, self.reason)

    def build_command(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
    ) -> tuple[str, ...]:
        del policy, cwd
        return tuple(argv)


class InheritedSandboxBackend(SandboxBackend):
    """Represent an OS boundary already applied by the parent launcher.

    This backend is only selected by the private team-child entrypoint. It must
    never be selected from ordinary user-controlled configuration or environment.
    """

    name = "inherited"
    enforced = True

    def probe(self) -> BackendAvailability:
        return BackendAvailability(True, "sandbox inherited from parent launcher")

    def build_command(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
    ) -> tuple[str, ...]:
        del policy, cwd
        return tuple(argv)


class UnavailableBackend(SandboxBackend):
    enforced = False

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason

    def probe(self) -> BackendAvailability:
        return BackendAvailability(False, self.reason)

    def build_command(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
    ) -> tuple[str, ...]:
        del argv, policy, cwd
        raise RuntimeError(self.reason)


class BubblewrapBackend(SandboxBackend):
    name = "bubblewrap"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or shutil.which("bwrap") or ""

    def probe(self) -> BackendAvailability:
        if platform.system() != "Linux":
            return BackendAvailability(False, "bubblewrap requires Linux or WSL2")
        if not self.executable:
            return BackendAvailability(False, "bubblewrap executable was not found")
        try:
            completed = subprocess.run(
                (
                    self.executable,
                    "--die-with-parent",
                    "--new-session",
                    "--ro-bind",
                    "/",
                    "/",
                    "--unshare-net",
                    "--",
                    "/bin/true",
                ),
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return BackendAvailability(False, f"bubblewrap self-test failed: {e}")
        if completed.returncode != 0:
            detail = completed.stderr.decode(errors="replace").strip()
            return BackendAvailability(
                False,
                f"bubblewrap self-test failed: {detail or completed.returncode}",
            )
        return BackendAvailability(True, self.executable)

    def build_command(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
    ) -> tuple[str, ...]:
        if policy.mode is SandboxMode.FULL_ACCESS:
            return tuple(argv)
        if not self.executable:
            raise RuntimeError("bubblewrap executable was not found")

        command: list[str] = [
            self.executable,
            "--die-with-parent",
            "--new-session",
            "--unshare-user",
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-ipc",
            "--unshare-cgroup-try",
        ]
        if not policy.network_access:
            command.append("--unshare-net")

        # 先把主机根目录只读挂载，再只对精确授权根提升为可写。
        command.extend(("--ro-bind", "/", "/"))
        for root in policy.writable_roots:
            if root.exists():
                value = str(root)
                command.extend(("--bind", value, value))

        # workspace 变为可写后，再把 Agent 自身策略覆盖回只读。
        for path in policy.protected_paths:
            if path.exists():
                value = str(path)
                command.extend(("--ro-bind", value, value))

        # 只读根仍可读取宿主文件；敏感资源必须显式遮蔽。
        for path in policy.deny_read:
            if not path.exists():
                continue
            value = str(path)
            if path.is_dir():
                command.extend(("--tmpfs", value))
            else:
                command.extend(("--ro-bind", "/dev/null", value))

        command.extend(("--chdir", str(Path(cwd).resolve(strict=False)), "--"))
        command.extend(str(part) for part in argv)
        return tuple(command)


def select_backend() -> SandboxBackend:
    system = platform.system()
    if system == "Linux":
        return BubblewrapBackend()
    if system == "Windows":
        return UnavailableBackend(
            "windows",
            "native Windows restricted-token/ACL sandbox is not implemented",
        )
    if system == "Darwin":
        return UnavailableBackend(
            "macos",
            "macOS Seatbelt sandbox backend is not implemented",
        )
    return UnavailableBackend(system.lower() or "unknown", "unsupported platform")
