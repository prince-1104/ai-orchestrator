"""Bounded, hook-free Git invocation. argv lists only, ``shell=False``, scrubbed environment."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

GIT_TIMEOUT_S = 60
MAX_OUT = 4 * 1024 * 1024
IDENTITY = ("-c", "user.name=ai-orchestrator", "-c", "user.email=ai-orchestrator@localhost",
            "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false")


class GitError(Exception):
    def __init__(self, message: str, code: int | None = None, stderr: str = ""):
        super().__init__(message)
        self.code, self.stderr = code, stderr


@dataclass
class GitResult:
    code: int
    out: str
    err: str


_EMPTY_HOOKS: Path | None = None


def empty_hooks_dir() -> str:
    """A permanently empty directory used as core.hooksPath so no repository hook can ever run."""
    global _EMPTY_HOOKS
    if _EMPTY_HOOKS is None or not _EMPTY_HOOKS.is_dir():
        _EMPTY_HOOKS = Path(tempfile.mkdtemp(prefix="orch-nohooks-"))
    return str(_EMPTY_HOOKS)


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")
           and not re.search(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", k, re.I)}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_ASKPASS="echo", GCM_INTERACTIVE="never",
               LC_ALL="C")
    return env


def git(repo: str | os.PathLike[str], args: Sequence[str], *, timeout: float = GIT_TIMEOUT_S, check: bool = True,
        identity: bool = False) -> GitResult:
    exe = shutil.which("git")
    if not exe:
        raise GitError("git executable not found")
    argv = [exe, "-C", str(repo), "-c", f"core.hooksPath={empty_hooks_dir()}", "-c", "core.fsmonitor=false",
            "-c", "core.quotepath=false", "-c", "protocol.ext.allow=never", "-c", "core.pager=cat"]
    if identity:
        argv += list(IDENTITY)
    argv += list(args)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=_env(), creationflags=flags, shell=False)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {args[0]} timed out after {timeout}s") from None
    except OSError as exc:
        raise GitError(f"git could not start: {exc}") from None
    out = p.stdout[:MAX_OUT].decode("utf-8", "replace")
    err = p.stderr[:65536].decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise GitError(f"git {args[0]} failed ({p.returncode}): {err.strip()[:300]}", p.returncode, err)
    return GitResult(p.returncode, out, err)


def porcelain(repo: str | os.PathLike[str], *, ignored: bool = False) -> list[tuple[str, str]]:
    """(status, path) pairs including untracked (and optionally ignored) files."""
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if ignored:
        args.append("--ignored=matching")
    raw = git(repo, args).out
    items, parts, i = [], raw.split("\0"), 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        status, path = e[:2], e[3:]
        if status[0] in "RC":
            i += 1                      # rename/copy source path follows
        items.append((status, path))
    return items
