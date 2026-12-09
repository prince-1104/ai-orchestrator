"""SQLite runtime state (quota snapshots, circuit breakers, budgets, attempts, task state).

Runtime state lives under ``state.dir`` (default ``runtime/``, git-ignored), never in
version-controlled configuration. Writers use ``BEGIN IMMEDIATE`` so that concurrent
processes serialise on the database lock; this is what makes budget reservations atomic.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quota_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  provider TEXT NOT NULL, quota_group TEXT NOT NULL, window_type TEXT NOT NULL,
  used_percentage REAL, remaining_percentage REAL,
  observed_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
  reset_at TEXT, reset_date TEXT, reset_timezone TEXT,
  source TEXT NOT NULL, source_kind TEXT NOT NULL, evidence_reference TEXT,
  record_kind TEXT NOT NULL DEFAULT 'snapshot'      -- snapshot | cleared
);
CREATE INDEX IF NOT EXISTS ix_qs ON quota_snapshots(quota_group, window_type, id);
CREATE TABLE IF NOT EXISTS quota_latch (
  quota_group TEXT NOT NULL, window_type TEXT NOT NULL, latched_at TEXT NOT NULL, reason TEXT NOT NULL,
  scope_ambiguous INTEGER NOT NULL DEFAULT 0, evidence TEXT, reset_date TEXT,
  PRIMARY KEY (quota_group, window_type)
);
CREATE TABLE IF NOT EXISTS circuits (
  scope_type TEXT NOT NULL, scope_id TEXT NOT NULL, state TEXT NOT NULL,
  failures_json TEXT NOT NULL DEFAULT '[]', opened_at TEXT, open_until TEXT,
  blocker TEXT, reason TEXT, probe_owner TEXT, probe_started_at TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY (scope_type, scope_id)
);
CREATE TABLE IF NOT EXISTS reservations (
  attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, provider TEXT NOT NULL,
  quota_groups TEXT NOT NULL, state TEXT NOT NULL,        -- reserved | running | done | released | expired
  counted INTEGER NOT NULL DEFAULT 1, unknown_quota INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL, finished_at TEXT,
  duration_s REAL, pid INTEGER, host TEXT, max_seconds REAL
);
CREATE INDEX IF NOT EXISTS ix_res_prov ON reservations(provider, created_at);
CREATE INDEX IF NOT EXISTS ix_res_task ON reservations(task_id);
CREATE TABLE IF NOT EXISTS attempts (
  attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, attempt_number INTEGER NOT NULL,
  provider TEXT NOT NULL, requested_model TEXT, actual_model TEXT, requested_effort TEXT,
  quota_groups TEXT, quota_snapshot_refs TEXT, input_tokens INTEGER, output_tokens INTEGER,
  duration_s REAL, status TEXT NOT NULL, error_category TEXT, failure_kind TEXT,
  fallback_reason TEXT, started_at TEXT NOT NULL, final INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_att_task ON attempts(task_id);
CREATE TABLE IF NOT EXISTS task_states (
  task_id TEXT PRIMARY KEY, json TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL
);
"""

_init_lock = threading.Lock()


class StateDB:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _init_lock:
            with self.connect() as conn:
                conn.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Write transaction. Concurrent writers (threads or processes) are serialised."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()
