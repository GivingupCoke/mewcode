from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from mewcode.sandbox.backend import SandboxBackend, UnsandboxedBackend
from mewcode.sandbox.policy import SandboxPolicy


@dataclass(frozen=True)
class ProcessResult:
    stdout: bytes
    stderr: bytes
    returncode: int


ActivityCallback = Callable[[str], Awaitable[None] | None]


class ProcessCancellationError(asyncio.CancelledError):
    """Cancellation carrying whether the owned process tree exited."""

    def __init__(self, *, confirmed: bool) -> None:
        super().__init__()
        self.confirmed = confirmed


@dataclass(frozen=True)
class SpawnedProcess:
    process: asyncio.subprocess.Process
    process_tree_handle: int | None = None


class ProcessExecutor(Protocol):
    async def run(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
        timeout: float | None,
        activity_callback: ActivityCallback | None = None,
    ) -> ProcessResult: ...

    async def start(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
    ) -> SpawnedProcess: ...

    async def start_detached(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
    ) -> None: ...


async def run_process(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    timeout: float | None,
    activity_callback: ActivityCallback | None = None,
) -> ProcessResult:
    """Run one host command with timeout, cancellation, and process-tree cleanup."""
    proc, process_tree_handle = await spawn_process(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=dict(env),
        cwd=str(Path(cwd).resolve(strict=False)),
    )
    reader_tasks: tuple[asyncio.Task[bytes], ...] = ()
    try:
        if (
            activity_callback is None
            or getattr(proc, "stdout", None) is None
            or getattr(proc, "stderr", None) is None
        ):
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
            if activity_callback is not None and (stdout or stderr):
                reported = activity_callback(
                    (stdout + stderr).decode(errors="replace").rstrip()
                )
                if isinstance(reported, Awaitable):
                    await reported
        else:
            stdout_task = asyncio.create_task(
                _read_process_stream(proc.stdout, activity_callback)
            )
            stderr_task = asyncio.create_task(
                _read_process_stream(proc.stderr, activity_callback)
            )
            reader_tasks = (stdout_task, stderr_task)
            await asyncio.wait_for(proc.wait(), timeout=timeout)
            stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
    except TimeoutError:
        await terminate_process_tree(proc, process_tree_handle=process_tree_handle)
        raise
    except asyncio.CancelledError:
        confirmed = await terminate_process_tree(
            proc, process_tree_handle=process_tree_handle
        )
        raise ProcessCancellationError(confirmed=confirmed) from None
    finally:
        for reader_task in reader_tasks:
            if not reader_task.done():
                reader_task.cancel()
        if reader_tasks:
            await asyncio.gather(*reader_tasks, return_exceptions=True)
        close_process_tree_handle(process_tree_handle)
    return ProcessResult(
        stdout=stdout,
        stderr=stderr,
        returncode=int(proc.returncode or 0),
    )


async def _read_process_stream(
    stream: asyncio.StreamReader | None,
    activity_callback: ActivityCallback,
) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        reported = activity_callback(chunk.decode(errors="replace").rstrip())
        if isinstance(reported, Awaitable):
            await reported


async def spawn_process(
    argv: Sequence[str],
    *,
    stdin: int,
    stdout: int,
    stderr: int,
    env: Mapping[str, str],
    cwd: str | Path,
) -> tuple[asyncio.subprocess.Process, int | None]:
    """Start a child in a dedicated process tree and return its owner handle."""
    if os.name == "nt":
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=dict(env),
            cwd=str(cwd),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        kwargs: dict[str, Any] = {"start_new_session": True}
        if sys.platform.startswith("linux"):
            parent_pid = os.getpid()

            def die_with_parent() -> None:
                libc = ctypes.CDLL(None, use_errno=True)
                if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
                    os._exit(127)
                if os.getppid() != parent_pid:
                    os.kill(os.getpid(), signal.SIGKILL)

            kwargs["preexec_fn"] = die_with_parent

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            env=dict(env),
            cwd=str(cwd),
            **kwargs,
        )
    return proc, attach_process_tree(proc)


