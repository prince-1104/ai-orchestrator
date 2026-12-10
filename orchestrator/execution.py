"""Safe subprocess execution.

* argv lists only, ``shell=False`` always;
* argument validation (NUL bytes, forbidden flags, cmd.exe metacharacters for shims);
* bounded stdout/stderr capture (excess is drained and discarded, never buffered);
* wall-clock timeout with whole-process-tree termination;
* duration tracking and unique task ids;
* an inter-process lock enforcing ``max_concurrent_workers == 1``.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from .errors import ConcurrencyLimitError, UnsafeArgumentError
from .resolve import IS_WINDOWS, ResolvedCommand

# Flags that grant unrestricted execution, bypass permissions, or redirect billing.
# Matched on the flag name (before any "=value").
FORBIDDEN_FLAGS = frozenset({
    "--force", "-f", "--yolo",
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "--approve-mcps", "--auto-review",
    "--api-key", "--endpoint", "-e", "--header", "-H",
    "--betas", "--max-budget-usd",
    "--remote-agent", "--remote-control", "--cloud", "--teleport",
})
FORBIDDEN_FLAG_VALUES = {
    "--permission-mode": {"bypassPermissions", "acceptEdits", "auto", "dontAsk"},
    "--mode": {"accept-edits", "auto"},
    "--sandbox": {"disabled"},
}
# Characters cmd.exe interprets even inside quotes, plus line breaks.
_CMD_META_RE = re.compile(r'[&|<>^%!"`\r\n()]')

TAIL_BYTES = 64 * 1024


def new_task_id() -> str:
    return f"task-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:12]}"


def validate_args(args: Sequence[str], via_shell: bool, value_flags: Iterable[str] = (),
                  allow_flag_values: Mapping[str, Iterable[str]] | None = None) -> None:
    """Raise UnsafeArgumentError for anything that could escalate or inject.

    ``value_flags`` lists flags whose *next* argument is free text (e.g. a prompt)
    and therefore must not be interpreted as a flag itself.

    ``allow_flag_values`` (Phase 4E writing adapters only) exempts specific *values* of a value-restricted flag,
    e.g. ``{"--mode": {"accept-edits"}}``. Everything else in FORBIDDEN_FLAGS / FORBIDDEN_FLAG_VALUES still applies;
    the default (None) is the unchanged Phase 4A analysis behaviour.
    """
    value_flags = set(value_flags)
    skip_next = False
    for index, arg in enumerate(args):
        if not isinstance(arg, str):
            raise UnsafeArgumentError(f"argument {index} is not a string")
        if "\x00" in arg:
            raise UnsafeArgumentError(f"argument {index} contains a NUL byte")
        if via_shell and _CMD_META_RE.search(arg):
            raise UnsafeArgumentError(
                f"argument {index} contains characters unsafe for a cmd.exe shim; refusing to execute")
        if skip_next:
            skip_next = False
            continue
        if arg.startswith("-"):
            name, _, inline_value = arg.partition("=")
            if name in FORBIDDEN_FLAGS:
                raise UnsafeArgumentError(f"flag {name} is forbidden by harness policy")
            if name in FORBIDDEN_FLAG_VALUES:
                value = inline_value or (args[index + 1] if index + 1 < len(args) else "")
                if value in FORBIDDEN_FLAG_VALUES[name] and value not in set((allow_flag_values or {}).get(name, ())):
                    raise UnsafeArgumentError(f"{name} {value} is forbidden by harness policy")
            if name in value_flags and not inline_value:
                skip_next = True


def validate_prompt(prompt: str, max_chars: int) -> None:
    if not isinstance(prompt, str) or not prompt.strip():
        raise UnsafeArgumentError("prompt must be a non-empty string")
    if "\x00" in prompt:
        raise UnsafeArgumentError("prompt contains a NUL byte")
    if prompt.lstrip().startswith("-"):
        raise UnsafeArgumentError("prompt may not start with '-' (could be parsed as a CLI flag)")
    if len(prompt) > max_chars:
        raise UnsafeArgumentError(f"prompt is {len(prompt)} chars; limit is {max_chars}")


@dataclass
class ProcessResult:
    argv_display: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    launch_error: str | None = None
    tree_killed: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.timed_out and self.launch_error is None and self.exit_code == 0


class _BoundedReader(threading.Thread):
    """Drain a pipe completely, keeping at most ``limit`` bytes."""

    def __init__(self, stream, limit: int):
        super().__init__(daemon=True)
        self.stream, self.limit = stream, limit
        self.chunks: list[bytes] = []
        self.kept = 0
        self.total = 0

    def run(self) -> None:
        try:
            while True:
                chunk = self.stream.read(8192)
                if not chunk:
                    break
                self.total += len(chunk)
                room = self.limit - self.kept
                if room > 0:
                    piece = chunk[:room]
                    self.chunks.append(piece)
                    self.kept += len(piece)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.stream.close()
            except OSError:
                pass

    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", errors="replace")

    @property
    def truncated(self) -> bool:
        return self.total > self.kept


def kill_process_tree(proc: subprocess.Popen) -> bool:
    """Terminate ``proc`` and all of its descendants. Returns True if a kill was issued."""
    if proc.poll() is not None:
        return False
    if IS_WINDOWS:
        taskkill = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(taskkill), "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    return True


def run_process(
    command: ResolvedCommand,
    args: Sequence[str],
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    timeout: float,
    max_output_bytes: int = 1_048_576,
    stdin_text: str | None = None,
    value_flags: Iterable[str] = (),
) -> ProcessResult:
    """Run ``command.argv_prefix + args`` safely. Never raises for process failures."""
    validate_args(args, command.via_shell, value_flags)
    argv = list(command.argv_prefix) + list(args)
    display = [Path(argv[0]).name] + [a if len(a) <= 80 else a[:77] + "..." for a in argv[1:]]
    full_env = dict(env)
    full_env.update(command.env)

    kwargs: dict = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True

    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            env=full_env,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
            **kwargs,
        )
    except OSError as exc:
        return ProcessResult(display, None, "", "", time.monotonic() - start,
                             launch_error=f"{type(exc).__name__}: {exc.strerror or exc}")

    out_reader = _BoundedReader(proc.stdout, max_output_bytes)
    err_reader = _BoundedReader(proc.stderr, min(max_output_bytes, TAIL_BYTES * 4))
    out_reader.start()
    err_reader.start()

    if stdin_text is not None:
        def _feed() -> None:
            try:
                proc.stdin.write(stdin_text.encode("utf-8"))
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=_feed, daemon=True).start()

    timed_out = tree_killed = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        tree_killed = kill_process_tree(proc)
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass
    # Grandchildren may keep pipes open after the direct child exits; don't hang on them.
    out_reader.join(timeout=10)
    err_reader.join(timeout=10)
    duration = time.monotonic() - start

    return ProcessResult(
        argv_display=display,
        exit_code=proc.returncode,
        stdout=out_reader.text(),
        stderr=err_reader.text(),
        duration_s=round(duration, 3),
        timed_out=timed_out,
        stdout_truncated=out_reader.truncated,
        stderr_truncated=err_reader.truncated,
        stdout_bytes=out_reader.total,
        stderr_bytes=err_reader.total,
        tree_killed=tree_killed,
    )


class ExecutionLock:
    """Non-blocking inter-process lock. The OS releases it if the holder dies."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = None

    def __enter__(self) -> "ExecutionLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if IS_WINDOWS:
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise ConcurrencyLimitError(
                "another task is already executing (max_concurrent_workers=1)") from None
        self._fh = fh
        return self

    def __exit__(self, *exc) -> None:
        if self._fh is None:
            return
        try:
            if IS_WINDOWS:
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None
