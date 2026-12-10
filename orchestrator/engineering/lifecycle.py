"""Tracked process execution with verified process-tree ownership and cancellation.

Windows: every worker is started suspended, assigned to a dedicated Job Object configured with
``KILL_ON_JOB_CLOSE`` and only then resumed, so no descendant can escape before it is owned. Termination is
``TerminateJobObject`` and is *confirmed* by querying the job's active-process count (not by trusting a kill
call). Closing the job handle (server exit or crash) kills any remaining members.
POSIX (not the target platform): a new session / process group, ``killpg``, confirmed by probing the group.

The caller must not release a concurrency reservation until ``termination_confirmed`` is True.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from ..execution import TAIL_BYTES, _BoundedReader, validate_args
from ..resolve import ResolvedCommand

IS_WINDOWS = os.name == "nt"
CONFIRM_TIMEOUT_S = 15.0

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    CREATE_SUSPENDED = 0x00000004
    _JOB_KILL_ON_CLOSE = 0x00002000
    _EXTENDED_LIMIT_CLASS, _ACCOUNTING_CLASS = 9, 1

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _EXT_LIMIT(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BASIC_LIMIT), ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _ACCOUNTING(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.c_void_p]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                     ctypes.c_void_p]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]


class JobObject:
    """Windows Job Object owning one worker process tree."""

    def __init__(self, name: str):
        if not IS_WINDOWS:
            raise OSError("job objects are Windows-only")
        self.name = name
        self.handle = _k32.CreateJobObjectW(None, name)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _EXT_LIMIT()
        info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
        if not _k32.SetInformationJobObject(self.handle, _EXTENDED_LIMIT_CLASS, ctypes.byref(info),
                                            ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            _k32.CloseHandle(self.handle)
            raise OSError(err, "SetInformationJobObject failed")
        self._closed = False

    def assign(self, process_handle: int) -> None:
        if not _k32.AssignProcessToJobObject(self.handle, wintypes.HANDLE(process_handle)):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")

    def active_processes(self) -> int | None:
        if self._closed:
            return 0
        acc = _ACCOUNTING()
        if not _k32.QueryInformationJobObject(self.handle, _ACCOUNTING_CLASS, ctypes.byref(acc),
                                              ctypes.sizeof(acc), None):
            return None
        return int(acc.ActiveProcesses)

    def terminate(self) -> None:
        if not self._closed:
            _k32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            _k32.CloseHandle(self.handle)


def process_identity(pid: int) -> str | None:
    """``pid:creationtime`` so a recycled pid is never mistaken for the original worker."""
    if not pid:
        return None
    if IS_WINDOWS:
        h = _k32.OpenProcess(0x1000, False, pid)
        if not h:
            return None
        try:
            c, e, k, u = (ctypes.c_uint64() for _ in range(4))
            if _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
                return f"{pid}:{c.value}"
        finally:
            _k32.CloseHandle(h)
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return f"{pid}:{stat[19]}"
    except (OSError, IndexError):
        return None


def identity_alive(identity: str | None) -> bool:
    if not identity:
        return False
    pid = int(identity.split(":")[0])
    return process_identity(pid) == identity


def kill_identity(identity: str | None) -> bool:
    """Best-effort tree kill of a *recorded* process (crash recovery, no live handle). Verifies identity first."""
    if not identity_alive(identity):
        return True
    pid = int(identity.split(":")[0])
    if IS_WINDOWS:
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        import signal

        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.monotonic() + CONFIRM_TIMEOUT_S
    while time.monotonic() < deadline:
        if not identity_alive(identity):
            return True
        time.sleep(0.1)
    return not identity_alive(identity)


# ------------------------------------------------------------------------------------ handles
@dataclass
class ExecutionHandle:
    task_id: str
    attempt_id: str
    pid: int | None = None
    identity: str | None = None
    job_name: str | None = None
    started_at: str = ""
    timeout_s: float = 0.0
    worktree: str | None = None
    cancel_status: str = "none"          # none | requested | confirmed | unconfirmed
    cancel_reason: str | None = None
    _proc: subprocess.Popen | None = field(default=None, repr=False)
    _job: "JobObject | None" = field(default=None, repr=False)
    _cancel = None

    def __post_init__(self) -> None:
        self._cancel = threading.Event()

    @property
    def cancel_requested(self) -> bool:
        return self._cancel.is_set()

    def request_cancel(self, reason: str) -> None:
        if not self._cancel.is_set():
            self.cancel_reason = reason
            self.cancel_status = "requested"
            self._cancel.set()

    # termination ---------------------------------------------------------------------------
    def terminate(self) -> bool:
        """Kill the whole tree; True only when the tree is *confirmed* gone."""
        proc = self._proc
        if proc is None:
            return True
        if IS_WINDOWS and self._job is not None:
            self._job.terminate()
        elif IS_WINDOWS:
            kill_identity(self.identity)
        else:
            import signal

            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        deadline = time.monotonic() + CONFIRM_TIMEOUT_S
        while time.monotonic() < deadline:
            if self._tree_gone():
                return True
            time.sleep(0.05)
        return self._tree_gone()

    def _tree_gone(self) -> bool:
        proc = self._proc
        if proc is None:
            return True
        if proc.poll() is None:
            return False
        if IS_WINDOWS and self._job is not None:
            n = self._job.active_processes()
            return n == 0                # None (query failed) is NOT confirmation
        if not IS_WINDOWS:
            try:
                os.killpg(proc.pid, 0)
                return False
            except OSError:
                return True
        return True


class ProcessRegistry:
    """In-process index of live handles (cancel by task id, shutdown of everything)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_task: dict[str, ExecutionHandle] = {}

    def add(self, h: ExecutionHandle) -> None:
        with self._lock:
            self._by_task[h.task_id] = h

    def remove(self, h: ExecutionHandle) -> None:
        with self._lock:
            if self._by_task.get(h.task_id) is h:
                del self._by_task[h.task_id]

    def get(self, task_id: str) -> ExecutionHandle | None:
        with self._lock:
            return self._by_task.get(task_id)

    def live(self) -> list[ExecutionHandle]:
        with self._lock:
            return list(self._by_task.values())

    def cancel(self, task_id: str, reason: str) -> bool:
        h = self.get(task_id)
        if h is None:
            return False
        h.request_cancel(reason)
        return True

    def cancel_all(self, reason: str) -> int:
        hs = self.live()
        for h in hs:
            h.request_cancel(reason)
        return len(hs)