def attach_process_tree(proc: asyncio.subprocess.Process) -> int | None:
    """Attach a spawned Windows process to a Job Object when available."""
    return _create_windows_job(proc.pid) if os.name == "nt" else None


def close_process_tree_handle(handle: int | None) -> None:
    if handle is not None:
        _close_windows_handle(handle)


def terminate_process_tree_nowait(
    proc: asyncio.subprocess.Process,
    *,
    process_tree_handle: int | None = None,
) -> None:
    """Best-effort immediate process-tree termination without awaiting exit."""
    if proc.returncode is not None:
        return
    if os.name == "nt":
        terminated = process_tree_handle is not None and _terminate_windows_job(
            process_tree_handle
        )
        if not terminated:
            proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        if proc.returncode is None:
            proc.kill()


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
        timeout: float | None,
        activity_callback: ActivityCallback | None = None,
    ) -> ProcessResult:
        command = self.backend.build_command(argv, policy=policy, cwd=cwd)
        environment = policy.apply_environment(env)
        return await run_process(
            command,
            cwd=cwd,
            env=environment,
            timeout=timeout,
            activity_callback=activity_callback,
        )

    async def start(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
    ) -> SpawnedProcess:
        command = self.backend.build_command(argv, policy=policy, cwd=cwd)
        environment = policy.apply_environment(env)
        process, handle = await spawn_process(
            command,
            stdin=subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=environment,
            cwd=cwd,
        )
        return SpawnedProcess(process, handle)

    async def start_detached(
        self,
        argv: Sequence[str],
        *,
        policy: SandboxPolicy,
        cwd: str | Path,
        env: Mapping[str, str],
    ) -> None:
        command = self.backend.build_detached_command(
            argv, policy=policy, cwd=cwd
        )
        environment = policy.apply_environment(env)
        await launch_detached_process(command, cwd=cwd, env=environment)


async def launch_detached_process(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    confirmation_delay: float = 0.1,
) -> None:
    """Launch an independent process and retain no MewCode task record."""

    def _launch() -> subprocess.Popen[bytes]:
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "cwd": str(Path(cwd).resolve(strict=False)),
            "env": dict(env),
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        return cast(subprocess.Popen[bytes], subprocess.Popen(tuple(argv), **kwargs))

    process = await asyncio.to_thread(_launch)
    await asyncio.sleep(max(0.0, confirmation_delay))
    returncode = process.poll()
    if returncode not in (None, 0):
        raise RuntimeError(f"detached process exited during startup ({returncode})")


async def terminate_process_tree(
    proc: asyncio.subprocess.Process,
    *,
    process_tree_handle: int | None = None,
    wait_timeout: float = 5.0,
) -> bool:
    if os.name == "nt":
        terminated = process_tree_handle is not None and _terminate_windows_job(
            process_tree_handle
        )
        if not terminated:
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except (OSError, subprocess.SubprocessError):
                result = None
            if (result is None or result.returncode != 0) and proc.returncode is None:
                proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            if proc.returncode is None:
                proc.kill()
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.0, wait_timeout))
    except TimeoutError:
        return proc.returncode is not None
    return proc.returncode is not None


def _create_windows_job(pid: int) -> int | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = EXTENDED_LIMIT_INFORMATION()
    limits.BasicLimitInformation.LimitFlags = 0x00002000
    if not kernel32.SetInformationJobObject(
        job,
        9,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    ):
        _close_windows_handle(int(job))
        return None
    process = kernel32.OpenProcess(0x0101, False, pid)
    if not process:
        _close_windows_handle(int(job))
        return None
    try:
        if not kernel32.AssignProcessToJobObject(job, process):
            _close_windows_handle(int(job))
            return None
    finally:
        _close_windows_handle(int(process))
    return int(job)


def _terminate_windows_job(job: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    return bool(kernel32.TerminateJobObject(job, 1))


def _close_windows_handle(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(handle)
