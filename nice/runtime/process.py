"""Managed subprocess lifecycle with race-free Windows Job Object process-tree cleanup.

Key guarantees:
- On Windows, child processes are spawned with `CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED`
  so the OS suspends the main thread BEFORE executing a single user-space instruction.
- Nice assigns the suspended process to a Win32 Job Object configured with
  `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, and ONLY THEN calls `ResumeThread`.
  This eliminates the startup race window where a fast child could spawn descendants
  outside the Job Object.
- If Job assignment fails, startup is cancelled, or resuming fails, the suspended
  process is immediately terminated and reaped with zero leaked handles.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Literal, Mapping, Sequence

from nice.config import DEFAULT_SHUTDOWN_GRACE_S, DEFAULT_STREAM_LIMIT_BYTES

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS = 3
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    PROCESS_TERMINATE = 0x0001
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SYNCHRONIZE = 0x00100000
    WAIT_OBJECT_0 = 0x00000000
    WAIT_TIMEOUT = 0x00000102
    ERROR_ACCESS_DENIED = 5
    ERROR_INVALID_PARAMETER = 87
    ERROR_MORE_DATA = 234
    STILL_ACTIVE = 259

    CREATE_SUSPENDED = 0x00000004
    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL

    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32First.restype = wintypes.BOOL

    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32Next.restype = wintypes.BOOL

    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE

    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL


def _query_windows_process_identity(pid: int) -> tuple[bool, int | None]:
    """Return `(is_alive, create_time_100ns_ticks)` on Windows.

    Conservatively returns `(True, None)` when access is denied (`ERROR_ACCESS_DENIED=5`)
    or kernel queries fail on a live process, so orphan recovery NEVER reaps a live
    process simply because the current user lacks query privileges (P0-2).
    """
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        err = ctypes.get_last_error()
        if err == 5:  # ERROR_ACCESS_DENIED -> process exists, conservatively alive
            return True, None
        return False, None
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True, None
        if code.value != STILL_ACTIVE:
            return False, None
        creation = _FILETIME()
        exit_t = _FILETIME()
        kernel_t = _FILETIME()
        user_t = _FILETIME()
        if not _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            # Process is confirmed STILL_ACTIVE, timestamp unreadable -> conservatively alive.
            return True, None
        ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        return True, ticks  # Win32 FILETIME (100ns ticks since 1601; fits signed 64-bit SQLite INTEGER)
    finally:
        _kernel32.CloseHandle(handle)


def get_process_create_time_ns(pid: int | None) -> int | None:
    """Return OS-level process creation timestamp to defend against PID reuse."""
    if pid is None or pid <= 0:
        return None
    if IS_WINDOWS:
        alive, ticks = _query_windows_process_identity(int(pid))
        return ticks if alive else None
    stat_path = Path(f"/proc/{int(pid)}/stat")
    if stat_path.is_file():
        try:
            content = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = content.rfind(")")
            if rparen != -1:
                fields = content[rparen + 2 :].split()
                if len(fields) >= 20:
                    return int(fields[19])  # starttime in clock ticks
        except Exception:
            return None
    return None


def is_pid_alive(pid: int | None) -> bool:
    """Return True iff the OS confirms process `pid` is currently alive (or inaccessible)."""
    if pid is None or pid <= 0:
        return False
    if IS_WINDOWS:
        alive, _ = _query_windows_process_identity(int(pid))
        return alive
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def is_process_identity_alive(pid: int | None, expected_create_time_ns: int | None) -> bool:
    """Verify both PID liveness AND process creation timestamp to guard against OS PID reuse.

    If the process is confirmed alive (or access-denied) but its creation time cannot be
    queried, conservatively returns True so live processes are never falsely reaped (P0-2).
    """
    if pid is None or pid <= 0:
        return False
    if IS_WINDOWS:
        alive, actual = _query_windows_process_identity(int(pid))
        if not alive:
            return False
        if expected_create_time_ns is None or actual is None:
            return True
        return actual == expected_create_time_ns


def probe_process_identity(
    pid: int | None,
    expected_create_time_ns: int | None,
) -> Literal["alive", "dead", "unknown"]:
    """Tri-state process identity probe: never collapses unknown/access-error into 'dead'."""
    if pid is None or pid <= 0:
        return "dead"
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return "dead"
            if err == ERROR_ACCESS_DENIED:
                return "unknown"
            return "unknown"
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return "unknown"
            if code.value != STILL_ACTIVE:
                return "dead"
            if expected_create_time_ns is None:
                return "alive"
            creation = _FILETIME()
            exit_t = _FILETIME()
            kernel_t = _FILETIME()
            user_t = _FILETIME()
            if not _kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return "unknown"
            ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            return "alive" if ticks == int(expected_create_time_ns) else "dead"
        finally:
            _kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    except OSError:
        return "unknown"

    if expected_create_time_ns is None:
        return "alive"
    actual = get_process_create_time_ns(pid)
    if actual is None:
        return "unknown"
    return "alive" if actual == int(expected_create_time_ns) else "dead"


def open_process_synchronize(pid: int) -> int | None:
    """Open a Win32 SYNCHRONIZE handle for watching a parent process (e.g. Electron Main)."""
    if not IS_WINDOWS or pid <= 0:
        return None
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    return int(handle) if handle else None


def is_process_handle_signaled(handle: int | None, *, timeout_ms: int = 0) -> bool:
    """Return True if a Win32 SYNCHRONIZE handle is signaled (process exited)."""
    if not IS_WINDOWS or not handle:
        return True
    res = _kernel32.WaitForSingleObject(wintypes.HANDLE(handle), wintypes.DWORD(timeout_ms))
    return res == WAIT_OBJECT_0


def close_os_handle(handle: int | None) -> None:
    if IS_WINDOWS and handle:
        _kernel32.CloseHandle(wintypes.HANDLE(handle))

    if not is_pid_alive(pid):
        return False
    if expected_create_time_ns is None:
        return True
    actual = get_process_create_time_ns(pid)
    if actual is None:
        # Re-check liveness: if still alive (e.g. /proc restricted), conservatively treat as alive.
        return is_pid_alive(pid)
    return actual == expected_create_time_ns


def probe_process_identity(
    pid: int | None,
    expected_create_time_ns: int | None,
) -> Literal["alive", "dead", "unknown"]:
    """Tri-state process identity probe: never collapses unknown/access-error into 'dead'."""
    if pid is None or pid <= 0:
        return "dead"
    if IS_WINDOWS:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_INVALID_PARAMETER:
                return "dead"
            if err == ERROR_ACCESS_DENIED:
                return "unknown"
            return "unknown"
        try:
            code = wintypes.DWORD()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return "unknown"
            if code.value != STILL_ACTIVE:
                return "dead"
            if expected_create_time_ns is None:
                return "alive"
            creation = _FILETIME()
            exit_t = _FILETIME()
            kernel_t = _FILETIME()
            user_t = _FILETIME()
            if not _kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return "unknown"
            ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            return "alive" if ticks == int(expected_create_time_ns) else "dead"
        finally:
            _kernel32.CloseHandle(handle)

    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    except OSError:
        return "unknown"

    if expected_create_time_ns is None:
        return "alive"
    actual = get_process_create_time_ns(pid)
    if actual is None:
        return "unknown"
    return "alive" if actual == int(expected_create_time_ns) else "dead"


def open_process_synchronize(pid: int) -> int | None:
    """Open a Win32 SYNCHRONIZE handle for watching a parent process (e.g. Electron Main)."""
    if not IS_WINDOWS or pid <= 0:
        return None
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    return int(handle) if handle else None


def is_process_handle_signaled(handle: int | None, *, timeout_ms: int = 0) -> bool:
    """Return True if a Win32 SYNCHRONIZE handle is signaled (process exited)."""
    if not IS_WINDOWS or not handle:
        return True
    res = _kernel32.WaitForSingleObject(wintypes.HANDLE(handle), wintypes.DWORD(timeout_ms))
    return res == WAIT_OBJECT_0


def close_os_handle(handle: int | None) -> None:
    if IS_WINDOWS and handle:
        _kernel32.CloseHandle(wintypes.HANDLE(handle))


def _resume_process_threads(pid: int) -> int:
    """Resume suspended thread(s) of a newly created Win32 process."""
    if not IS_WINDOWS:
        return 0
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if snap == INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    resumed = 0
    try:
        te = _THREADENTRY32()
        te.dwSize = ctypes.sizeof(te)
        if _kernel32.Thread32First(snap, ctypes.byref(te)):
            while True:
                if te.th32OwnerProcessID == pid:
                    th = _kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, te.th32ThreadID)
                    if th:
                        try:
                            if _kernel32.ResumeThread(th) != 0xFFFFFFFF:
                                resumed += 1
                        finally:
                            _kernel32.CloseHandle(th)
                if not _kernel32.Thread32Next(snap, ctypes.byref(te)):
                    break
    finally:
        _kernel32.CloseHandle(snap)
    return resumed


class WindowsJobObject:
    """Thin ctypes wrapper around a Win32 Job Object with KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._handle: int | None = None
        if not IS_WINDOWS:
            return
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = _kernel32.SetInformationJobObject(
                handle,
                JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        except Exception:
            _kernel32.CloseHandle(handle)
            raise
        self._handle = int(handle)

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign_pid(self, pid: int) -> None:
        if not IS_WINDOWS or self._handle is None:
            return
        proc_handle = _kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE,
            False,
            int(pid),
        )
        if not proc_handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            ok = _kernel32.AssignProcessToJobObject(self._handle, proc_handle)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _kernel32.CloseHandle(proc_handle)

    def terminate(self, exit_code: int = 1) -> None:
        if not IS_WINDOWS or self._handle is None:
            return
        _kernel32.TerminateJobObject(self._handle, exit_code)

    def query_active_process_ids(self) -> list[int]:
        """Query `JobObjectBasicProcessIdList` while holding `self._handle` open."""
        if not IS_WINDOWS or self._handle is None:
            return []
        capacity = 64
        for _ in range(5):
            class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
                _fields_ = [
                    ("NumberOfAssignedProcesses", wintypes.DWORD),
                    ("NumberOfProcessIdsInList", wintypes.DWORD),
                    ("ProcessIdList", ctypes.c_size_t * capacity),
                ]

            buf = _JOBOBJECT_BASIC_PROCESS_ID_LIST()
            ret_len = wintypes.DWORD()
            ok = _kernel32.QueryInformationJobObject(
                self._handle,
                JOB_OBJECT_BASIC_PROCESS_ID_LIST_CLASS,
                ctypes.byref(buf),
                ctypes.sizeof(buf),
                ctypes.byref(ret_len),
            )
            if ok:
                count = int(buf.NumberOfProcessIdsInList)
                return [int(buf.ProcessIdList[i]) for i in range(count)]
            err = ctypes.get_last_error()
            if err == ERROR_MORE_DATA:
                capacity = max(capacity * 2, int(buf.NumberOfAssignedProcesses) + 16)
                continue
            raise ctypes.WinError(err)
        raise OSError("Failed to query JobObjectBasicProcessIdList: buffer exhausted")

    def active_process_count(self) -> int | None:
        if not IS_WINDOWS or self._handle is None:
            return None
        try:
            return len(self.query_active_process_ids())
        except Exception:
            return None

    def wait_for_zero_active_processes(self, *, timeout_s: float = 5.0, poll_interval_s: float = 0.02) -> bool:
        """Poll `JobObjectBasicProcessIdList` while holding `self._handle` until active count == 0."""
        if not IS_WINDOWS or self._handle is None:
            return True
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            cnt = self.active_process_count()
            if cnt == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_interval_s)

    def close(self) -> None:
        if not IS_WINDOWS or self._handle is None:
            return
        handle = self._handle
        self._handle = None
        _kernel32.CloseHandle(handle)


