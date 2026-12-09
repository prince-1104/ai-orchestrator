"""Local execution budgets (hard safety limits, NOT official subscription limits).

Every delegated inference attempt must hold a *reservation* before the provider CLI is
started. Reservations are created inside one ``BEGIN IMMEDIATE`` SQLite transaction that
also checks every limit, so concurrent processes cannot jointly exceed a budget.

* Discovery, health and usage queries never reserve anything and never count.
* A reservation counts as soon as it is made. It stops counting only when it is explicitly
  *released* because the provider was provably never started.
* A holder that crashes leaves a ``running`` row. When its heartbeat is older than
  ``max_seconds + grace`` (or its pid is gone on this host) the row becomes ``expired``; it
  keeps counting (we cannot know what the provider did) and the owning task is flagged for
  operator review rather than replayed.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable

from .clock import Clock, SystemClock, iso, parse_ts
from .procutil import pid_alive as _pid_alive
from .state import StateDB

MIN_ATTEMPT_SECONDS = 10.0


@dataclass(frozen=True)
class BudgetSettings:
    max_concurrent_workers: int = 1
    max_attempts_per_task: int = 2
    max_calls_per_provider_per_hour: int = 6
    max_calls_per_provider_per_day: int = 20
    max_attempt_seconds: float = 300.0
    max_task_seconds: float = 600.0
    unknown_quota_calls_per_hour: int = 2
    unknown_quota_calls_per_day: int = 5
    stale_reservation_grace_seconds: float = 120.0

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class BudgetDenied(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code, self.detail = code, detail


@dataclass
class Reservation:
    attempt_id: str
    task_id: str
    provider: str
    max_seconds: float


class BudgetManager:
    def __init__(self, db: StateDB, clock: Clock | None = None, settings: BudgetSettings | None = None,
                 pid_alive: Callable[[int | None], bool] = _pid_alive, host: str | None = None):
        self.db = db
        self.clock = clock or SystemClock()
        self.s = settings or BudgetSettings()
        self.pid_alive = pid_alive
        self.host = host or socket.gethostname()

    # ------------------------------------------------------------ crash recovery
    def _expire_stale(self, c) -> list[str]:
        now = self.clock.now()
        expired = []
        for r in c.execute("SELECT * FROM reservations WHERE state IN ('reserved','running')").fetchall():
            age = (now - parse_ts(r["heartbeat_at"])).total_seconds()
            limit = (r["max_seconds"] or self.s.max_attempt_seconds) + self.s.stale_reservation_grace_seconds
            dead = r["host"] == self.host and r["pid"] is not None and not self.pid_alive(r["pid"])
            if age > limit or dead:
                c.execute("UPDATE reservations SET state='expired', finished_at=? WHERE attempt_id=?",
                          (iso(now), r["attempt_id"]))
                expired.append(r["attempt_id"])
        return expired

    def recover(self) -> list[dict[str, Any]]:
        """Expire stale reservations; return all expired ones (for interrupted-task handling)."""
        with self.db.tx() as c:
            self._expire_stale(c)
            return [dict(r) for r in c.execute(
                "SELECT attempt_id, task_id, provider, created_at FROM reservations WHERE state='expired'")]

    # ------------------------------------------------------------ accounting
    def _counts(self, c, provider: str, unknown_only: bool = False) -> tuple[int, int]:
        now = self.clock.now()
        extra = " AND unknown_quota=1" if unknown_only else ""
        q = ("SELECT COUNT(*) FROM reservations WHERE provider=? AND counted=1 AND created_at>=?" + extra)
        hour = c.execute(q, (provider, iso(now - timedelta(hours=1)))).fetchone()[0]
        day = c.execute(q, (provider, iso(now - timedelta(days=1)))).fetchone()[0]
        return hour, day

    def _task_usage(self, c, task_id: str) -> tuple[int, float]:
        now = self.clock.now()
        n, secs = 0, 0.0
        for r in c.execute("SELECT * FROM reservations WHERE task_id=? AND state!='released'", (task_id,)):
            n += 1
            if r["duration_s"] is not None:
                secs += r["duration_s"]
            else:   # running or expired: assume the full elapsed time since it started
                end = parse_ts(r["finished_at"]) if r["finished_at"] else now
                secs += max(0.0, (end - parse_ts(r["created_at"])).total_seconds())
        return n, secs

    def preview(self, provider: str, task_id: str | None = None, unknown_quota: bool = False) -> dict[str, Any]:
        """Read-only budget view (used by dry-run): never reserves, never counts."""
        with self.db.read() as c:
            hour, day = self._counts(c, provider)
            u_hour, u_day = self._counts(c, provider, unknown_only=True)
            running = c.execute("SELECT COUNT(*) FROM reservations WHERE state IN ('reserved','running')").fetchone()[0]
            t_n, t_secs = self._task_usage(c, task_id) if task_id else (0, 0.0)
        s = self.s
        out = {
            "provider": provider, "limits_are": "local safety budgets, not official subscription limits",
            "calls_last_hour": hour, "max_calls_per_hour": s.max_calls_per_provider_per_hour,
            "calls_last_24h": day, "max_calls_per_day": s.max_calls_per_provider_per_day,
            "running_workers": running, "max_concurrent_workers": s.max_concurrent_workers,
            "task_attempts_used": t_n, "max_attempts_per_task": s.max_attempts_per_task,
            "task_seconds_used": round(t_secs, 1), "max_task_seconds": s.max_task_seconds,
            "max_attempt_seconds": s.max_attempt_seconds,
            "hourly_utilization": round(hour / s.max_calls_per_provider_per_hour, 3),
            "daily_utilization": round(day / s.max_calls_per_provider_per_day, 3),
        }
        if unknown_quota:
            out.update(unknown_quota_calls_last_hour=u_hour, max_unknown_quota_calls_per_hour=s.unknown_quota_calls_per_hour,
                       unknown_quota_calls_last_24h=u_day, max_unknown_quota_calls_per_day=s.unknown_quota_calls_per_day)
        denial = self._would_deny(out, unknown_quota)
        out["would_be_denied"] = denial
        return out

    def _would_deny(self, v: dict[str, Any], unknown: bool) -> dict[str, str] | None:
        s = self.s
        if v["running_workers"] >= s.max_concurrent_workers:
            return {"code": "concurrency", "detail": f"{v['running_workers']} worker(s) already running"}
        if v["task_attempts_used"] >= s.max_attempts_per_task:
            return {"code": "task_attempts", "detail": f"task already used {v['task_attempts_used']} attempt(s)"}
        if s.max_task_seconds - v["task_seconds_used"] < MIN_ATTEMPT_SECONDS:
            return {"code": "task_duration", "detail": "aggregate task duration budget exhausted"}
        if v["calls_last_hour"] >= s.max_calls_per_provider_per_hour:
            return {"code": "hourly_calls", "detail": f"{v['calls_last_hour']} calls in the last hour"}
        if v["calls_last_24h"] >= s.max_calls_per_provider_per_day:
            return {"code": "daily_calls", "detail": f"{v['calls_last_24h']} calls in the last 24h"}
        if unknown:
            if v["unknown_quota_calls_last_hour"] >= s.unknown_quota_calls_per_hour:
                return {"code": "unknown_quota_hourly", "detail": "unknown-quota hourly request budget used"}
            if v["unknown_quota_calls_last_24h"] >= s.unknown_quota_calls_per_day:
                return {"code": "unknown_quota_daily", "detail": "unknown-quota daily request budget used"}
        return None

    # ------------------------------------------------------------ reservation lifecycle
    def reserve(self, task_id: str, attempt_id: str, provider: str, quota_groups: list[str] | None = None,
                unknown_quota: bool = False, pid: int | None = None) -> Reservation:
        """Atomically check every limit and record the reservation, or raise BudgetDenied."""
        now = self.clock.now()
        with self.db.tx() as c:
            self._expire_stale(c)
            hour, day = self._counts(c, provider)
            u_hour, u_day = self._counts(c, provider, unknown_only=True)
            running = c.execute("SELECT COUNT(*) FROM reservations WHERE state IN ('reserved','running')").fetchone()[0]
            t_n, t_secs = self._task_usage(c, task_id)
            view = {"running_workers": running, "task_attempts_used": t_n, "task_seconds_used": t_secs,
                    "calls_last_hour": hour, "calls_last_24h": day, "unknown_quota_calls_last_hour": u_hour,
                    "unknown_quota_calls_last_24h": u_day}
            denial = self._would_deny(view, unknown_quota)
            if denial:
                raise BudgetDenied(denial["code"], denial["detail"])
            max_seconds = min(self.s.max_attempt_seconds, self.s.max_task_seconds - t_secs)
            c.execute(
                "INSERT INTO reservations(attempt_id, task_id, provider, quota_groups, state, counted, unknown_quota, "
                "created_at, heartbeat_at, pid, host, max_seconds) VALUES (?,?,?,?,'reserved',1,?,?,?,?,?,?)",
                (attempt_id, task_id, provider, ",".join(quota_groups or []), 1 if unknown_quota else 0, iso(now),
                 iso(now), pid if pid is not None else os.getpid(), self.host, max_seconds))
        return Reservation(attempt_id, task_id, provider, max_seconds)

    def mark_running(self, attempt_id: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE reservations SET state='running', heartbeat_at=? WHERE attempt_id=? "
                      "AND state IN ('reserved','running')", (iso(self.clock.now()), attempt_id))

    def heartbeat(self, attempt_id: str) -> None:
        self.mark_running(attempt_id)

    def finish(self, attempt_id: str, duration_s: float | None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE reservations SET state='done', finished_at=?, duration_s=? WHERE attempt_id=? "
                      "AND state IN ('reserved','running','expired')",
                      (iso(self.clock.now()), duration_s if duration_s is not None else 0.0, attempt_id))

    def release(self, attempt_id: str) -> None:
        """The provider was provably never started: the reservation no longer counts."""
        with self.db.tx() as c:
            c.execute("UPDATE reservations SET state='released', counted=0, finished_at=?, duration_s=0 "
                      "WHERE attempt_id=? AND state IN ('reserved','running')", (iso(self.clock.now()), attempt_id))
