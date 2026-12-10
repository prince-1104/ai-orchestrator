"""Deterministic verification profiles and the verification engine.

Commands come ONLY from operator-approved configuration (``config/verification.local.json`` /
``config/verification.json``, themselves protected paths). A task names a profile; it can never supply,
append or alter a command. Commands run with ``shell=False`` in the task worktree, in a scrubbed environment
(no API keys, tokens or gateway variables), bounded in time and output, and are tree-killed on timeout.

Generated code is untrusted: running its tests *executes it with the operator's OS permissions*. A profile is
a mechanical check, never proof of correctness or security. Results therefore keep four levels apart:
implementation_completed, mechanical_verification_passed, semantic_review_required, integration_approved.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..billing import build_child_env, is_forbidden_env_name
from ..config import PROJECT_ROOT
from ..errors import ConfigError
from ..redaction import redact
from ..resolve import ResolvedCommand
from .lifecycle import ExecutionHandle, run_tracked

VERIFICATION_ENV_VAR = "ORCHESTRATOR_VERIFICATION_CONFIG"
DEFAULT_PATHS = (PROJECT_ROOT / "config" / "verification.local.json", PROJECT_ROOT / "config" / "verification.json")
KINDS = ("test", "lint", "typecheck", "build", "custom")
MAX_COMMANDS = 8
MAX_TIMEOUT_S = 1800
TAIL_CHARS = 1500


@dataclass(frozen=True)
class VerificationCommand:
    id: str
    kind: str
    argv: tuple[str, ...]
    timeout_s: float
    required: bool = True


@dataclass(frozen=True)
class VerificationProfile:
    name: str
    description: str
    commands: tuple[VerificationCommand, ...]
    env: Mapping[str, str]


def load_profiles(path: str | os.PathLike[str] | None = None) -> dict[str, VerificationProfile]:
    chosen: Path | None = Path(path) if path else None
    if chosen is None and os.environ.get(VERIFICATION_ENV_VAR):
        chosen = Path(os.environ[VERIFICATION_ENV_VAR])
    if chosen is None:
        chosen = next((p for p in DEFAULT_PATHS if p.is_file()), None)
    if chosen is None:
        return {}
    try:
        raw = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"verification config {chosen}: {exc}") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
        raise ConfigError("verification config must contain a 'profiles' object")
    out: dict[str, VerificationProfile] = {}
    for name, p in raw["profiles"].items():
        if not re.fullmatch(r"[A-Za-z0-9._\-]{1,64}", name):
            raise ConfigError(f"verification profile name {name!r} is invalid")
        cmds = p.get("commands")
        if not isinstance(cmds, list) or not 1 <= len(cmds) <= MAX_COMMANDS:
            raise ConfigError(f"profile {name}: commands must be a list of 1..{MAX_COMMANDS}")
        built, seen = [], set()
        for c in cmds:
            argv = c.get("argv")
            if (not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a and "\x00" not in a
                                                                  for a in argv)):
                raise ConfigError(f"profile {name}: each command needs a non-empty argv list of strings")
            cid, kind = c.get("id"), c.get("kind", "custom")
            if not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9._\-]{1,40}", cid) or cid in seen:
                raise ConfigError(f"profile {name}: command ids must be unique short names")
            if kind not in KINDS:
                raise ConfigError(f"profile {name}: kind must be one of {list(KINDS)}")
            t = c.get("timeout_seconds", 300)
            if isinstance(t, bool) or not isinstance(t, (int, float)) or not 1 <= t <= MAX_TIMEOUT_S:
                raise ConfigError(f"profile {name}: timeout_seconds must be 1..{MAX_TIMEOUT_S}")
            seen.add(cid)
            built.append(VerificationCommand(cid, kind, tuple(argv), float(t), bool(c.get("required", True))))
        env = p.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str) or
                                            is_forbidden_env_name(k) for k, v in env.items()):
            raise ConfigError(f"profile {name}: env must map names to strings and may not carry credentials")
        out[name] = VerificationProfile(name, str(p.get("description", ""))[:200], tuple(built), dict(env))
    return out


def _resolve(argv: tuple[str, ...]) -> list[str]:
    head = sys.executable if argv[0] == "{python}" else argv[0]
    if not os.path.isabs(head):
        found = shutil.which(head)
        if not found:
            raise FileNotFoundError(head)
        head = found
    return [head, *argv[1:]]


def run_profile(profile: VerificationProfile, worktree: str, *, task_id: str, max_output: int = 262144,
                clock_factory=None) -> dict[str, Any]:
    """Run every command of the profile in ``worktree``. Never raises for command failures."""
    results: list[dict[str, Any]] = []
    env = build_child_env(extra=profile.env, passthrough=())
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.setdefault("CI", "1")
    all_ok = True
    for cmd in profile.commands:
        h = ExecutionHandle(task_id, f"{task_id}-v-{cmd.id}")
        try:
            prefix = _resolve(cmd.argv)
        except FileNotFoundError as exc:
            results.append({"id": cmd.id, "kind": cmd.kind, "status": "error", "required": cmd.required,
                            "detail": f"executable not found: {exc}"})
            all_ok = all_ok and not cmd.required
            continue
        rc = ResolvedCommand([prefix[0]], None, prefix[0], "override")
        res = run_tracked(rc, prefix[1:], cwd=worktree, env=env, timeout=cmd.timeout_s, handle=h,
                          max_output_bytes=max_output, validate=False)
        status = ("timeout" if res.timed_out else "error" if res.launch_error else
                  "passed" if res.exit_code == 0 and res.termination_confirmed else "failed")
        tail = redact((res.stderr + "\n" + res.stdout).strip())[-TAIL_CHARS:]
        results.append({"id": cmd.id, "kind": cmd.kind, "status": status, "required": cmd.required,
                        "exit_code": res.exit_code, "duration_s": res.duration_s, "output_tail": tail,
                        "termination_confirmed": res.termination_confirmed})
        if cmd.required and status != "passed":
            all_ok = False
    return {"profile": profile.name, "commands": results, "all_required_passed": all_ok}