# ------------------------------------------------------------------------------------ execution
@dataclass
class TrackedResult:
    argv_display: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    cancelled: bool = False
    cancel_reason: str | None = None
    termination_confirmed: bool = True
    launch_error: str | None = None
    stdout_truncated: bool = False
    stdout_bytes: int = 0
    orphans_terminated: bool = False

    @property
    def ok(self) -> bool:
        return (not self.timed_out and not self.cancelled and self.launch_error is None and self.exit_code == 0
                and self.termination_confirmed)


def run_tracked(command: ResolvedCommand, args: Sequence[str], *, cwd: str | os.PathLike[str], env: Mapping[str, str],
                timeout: float, handle: ExecutionHandle, max_output_bytes: int = 1_048_576,
                value_flags: Iterable[str] = (), allow_flag_values: Mapping[str, Iterable[str]] | None = None,
                validate: bool = True,
                on_started: Callable[[ExecutionHandle], None] | None = None,
                heartbeat: Callable[[ExecutionHandle], None] | None = None,
                heartbeat_every: float = 5.0, clock: Callable[[], float] = time.monotonic) -> TrackedResult:
    if validate:       # operator-approved verification argv skips the provider-flag policy (NUL is checked at load)
        validate_args(args, command.via_shell, value_flags, allow_flag_values=allow_flag_values)
    argv = list(command.argv_prefix) + list(args)
    display = [Path(argv[0]).name] + [a if len(a) <= 80 else a[:77] + "..." for a in argv[1:]]
    full_env = dict(env)
    full_env.update(command.env)
    job: JobObject | None = None
    flags, kwargs = 0, {}
    if IS_WINDOWS:
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0) | CREATE_SUSPENDED)
        try:
            job = JobObject(f"orch-{handle.attempt_id}-{os.getpid()}")
        except OSError as exc:
            return TrackedResult(display, None, "", "", 0.0, launch_error=f"job object unavailable: {exc}",
                                 termination_confirmed=True)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    start = clock()
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=full_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, shell=False, **kwargs)
    except OSError as exc:
        if job:
            job.close()
        return TrackedResult(display, None, "", "", clock() - start,
                             launch_error=f"{type(exc).__name__}: {exc.strerror or exc}")
    handle._proc, handle._job = proc, job
    handle.pid = proc.pid
    handle.job_name = job.name if job else f"pgid:{proc.pid}"
    handle.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    handle.timeout_s = timeout
    handle.identity = process_identity(proc.pid)
    if IS_WINDOWS:
        try:
            job.assign(int(proc._handle))                # type: ignore[union-attr,attr-defined]
        except OSError as exc:
            proc.kill()
            job.close()                                  # type: ignore[union-attr]
            return TrackedResult(display, None, "", "", clock() - start,
                                 launch_error=f"could not bind process to job object: {exc}")
    if on_started:
        on_started(handle)                               # persisted BEFORE the worker runs a single instruction
    if IS_WINDOWS:
        _ntdll.NtResumeProcess(wintypes.HANDLE(int(proc._handle)))     # type: ignore[attr-defined]
    out_r = _BoundedReader(proc.stdout, max_output_bytes)
    err_r = _BoundedReader(proc.stderr, min(max_output_bytes, TAIL_BYTES * 4))
    out_r.start()
    err_r.start()

    timed_out = cancelled = False
    deadline, last_beat = start + timeout, start
    while True:
        try:
            proc.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            pass
        now = clock()
        if handle.cancel_requested:
            cancelled = True
            break
        if now >= deadline:
            timed_out = True
            break
        if heartbeat and now - last_beat >= heartbeat_every:
            last_beat = now
            heartbeat(handle)
    confirmed = True
    orphans = False
    if timed_out or cancelled:
        confirmed = handle.terminate()
        handle.cancel_status = "confirmed" if confirmed else "unconfirmed"
    else:
        # Normal exit: stray descendants (daemonised helpers) must not outlive the attempt.
        if IS_WINDOWS and job is not None:
            n = job.active_processes()
            if n != 0:
                orphans = True
                confirmed = handle.terminate()
        elif not IS_WINDOWS:
            confirmed = handle.terminate()
    out_r.join(timeout=10)
    err_r.join(timeout=10)
    if job is not None and confirmed:
        job.close()
    return TrackedResult(
        argv_display=display, exit_code=proc.returncode, stdout=out_r.text(), stderr=err_r.text(),
        duration_s=round(clock() - start, 3), timed_out=timed_out, cancelled=cancelled,
        cancel_reason=handle.cancel_reason, termination_confirmed=confirmed, stdout_truncated=out_r.truncated,
        stdout_bytes=out_r.total, orphans_terminated=orphans)
