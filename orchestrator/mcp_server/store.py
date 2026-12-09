"""MCP-side persistent state (SQLite, separate from the Phase 4C runtime DB).

Holds operator-managed authorization (workspace allowlist, time-limited execution sessions) and the
MCP lifecycle records (routing decisions, idempotent delegation requests). Authorization rows are
written only by the operator CLI (``mcp-auth``); no MCP tool has a code path that writes them.
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..clock import Clock, SystemClock, iso, parse_ts
from ..procutil import pid_alive
from ..state import StateDB

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_workspaces (
  path TEXT PRIMARY KEY, added_at TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS mcp_sessions (
  session_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, providers TEXT NOT NULL, task_ids TEXT,
  mode TEXT NOT NULL, max_attempts INTEGER NOT NULL, attempts_used INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS mcp_decisions (
  decision_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, spec_hash TEXT NOT NULL, workspace TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mcp_executions (
  request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, spec_hash TEXT NOT NULL, session_id TEXT,
  state TEXT NOT NULL, summary TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  pid INTEGER, host TEXT);
"""


class McpStore:
    def __init__(self, path: str | os.PathLike[str], clock: Clock | None = None):
        self.db = StateDB(path)
        with self.db.tx() as c:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    c.execute(stmt)
        self.clock = clock or SystemClock()
        self.stale_s = 900.0           # a 'running' claim older than this is ambiguous (service sets it from settings)

    def now(self) -> str:
        return iso(self.clock.now())

    # ------------------------------------------------------------ workspace allowlist (operator)
    def allow_workspace(self, path: str, note: str | None = None) -> None:
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO mcp_workspaces(path, added_at, note) VALUES (?,?,?)",
                      (path, self.now(), note))

    def revoke_workspace(self, path: str) -> int:
        with self.db.tx() as c:
            return c.execute("DELETE FROM mcp_workspaces WHERE path=?", (path,)).rowcount

    def workspaces(self) -> list[str]:
        with self.db.read() as c:
            return [r["path"] for r in c.execute("SELECT path FROM mcp_workspaces ORDER BY path")]

    # ------------------------------------------------------------ execution sessions (operator)
    def create_session(self, *, workspace: str, providers: list[str], task_ids: list[str] | None, max_attempts: int,
                       minutes: float, note: str | None = None) -> dict[str, Any]:
        sid = "es-" + uuid.uuid4().hex[:16]
        now = self.clock.now()
        row = {"session_id": sid, "workspace": workspace, "providers": sorted(providers),
               "task_ids": sorted(task_ids) if task_ids else None, "mode": "analysis",
               "max_attempts": int(max_attempts), "attempts_used": 0, "created_at": iso(now),
               "expires_at": iso(now + timedelta(minutes=minutes)), "revoked_at": None, "note": note}
        with self.db.tx() as c:
            c.execute("INSERT INTO mcp_sessions(session_id, workspace, providers, task_ids, mode, max_attempts, "
                      "attempts_used, created_at, expires_at, note) VALUES (?,?,?,?,?,?,0,?,?,?)",
                      (sid, workspace, json.dumps(row["providers"]),
                       json.dumps(row["task_ids"]) if row["task_ids"] else None, "analysis", row["max_attempts"],
                       row["created_at"], row["expires_at"], note))
        return row

    def revoke_session(self, session_id: str | None = None) -> int:
        with self.db.tx() as c:
            if session_id:
                return c.execute("UPDATE mcp_sessions SET revoked_at=? WHERE session_id=? AND revoked_at IS NULL",
                                 (self.now(), session_id)).rowcount
            return c.execute("UPDATE mcp_sessions SET revoked_at=? WHERE revoked_at IS NULL", (self.now(),)).rowcount

    @staticmethod
    def _session(r) -> dict[str, Any]:
        d = dict(r)
        d["providers"] = json.loads(d["providers"])
        d["task_ids"] = json.loads(d["task_ids"]) if d["task_ids"] else None
        return d

    def sessions(self, active_only: bool = False) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = [self._session(r) for r in c.execute("SELECT * FROM mcp_sessions ORDER BY created_at DESC LIMIT 100")]
        if active_only:
            now = self.clock.now()
            rows = [r for r in rows if not r["revoked_at"] and parse_ts(r["expires_at"]) > now]
        return rows

    def reserve_session_attempts(self, session_id: str, wanted: int) -> int:
        """Atomically reserve up to ``wanted`` attempts from a still-valid session; returns the number reserved."""
        with self.db.tx() as c:
            r = c.execute("SELECT * FROM mcp_sessions WHERE session_id=?", (session_id,)).fetchone()
            if r is None or r["revoked_at"] or parse_ts(r["expires_at"]) <= self.clock.now():
                return 0
            take = max(0, min(wanted, r["max_attempts"] - r["attempts_used"]))
            if take:
                c.execute("UPDATE mcp_sessions SET attempts_used=attempts_used+? WHERE session_id=?", (take, session_id))
            return take

    def refund_session_attempts(self, session_id: str, n: int) -> None:
        if n > 0:
            with self.db.tx() as c:
                c.execute("UPDATE mcp_sessions SET attempts_used=MAX(0, attempts_used-?) WHERE session_id=?",
                          (n, session_id))

    # ------------------------------------------------------------ routing decisions
    def save_decision(self, task_id: str, spec_hash: str, workspace: str, ttl_s: float,
                      summary: dict[str, Any]) -> dict[str, Any]:
        now = self.clock.now()
        row = {"decision_id": "rd-" + uuid.uuid4().hex[:16], "task_id": task_id, "spec_hash": spec_hash,
               "workspace": workspace, "created_at": iso(now), "expires_at": iso(now + timedelta(seconds=ttl_s)),
               "status": summary.get("decision_status", "unknown")}
        with self.db.tx() as c:
            c.execute("INSERT INTO mcp_decisions(decision_id, task_id, spec_hash, workspace, created_at, expires_at, "
                      "status, summary) VALUES (?,?,?,?,?,?,?,?)",
                      (row["decision_id"], task_id, spec_hash, workspace, row["created_at"], row["expires_at"],
                       row["status"], json.dumps(summary, sort_keys=True)))
        return row

    def get_decision(self, decision_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM mcp_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["summary"] = json.loads(d["summary"])
        d["expired"] = parse_ts(d["expires_at"]) <= self.clock.now()
        return d

    # ------------------------------------------------------------ idempotent delegation
    def begin_execution(self, request_id: str, task_id: str, spec_hash: str,
                        session_id: str | None) -> tuple[str, dict[str, Any]]:
        """Atomically claim (request_id, task_id). Returns ('new'|'same_request'|'task_conflict', row).

        A task id is delegated at most once, ever: a second request id for it is a conflict, and the
        same request id returns the recorded state instead of running again."""
        now = self.now()
        with self.db.tx() as c:
            by_req = c.execute("SELECT * FROM mcp_executions WHERE request_id=?", (request_id,)).fetchone()
            by_task = c.execute("SELECT * FROM mcp_executions WHERE task_id=?", (task_id,)).fetchone()
            if by_req is not None:
                return "same_request", dict(by_req)
            if by_task is not None:
                return "task_conflict", dict(by_task)
            c.execute("INSERT INTO mcp_executions(request_id, task_id, spec_hash, session_id, state, created_at, "
                      "updated_at, pid, host) VALUES (?,?,?,?, 'running', ?,?,?,?)",
                      (request_id, task_id, spec_hash, session_id, now, now, os.getpid(), socket.gethostname()))
            return "new", {"request_id": request_id, "task_id": task_id, "state": "running"}

    def finish_execution(self, request_id: str, state: str, summary: dict[str, Any] | None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE mcp_executions SET state=?, summary=?, updated_at=? WHERE request_id=?",
                      (state, json.dumps(summary, sort_keys=True) if summary is not None else None, self.now(),
                       request_id))

    def release_execution(self, request_id: str) -> None:
        """Nothing reached a provider: forget the claim so the same task may be delegated again."""
        with self.db.tx() as c:
            c.execute("DELETE FROM mcp_executions WHERE request_id=? AND state='running'", (request_id,))

    def get_execution(self, request_id: str | None = None, task_id: str | None = None) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = (c.execute("SELECT * FROM mcp_executions WHERE request_id=?", (request_id,)).fetchone()
                 if request_id else c.execute("SELECT * FROM mcp_executions WHERE task_id=?", (task_id,)).fetchone())
        if r is None:
            return None
        d = dict(r)
        d["summary"] = json.loads(d["summary"]) if d["summary"] else None
        d["state"] = self._effective_state(d)
        return d

    def _effective_state(self, d: dict[str, Any], stale_s: float | None = None) -> str:
        stale_s = self.stale_s if stale_s is None else stale_s
        """A 'running' claim whose owner died (or is long overdue) is *ambiguous*: never replayed."""
        if d["state"] != "running":
            return d["state"]
        same_host = d.get("host") == socket.gethostname()
        age = (self.clock.now() - parse_ts(d["updated_at"])).total_seconds()
        if same_host and d.get("pid") and d["pid"] != os.getpid() and not pid_alive(d["pid"]):
            return "ambiguous"
        return "ambiguous" if age > stale_s else "running"

    def effective_state(self, row: dict[str, Any]) -> str:
        return self._effective_state(row)
