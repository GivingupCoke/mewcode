from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Protocol, Sequence

from mewcode.sandbox.backend import SandboxBackend, UnsandboxedBackend
from mewcode.sandbox.policy import SandboxPolicy


@dataclass(frozen=True)
class ProcessResult:
    stdout: bytes
    stderr: bytes
    returncode: int


class ProcessExecutor(Protocol):
    async def run(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
        timeout: int | float,
    ) -> ProcessResult: ...


class SandboxExecutor:
    def __init__(self, backend: SandboxBackend | None = None) -> None:
        self.backend = backend or UnsandboxedBackend()

    async def run(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
        timeout: int | float,
    ) -> ProcessResult:
        command = self.backend.build_command(argv, policy=policy, cwd=cwd)
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=dict(env),
            cwd=str(Path(cwd).resolve(strict=False)),
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
        return ProcessResult(
            stdout=stdout,
            stderr=stderr,
            returncode=int(proc.returncode or 0),
        )