class ManagedProcess:
    """Subprocess wrapper that binds the process tree to a Windows Job Object (or POSIX PGID)."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        job: WindowsJobObject | None = None,
    ) -> None:
        self.proc = proc
        self._job = job
        self._closed = False

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    @property
    def stdin(self) -> asyncio.StreamWriter | None:
        return self.proc.stdin

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return self.proc.stdout

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return self.proc.stderr

    @property
    def job_active(self) -> bool:
        return bool(self._job and self._job.active)

    async def wait(self) -> int:
        return await self.proc.wait()

    def terminate_tree(self, exit_code: int = 1) -> None:
        """Immediately terminate the entire process tree (parent + all descendants)."""
        if IS_WINDOWS and self._job and self._job.active:
            self._job.terminate(exit_code)
            return
        if not IS_WINDOWS and self.proc.returncode is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            return
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass

    async def shutdown(self, grace_s: float = DEFAULT_SHUTDOWN_GRACE_S) -> int | None:
        """Gracefully close stdin, wait up to `grace_s`, then reap the entire tree."""
        if self._closed:
            return self.proc.returncode
        self._closed = True
        try:
            if self.proc.stdin and not self.proc.stdin.is_closing():
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
            if self.proc.returncode is None and grace_s > 0:
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=grace_s)
                except asyncio.TimeoutError:
                    self.terminate_tree(exit_code=1)
                    try:
                        await asyncio.wait_for(self.proc.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        if self.proc.returncode is None:
                            try:
                                self.proc.kill()
                            except ProcessLookupError:
                                pass
                            await self.proc.wait()
            elif self.proc.returncode is None:
                self.terminate_tree(exit_code=1)
                await asyncio.wait_for(self.proc.wait(), timeout=5.0)
            return self.proc.returncode
        finally:
            if self._job is not None:
                # Closing the Job handle also triggers KILL_ON_JOB_CLOSE for any remaining descendant.
                self._job.close()


async def spawn_managed_process(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | None = asyncio.subprocess.PIPE,
    stdout: int | None = asyncio.subprocess.PIPE,
    stderr: int | None = asyncio.subprocess.PIPE,
    limit: int = DEFAULT_STREAM_LIMIT_BYTES,
) -> ManagedProcess:
    """Spawn a subprocess atomically bound to a Windows Job Object before first instruction."""
    kwargs: dict[str, object] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": dict(env) if env is not None else None,
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "limit": limit,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True

    job = WindowsJobObject() if IS_WINDOWS else None
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(*argv, **kwargs)  # type: ignore[arg-type]
        if job is not None:
            # Bind BEFORE resuming the suspended main thread (eliminates startup race window).
            job.assign_pid(proc.pid)
            resumed = _resume_process_threads(proc.pid)
            if resumed == 0 and proc.returncode is None:
                raise RuntimeError(f"Failed to resume suspended process pid={proc.pid} after Job assignment.")
        return ManagedProcess(proc=proc, job=job)
    except BaseException:
        # Handles OSError, RuntimeError, and asyncio.CancelledError cleanly without leaking suspended procs.
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.shield(asyncio.wait_for(proc.wait(), timeout=3.0))
            except Exception:
                pass
        if job is not None:
            try:
                job.terminate(exit_code=1)
            except Exception:
                pass
            job.close()
        raise


def resolve_agy_executable() -> str:
    """Resolve native `agy.exe` path without relying on shell wrappers."""
    override = os.environ.get("NICE_AGY_EXE")
    if override and Path(override).is_file():
        return override
    found = shutil.which("agy")
    if found and Path(found).is_file():
        return found
    candidate = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if candidate.is_file():
        return str(candidate)
    raise FileNotFoundError(
        "Could not locate `agy` executable. Install Antigravity CLI or set NICE_AGY_EXE."
    )


def resolve_codex_executable() -> list[str]:
    """Resolve native Codex binary directly, bypassing `.ps1`/`.cmd` shell wrappers on Windows."""
    override = os.environ.get("NICE_CODEX_EXE")
    if override and Path(override).is_file():
        return [override]

    if IS_WINDOWS:
        npm_root = Path.home() / "AppData" / "Roaming" / "npm" / "node_modules" / "@openai" / "codex"
        native_exe = (
            npm_root
            / "node_modules"
            / "@openai"
            / "codex-win32-x64"
            / "vendor"
            / "x86_64-pc-windows-msvc"
            / "bin"
            / "codex.exe"
        )
        if native_exe.is_file():
            return [str(native_exe)]
        codex_js = npm_root / "bin" / "codex.js"
        node_exe = shutil.which("node")
        if codex_js.is_file() and node_exe:
            return [node_exe, str(codex_js)]

    found = shutil.which("codex")
    if found and not found.lower().endswith((".ps1", ".cmd", ".bat")):
        return [found]

    raise FileNotFoundError(
        "Could not locate native `codex` executable. Install `@openai/codex` or set NICE_CODEX_EXE."
    )


def _npm_shim_target(shim: Path, name: str, js_names: set[str]) -> Path | None:
    """Read a literal npm entry point; never evaluate shell expressions or invoke the wrapper."""
    import re

    if not shim.is_file() or shim.stat().st_size > 8192:
        return None
    if shim.suffix.lower() == ".cmd":
        grammar = r'\s*@?(?:(node(?:\.exe)?)\s+)?"([^"]+)"\s+%\*\s*'
        base_prefixes = ("%dp0%\\", "%~dp0")
    elif shim.suffix.lower() == ".ps1":
        grammar = r'\s*&\s+(?:(?:"?(node(?:\.exe)?)"?)\s+)?"([^"]+)"\s+\$args\s*'
        base_prefixes = ("$basedir/", "$basedir\\", "$PSScriptRoot/", "$PSScriptRoot\\")
    else:
        return None
    candidates = set()
    for line in shim.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        match = re.fullmatch(grammar, line, flags=re.I)
        if not match:
            continue
        node, literal = match.groups()
        base = next((p for p in base_prefixes if literal.lower().startswith(p.lower())), "")
        literal = literal[len(base):]
        if any(ch in literal for ch in '%$!^&|<>;\x00\r\n') or ".." in Path(literal).parts:
            continue
        target = Path(literal)
        if base and not target.is_absolute() and not target.drive and not target.root:
            target = shim.parent / target
        elif base or not target.drive or not target.is_absolute() or str(target).startswith("\\\\"):
            continue
        if target.name.lower() in (js_names if node else {name+".exe"}) and target.is_file():
            candidates.add(target.resolve())
    return next(iter(candidates)) if len(candidates) == 1 else None


def resolve_windows_npm_shim(
    cmd_name: str, *, env_override: str,
    known_native_relpaths: Sequence[str] = (), known_js_relpaths: Sequence[str] = (),
) -> list[str]:
    """Resolve a native command vector, giving an explicit user override precedence."""
    js_names = {Path(rel).name.lower() for rel in known_js_relpaths}

    def resolve_file(path: Path) -> list[str] | None:
        if not path.is_file():
            return None
        if IS_WINDOWS and path.suffix.lower() in {".cmd", ".ps1"}:
            target = _npm_shim_target(path, cmd_name, js_names)
            if target is None:
                return None
            path = target
        if path.suffix.lower() in {".js", ".mjs", ".cjs"}:
            node = shutil.which("node.exe" if IS_WINDOWS else "node")
            return [node, str(path.resolve())] if node else None
        if not IS_WINDOWS or path.suffix.lower() == ".exe":
            return [str(path.resolve())]
        return None

    if override := os.environ.get(env_override):
        if candidate := resolve_file(Path(override)):
            return candidate
        raise FileNotFoundError(f"{env_override} does not identify a supported CLI entry point")
    if IS_WINDOWS:
        npm = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "npm"
        paths = [npm / (cmd_name+ext) for ext in (".cmd", ".ps1")]
        paths.extend(Path(found) for ext in (".cmd", ".ps1") if (found := shutil.which(cmd_name+ext)))
        for root in dict.fromkeys([npm, *(p.parent for p in paths)]):
            for relative in (*known_native_relpaths, *known_js_relpaths):
                if prefix := resolve_file(root / "node_modules" / relative):
                    return prefix
        for path in dict.fromkeys(paths):
            if prefix := resolve_file(path):
                return prefix
    found = shutil.which(cmd_name + ".exe" if IS_WINDOWS else cmd_name)
    if found and (prefix := resolve_file(Path(found))):
        return prefix
    raise FileNotFoundError(f"{cmd_name} is not installed; set {env_override} to its executable")


def resolve_dsh_executable() -> list[str]:
    return resolve_windows_npm_shim("dsh", env_override="NICE_DSH_EXE", known_js_relpaths=("@deepseek-ai/dsh/lib/bin.js",))


def resolve_opencode_executable() -> list[str]:
    return resolve_windows_npm_shim("opencode", env_override="NICE_OPENCODE_EXE",
                                    known_native_relpaths=("@opencode/cli/bin/opencode.exe", "opencode-ai/bin/opencode.exe"))


def resolve_claude_executable() -> list[str]:
    return resolve_windows_npm_shim("claude", env_override="NICE_CLAUDE_EXE",
                                    known_native_relpaths=("@anthropic-ai/claude-code/bin/claude.exe",),
                                    known_js_relpaths=("@anthropic-ai/claude-code/cli.js",))
