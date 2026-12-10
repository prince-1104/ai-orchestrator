"""Operator-issued *write* authorization (separate from, and never implied by, analysis sessions).

A write session binds: one repository, one approved base commit, providers, execution modes, file boundaries,
protected paths, maximum attempts, maximum concurrency, expiry, a per-hour call budget and the verification
profiles the operator approved. Rows are created only by the operator CLI (``mcp-auth grant-write``); this
module's *mutating* functions are never reachable from an MCP tool, and the service layer only calls the
read/consume functions (``require``, ``reserve_attempt``, ``refund_attempt``).

Limitation (documented, unavoidable): any process running as the same OS user can edit the SQLite file. This
is an operator speed-bump against an automated model, not a cryptographic boundary.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from ..clock import Clock, iso, parse_ts
from ..mcp_server.authorization import AuthorizationDenied
from .paths import match, norm_rel
from .tasks import EngStore, Subtask, WRITE_MODES

WRITE_PROVIDERS = ("cursor", "antigravity")
MAX_SESSION_MINUTES = 120
MAX_SESSION_ATTEMPTS = 6
MAX_CONCURRENCY = 2


def covers(session_pattern: str, task_pattern: str) -> bool:
    """Is every path the task pattern can match inside the session pattern? (conservative)"""
    if session_pattern == task_pattern or session_pattern in ("**", "**/*"):
        return True
    t_prefix = []
    for seg in task_pattern.split("/"):
        if any(c in seg for c in "*?"):
            break
        t_prefix.append(seg)
    if task_pattern == "/".join(t_prefix):                     # task pattern is a literal path
        return match(session_pattern, task_pattern)
    if session_pattern.endswith("/**"):
        root = session_pattern[:-3].split("/")
        return t_prefix[:len(root)] == root and not any(c in "".join(root) for c in "*?")
    return False


class WriteAuthorizer:
    def __init__(self, store: EngStore, clock: Clock):
        self.store, self.clock = store, clock

    # ---------------------------------------------------------------- operator-only mutations
    def create_session(self, *, repo: str, base_commit: str, providers: list[str], modes: list[str],
                       allowed_paths: list[str], protected_paths: list[str], max_attempts: int, max_concurrency: int,
                       max_calls_per_hour: int, verification_profiles: list[str], minutes: float,
                       task_ids: list[str] | None = None, note: str | None = None,
                       canary: bool = False) -> dict[str, Any]:
        bad = [p for p in providers if p not in WRITE_PROVIDERS]
        if not providers or bad:
            raise AuthorizationDenied("provider_not_permitted", f"providers must be a non-empty subset of {list(WRITE_PROVIDERS)}")
        badm = [m for m in modes if m not in WRITE_MODES]
        if not modes or badm:
            raise AuthorizationDenied("mode_not_permitted", f"write modes must be a non-empty subset of {sorted(WRITE_MODES)}")
        if not 0 < minutes <= MAX_SESSION_MINUTES:
            raise AuthorizationDenied("session_too_long", f"minutes must be in (0, {MAX_SESSION_MINUTES}]")
        if not 1 <= max_attempts <= MAX_SESSION_ATTEMPTS:
            raise AuthorizationDenied("too_many_attempts", f"max attempts must be 1..{MAX_SESSION_ATTEMPTS}")
        if not 1 <= max_concurrency <= MAX_CONCURRENCY:
            raise AuthorizationDenied("concurrency_too_high", f"max concurrency must be 1..{MAX_CONCURRENCY}")
        if not allowed_paths:
            raise AuthorizationDenied("boundary_required", "at least one allowed path boundary is required")
        if not verification_profiles:
            raise AuthorizationDenied("profile_required", "approve at least one verification profile")
        if canary and (len(providers) != 1 or max_attempts != 1 or max_concurrency != 1 or not task_ids):
            raise AuthorizationDenied("canary_scope", "a canary session needs exactly one provider, one attempt, "
                                                      "concurrency 1 and an explicit task id")
        allowed = [norm_rel(p) for p in allowed_paths]
        protected = [norm_rel(p) for p in protected_paths]
        now = self.clock.now()
        sid = "ws-" + uuid.uuid4().hex[:16]
        row = {"session_id": sid, "repo": repo, "base_commit": base_commit, "providers": sorted(providers),
               "modes": sorted(modes), "allowed_paths": allowed, "protected_paths": protected,
               "max_attempts": max_attempts, "attempts_used": 0, "max_concurrency": max_concurrency,
               "max_calls_per_hour": max_calls_per_hour, "verification_profiles": sorted(verification_profiles),
               "task_ids": sorted(task_ids) if task_ids else None, "created_at": iso(now),
               "expires_at": iso(now + timedelta(minutes=minutes)), "revoked_at": None, "note": note,
               "canary": bool(canary)}
        with self.store.db.tx() as c:
            c.execute("INSERT INTO eng_write_sessions(session_id, repo, base_commit, providers, modes, allowed_paths, "
                      "protected_paths, max_attempts, max_concurrency, max_calls_per_hour, verification_profiles, "
                      "task_ids, created_at, expires_at, note, canary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, repo, base_commit, json.dumps(row["providers"]), json.dumps(row["modes"]),
                       json.dumps(allowed), json.dumps(protected), max_attempts, max_concurrency, max_calls_per_hour,
                       json.dumps(row["verification_profiles"]), json.dumps(row["task_ids"]) if row["task_ids"] else None,
                       row["created_at"], row["expires_at"], note, 1 if canary else 0))
        return row

    def revoke(self, session_id: str | None = None) -> int:
        with self.store.db.tx() as c:
            if session_id:
                return c.execute("UPDATE eng_write_sessions SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
                                 (self.store.now(), session_id)).rowcount
            return c.execute("UPDATE eng_write_sessions SET revoked_at=? WHERE revoked_at IS NULL",
                             (self.store.now(),)).rowcount

    def record_canary(self, provider: str, evidence: str, cli_version: str | None = None) -> None:
        if provider not in WRITE_PROVIDERS:
            raise AuthorizationDenied("provider_not_permitted", provider)
        with self.store.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO eng_write_canary(provider, passed_at, evidence, cli_version) "
                      "VALUES (?,?,?,?)", (provider, self.store.now(), evidence[:500], cli_version))

    def clear_canary(self, provider: str) -> int:
        with self.store.db.tx() as c:
            return c.execute("DELETE FROM eng_write_canary WHERE provider=?", (provider,)).rowcount

    # ---------------------------------------------------------------- read / consume
    @staticmethod
    def _row(r) -> dict[str, Any]:
        d = dict(r)
        for k in ("providers", "modes", "allowed_paths", "protected_paths", "verification_profiles"):
            d[k] = json.loads(d[k])
        d["task_ids"] = json.loads(d["task_ids"]) if d["task_ids"] else None
        d["canary"] = bool(d.get("canary"))
        return d

    def sessions(self, active_only: bool = False) -> list[dict[str, Any]]:
        with self.store.db.read() as c:
            rows = [self._row(r) for r in c.execute("SELECT * FROM eng_write_sessions ORDER BY created_at DESC LIMIT 100")]
        if active_only:
            now = self.clock.now()
            rows = [r for r in rows if not r["revoked_at"] and parse_ts(r["expires_at"]) > now]
        return rows

    def active(self, session_id: str) -> bool:
        """Still unexpired and unrevoked (polled while a worker runs)."""
        return any(s["session_id"] == session_id for s in self.sessions(active_only=True))

    def canary(self, provider: str) -> dict[str, Any] | None:
        with self.store.db.read() as c:
            r = c.execute("SELECT * FROM eng_write_canary WHERE provider=?", (provider,)).fetchone()
        return dict(r) if r else None

    def calls_last_hour(self, provider: str) -> int:
        since = iso(self.clock.now() - timedelta(hours=1))
        with self.store.db.read() as c:
            return c.execute("SELECT COUNT(*) FROM eng_handles WHERE provider=? AND started_at>=?",
                             (provider, since)).fetchone()[0]

    def problem(self, s: dict[str, Any], *, repo: str, task: Subtask, provider: str | None, base_commit: str) -> str | None:
        if s["revoked_at"]:
            return "write_session_revoked"
        if parse_ts(s["expires_at"]) <= self.clock.now():
            return "write_session_expired"
        if s["repo"] != repo:
            return "write_session_repo_mismatch"
        if s["base_commit"] != base_commit:
            return "write_session_base_commit_mismatch"
        if task.execution_mode not in s["modes"]:
            return "write_session_mode_mismatch"
        if provider is not None and provider not in s["providers"]:
            return "provider_not_authorized"
        if s["task_ids"] is not None and task.task_id not in s["task_ids"] and task.parent_id not in s["task_ids"]:
            return "task_not_in_write_session_scope"
        if s["attempts_used"] >= s["max_attempts"]:
            return "write_session_attempts_exhausted"
        if task.verification_profile not in s["verification_profiles"]:
            return "verification_profile_not_approved"
        for p in task.allowed_paths:
            if not any(covers(sp, p) for sp in s["allowed_paths"]):
                return "allowed_paths_exceed_session_boundary"
        return None

    def require(self, *, repo: str, task: Subtask, provider: str | None, base_commit: str) -> dict[str, Any]:
        """Return a still-valid session covering this exact request, or raise AuthorizationDenied. Called again
        immediately before every live execution (authorization is never cached)."""
        problems: list[str] = []
        for s in self.sessions():
            p = self.problem(s, repo=repo, task=task, provider=provider, base_commit=base_commit)
            if p is None:
                return s
            if p != "write_session_repo_mismatch":
                problems.append(p)
        for code in ("write_session_base_commit_mismatch", "allowed_paths_exceed_session_boundary",
                     "verification_profile_not_approved", "write_session_attempts_exhausted",
                     "task_not_in_write_session_scope", "provider_not_authorized", "write_session_mode_mismatch",
                     "write_session_expired", "write_session_revoked"):
            if code in problems:
                raise AuthorizationDenied(code, _DETAIL.get(code, code))
        raise AuthorizationDenied("no_write_session", _DETAIL["no_write_session"])

    def reserve_attempt(self, session_id: str) -> bool:
        """Atomically consume one attempt from a still-valid session (re-checks expiry/revocation in the same tx)."""
        with self.store.db.tx() as c:
            r = c.execute("SELECT * FROM eng_write_sessions WHERE session_id=?", (session_id,)).fetchone()
            if (r is None or r["revoked_at"] or parse_ts(r["expires_at"]) <= self.clock.now()
                    or r["attempts_used"] >= r["max_attempts"]):
                return False
            c.execute("UPDATE eng_write_sessions SET attempts_used=attempts_used+1 WHERE session_id=?", (session_id,))
            return True

    def refund_attempt(self, session_id: str) -> None:
        with self.store.db.tx() as c:
            c.execute("UPDATE eng_write_sessions SET attempts_used=MAX(0, attempts_used-1) WHERE session_id=?",
                      (session_id,))


_DETAIL = {
    "no_write_session": "no operator-issued WRITE session covers this repository and task. Analysis sessions never "
                        "imply write permission. The operator can grant one with `python -m orchestrator mcp-auth grant-write`.",
    "write_session_expired": "the operator's write session has expired",
    "write_session_revoked": "the operator revoked the write session",
    "write_session_base_commit_mismatch": "the task base commit differs from the commit the operator approved",
    "write_session_mode_mismatch": "the write session does not permit this execution mode",
    "provider_not_authorized": "the write session does not permit this provider",
    "task_not_in_write_session_scope": "the write session is scoped to other tasks",
    "write_session_attempts_exhausted": "the write session has no attempts left",
    "verification_profile_not_approved": "the task's verification profile was not approved in the write session",
    "allowed_paths_exceed_session_boundary": "the task's allowed_paths extend beyond the operator-approved file boundary",
}
