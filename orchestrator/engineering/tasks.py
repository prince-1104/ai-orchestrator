"""Engineering task specification, lifecycle state machine and persistent store.

Compatible with Phase 4A-4D: analysis tasks keep using ``TaskStateStore``; engineering subtasks live in their
own tables (same SQLite file as the MCP store) and are linked to a plan. Operator-controlled rows (write
sessions, canary evidence, capacity blocks) are written only by operator code paths (see writeauth.py).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..clock import Clock, SystemClock, iso
from ..redaction import redact
from ..routing import schema as ts
from ..state import StateDB
from .paths import PathPolicyError, match as path_match, norm_rel

# --------------------------------------------------------------------------------------- states
PENDING, BLOCKED, READY, RUNNING, VERIFYING = "PENDING", "BLOCKED", "READY", "RUNNING", "VERIFYING"
COMPLETED, FAILED, CANCELLED, REQUIRES_REVIEW = "COMPLETED", "FAILED", "CANCELLED", "REQUIRES_REVIEW"
STATES = (PENDING, BLOCKED, READY, RUNNING, VERIFYING, COMPLETED, FAILED, CANCELLED, REQUIRES_REVIEW)
TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED})

TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({BLOCKED, READY, CANCELLED, FAILED}),
    BLOCKED: frozenset({READY, CANCELLED, FAILED}),
    READY: frozenset({RUNNING, BLOCKED, CANCELLED, FAILED}),
    RUNNING: frozenset({VERIFYING, FAILED, CANCELLED, REQUIRES_REVIEW}),
    VERIFYING: frozenset({COMPLETED, FAILED, CANCELLED, REQUIRES_REVIEW}),
    # An operator resolves review states; they never silently return to RUNNING (no replay of writes).
    REQUIRES_REVIEW: frozenset({CANCELLED, FAILED}),
    COMPLETED: frozenset(),
    FAILED: frozenset(),
    CANCELLED: frozenset(),
}

MODES = ("analysis", "implementation", "testing", "review")
WRITE_MODES = frozenset({"implementation", "testing"})
ID_RE = ts.TASK_ID_RE
MAX_SUBTASKS = 32
MAX_ITEMS = 100
MAX_DURATION_S = 3600


class TaskSpecError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class InvalidTransition(Exception):
    def __init__(self, task_id: str, old: str, new: str):
        super().__init__(f"task {task_id}: transition {old} -> {new} is not allowed")
        self.task_id, self.old, self.new = task_id, old, new


class StaleTaskState(Exception):
    """Optimistic-concurrency failure: the row changed under the caller."""


# ----------------------------------------------------------------------------------- subtask spec
@dataclass(frozen=True)
class Subtask:
    parent_id: str
    subtask_id: str
    objective: str
    task_type: str
    complexity: str
    risk_level: str
    execution_mode: str = "implementation"
    required_capabilities: tuple[str, ...] = ()
    recommended_effort: str | None = None
    dependencies: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    expected_artifacts: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    verification_profile: str | None = None
    base_commit: str | None = None
    max_duration_s: int = 600
    relevant_files: tuple[str, ...] = ()
    allow_deletions: bool = False
    preferred_provider: str | None = None
    preferred_model: str | None = None

    @property
    def task_id(self) -> str:
        return f"{self.parent_id}.{self.subtask_id}"

    @property
    def writes(self) -> bool:
        return self.execution_mode in WRITE_MODES

    def to_dict(self) -> dict[str, Any]:
        d = {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}
        d["task_id"] = self.task_id
        return d

    @staticmethod
    def from_dict(parent_id: str, d: dict[str, Any], capabilities: Iterable[str] | None = None,
                  default_base: str | None = None) -> "Subtask":
        errs: list[str] = []
        if not isinstance(d, dict):
            raise TaskSpecError(["subtask must be an object"])
        known = {"subtask_id", "objective", "task_type", "complexity", "risk_level", "execution_mode",
                 "required_capabilities", "recommended_effort", "dependencies", "allowed_paths",
                 "protected_paths", "expected_artifacts", "acceptance_criteria", "verification_profile",
                 "base_commit", "max_duration_s", "relevant_files", "allow_deletions", "preferred_provider",
                 "preferred_model"}
        extra = set(d) - known
        if extra:
            errs.append(f"unknown fields: {sorted(extra)}")
        sid = d.get("subtask_id")
        if not isinstance(sid, str) or not ID_RE.match(sid) or "." in sid:
            errs.append("subtask_id must match [A-Za-z0-9][A-Za-z0-9_:-]{0,127} (no dots)")
        if not isinstance(parent_id, str) or not ID_RE.match(parent_id):
            errs.append("parent task id is invalid")
        obj = d.get("objective")
        if not isinstance(obj, str) or not obj.strip() or len(obj) > ts.MAX_OBJECTIVE_CHARS:
            errs.append("objective must be 1..4000 chars")
        for key, scale in (("task_type", ts.TASK_TYPES), ("complexity", ts.COMPLEXITIES),
                           ("risk_level", ts.RISK_LEVELS)):
            if d.get(key) not in scale:
                errs.append(f"{key} must be one of {list(scale)}")
        mode = d.get("execution_mode", "implementation")
        if mode not in MODES:
            errs.append(f"execution_mode must be one of {list(MODES)}")
        effort = d.get("recommended_effort")
        if effort is not None and effort not in ts.EFFORTS:
            errs.append(f"recommended_effort must be one of {list(ts.EFFORTS)}")

        def lst(key: str, limit: int = MAX_ITEMS) -> list[Any]:
            v = d.get(key, [])
            if not isinstance(v, list) or len(v) > limit:
                errs.append(f"{key} must be a list of at most {limit} items")
                return []
            return v

        caps = [c for c in lst("required_capabilities") if isinstance(c, str)]
        if capabilities is not None:
            unknown = [c for c in caps if c not in set(capabilities)]
            if unknown:
                errs.append(f"unknown capabilities: {unknown}")
        deps = [x for x in lst("dependencies") if isinstance(x, str)]
        for x in deps:
            if not ID_RE.match(x) or "." in x:
                errs.append(f"dependency {x!r} is not a valid subtask id")
        if sid in deps:
            errs.append("a subtask cannot depend on itself")

        def paths(key: str, require: bool = False) -> list[str]:
            out = []
            for raw in lst(key):
                try:
                    out.append(norm_rel(raw))
                except PathPolicyError as exc:
                    errs.append(f"{key}: {exc.detail}")
            if require and not out:
                errs.append(f"{key} is required for mode {mode!r}")
            return out

        writes = mode in WRITE_MODES
        allowed = paths("allowed_paths", require=writes)
        protected = paths("protected_paths")
        artifacts = paths("expected_artifacts")
        rel_files = paths("relevant_files")
        criteria = [c for c in lst("acceptance_criteria") if isinstance(c, str) and c.strip()]
        if writes and not criteria:
            errs.append("acceptance_criteria are required for writing modes")
        dur = d.get("max_duration_s", 600)
        if isinstance(dur, bool) or not isinstance(dur, int) or not 10 <= dur <= MAX_DURATION_S:
            errs.append(f"max_duration_s must be an integer in 10..{MAX_DURATION_S}")
            dur = 600
        base = d.get("base_commit", default_base)
        if base is not None and not (isinstance(base, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", base)):
            errs.append("base_commit must be a hexadecimal commit id")
        prof = d.get("verification_profile")
        if prof is not None and not (isinstance(prof, str) and re.fullmatch(r"[A-Za-z0-9._\-]{1,64}", prof)):
            errs.append("verification_profile must be a profile name")
        if writes and not prof:
            errs.append("verification_profile is required for writing modes")
        for a in artifacts:
            if writes and not any(path_match(p, a) for p in allowed):
                errs.append(f"expected artifact {a!r} is outside allowed_paths")
        pp = d.get("preferred_provider")
        if pp is not None and pp not in ("cursor", "antigravity"):
            errs.append("preferred_provider must be cursor or antigravity")
        if errs:
            raise TaskSpecError(errs)
        return Subtask(
            parent_id=parent_id, subtask_id=sid, objective=obj.strip(), task_type=d["task_type"],
            complexity=d["complexity"], risk_level=d["risk_level"], execution_mode=mode,
            required_capabilities=tuple(dict.fromkeys(caps)), recommended_effort=effort,
            dependencies=tuple(dict.fromkeys(deps)), allowed_paths=tuple(dict.fromkeys(allowed)),
            protected_paths=tuple(dict.fromkeys(protected)), expected_artifacts=tuple(dict.fromkeys(artifacts)),
            acceptance_criteria=tuple(criteria), verification_profile=prof, base_commit=base,
            max_duration_s=dur, relevant_files=tuple(dict.fromkeys(rel_files)),
            allow_deletions=bool(d.get("allow_deletions", False)), preferred_provider=pp,
            preferred_model=d.get("preferred_model") if isinstance(d.get("preferred_model"), str) else None)


def spec_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------ store
SCHEMA = """
CREATE TABLE IF NOT EXISTS eng_plans (
  plan_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, base_commit TEXT NOT NULL, spec_hash TEXT NOT NULL,
  json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS eng_tasks (
  task_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, subtask_id TEXT NOT NULL, state TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 0, json TEXT NOT NULL, info TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE(plan_id, subtask_id));
CREATE INDEX IF NOT EXISTS ix_eng_tasks_plan ON eng_tasks(plan_id);
CREATE TABLE IF NOT EXISTS eng_transitions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, old_state TEXT, new_state TEXT NOT NULL,
  reason TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS eng_worktrees (
  task_id TEXT PRIMARY KEY, repo TEXT NOT NULL, branch TEXT NOT NULL, path TEXT NOT NULL,
  base_commit TEXT NOT NULL, state TEXT NOT NULL, owner_pid INTEGER, owner_host TEXT, head_commit TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS eng_handles (
  attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, provider TEXT NOT NULL, pid INTEGER,
  process_identity TEXT, job_name TEXT, started_at TEXT NOT NULL, timeout_s REAL NOT NULL,
  deadline_at TEXT NOT NULL, status TEXT NOT NULL, cancel_status TEXT, worktree TEXT, owner_pid INTEGER,
  owner_host TEXT, finished_at TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS eng_capacity_blocks (
  block_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, provider TEXT NOT NULL, reason TEXT NOT NULL,
  created_at TEXT NOT NULL, reconciled_at TEXT);
CREATE TABLE IF NOT EXISTS eng_write_sessions (
  session_id TEXT PRIMARY KEY, repo TEXT NOT NULL, base_commit TEXT NOT NULL, providers TEXT NOT NULL,
  modes TEXT NOT NULL, allowed_paths TEXT NOT NULL, protected_paths TEXT NOT NULL,
  max_attempts INTEGER NOT NULL, attempts_used INTEGER NOT NULL DEFAULT 0, max_concurrency INTEGER NOT NULL,
  max_calls_per_hour INTEGER NOT NULL, verification_profiles TEXT NOT NULL, task_ids TEXT,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, note TEXT, canary INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS eng_write_canary (
  provider TEXT PRIMARY KEY, passed_at TEXT NOT NULL, evidence TEXT NOT NULL, cli_version TEXT);
CREATE TABLE IF NOT EXISTS eng_executions (
  request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, summary TEXT);
CREATE TABLE IF NOT EXISTS eng_proposals (
  proposal_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, json TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, approved_at TEXT, applied_at TEXT);
CREATE TABLE IF NOT EXISTS eng_autonomy (
  session_id TEXT PRIMARY KEY, repo TEXT NOT NULL, dev_branch TEXT, max_corrections INTEGER NOT NULL,
  created_at TEXT NOT NULL);
"""


class EngStore:
    def __init__(self, db: StateDB, clock: Clock | None = None):
        self.db, self.clock = db, clock or SystemClock()
        with db.tx() as c:
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    c.execute(stmt)

    def now(self) -> str:
        return iso(self.clock.now())

    # ------------------------------------------------------------------ plans
    def create_plan(self, plan_id: str, workspace: str, base_commit: str, spec: dict[str, Any],
                    subtasks: list[Subtask]) -> bool:
        """Returns False if the plan id already exists (plans are immutable once submitted)."""
        now = self.now()
        with self.db.tx() as c:
            if c.execute("SELECT 1 FROM eng_plans WHERE plan_id=?", (plan_id,)).fetchone():
                return False
            c.execute("INSERT INTO eng_plans(plan_id, workspace, base_commit, spec_hash, json, status, created_at, "
                      "updated_at) VALUES (?,?,?,?,?,'ACTIVE',?,?)",
                      (plan_id, workspace, base_commit, spec_hash(spec), json.dumps(spec, sort_keys=True), now, now))
            for st in subtasks:
                c.execute("INSERT INTO eng_tasks(task_id, plan_id, subtask_id, state, json, created_at, updated_at) "
                          "VALUES (?,?,?,?,?,?,?)", (st.task_id, plan_id, st.subtask_id, PENDING,
                                                     json.dumps(st.to_dict(), sort_keys=True), now, now))
                c.execute("INSERT INTO eng_transitions(task_id, old_state, new_state, reason, at) VALUES (?,?,?,?,?)",
                          (st.task_id, None, PENDING, "plan submitted", now))
        return True

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM eng_plans WHERE plan_id=?", (plan_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["json"] = json.loads(d["json"])
        return d

    def set_plan_status(self, plan_id: str, status: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE eng_plans SET status=?, updated_at=? WHERE plan_id=?", (status, self.now(), plan_id))

    def plan_tasks(self, plan_id: str) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute("SELECT * FROM eng_tasks WHERE plan_id=? ORDER BY created_at, task_id",
                             (plan_id,)).fetchall()
        return [self._row(r) for r in rows]

    # ------------------------------------------------------------------ tasks
    @staticmethod
    def _row(r) -> dict[str, Any]:
        d = dict(r)
        d["spec"] = json.loads(d.pop("json"))
        d["info"] = json.loads(d["info"] or "{}")
        return d

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM eng_tasks WHERE task_id=?", (task_id,)).fetchone()
        return self._row(r) if r else None

    def transition(self, task_id: str, new: str, reason: str = "", *, expect: str | None = None,
                   info: dict[str, Any] | None = None) -> dict[str, Any]:
        """Validated, atomic state change. ``expect`` guards against a concurrent change (compare-and-set)."""
        if new not in STATES:
            raise ValueError(f"unknown state {new!r}")
        now = self.now()
        with self.db.tx() as c:
            r = c.execute("SELECT state, info FROM eng_tasks WHERE task_id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            old = r["state"]
            if expect is not None and old != expect:
                raise StaleTaskState(f"task {task_id} is {old}, expected {expect}")
            if new not in TRANSITIONS[old]:
                raise InvalidTransition(task_id, old, new)
            merged = {**json.loads(r["info"] or "{}"), **(info or {})}
            c.execute("UPDATE eng_tasks SET state=?, version=version+1, info=?, updated_at=? WHERE task_id=?",
                      (new, json.dumps(merged, sort_keys=True, default=str), now, task_id))
            c.execute("INSERT INTO eng_transitions(task_id, old_state, new_state, reason, at) VALUES (?,?,?,?,?)",
                      (task_id, old, new, redact(reason)[:300], now))
        return self.get_task(task_id)  # type: ignore[return-value]

    def update_info(self, task_id: str, **info: Any) -> None:
        with self.db.tx() as c:
            r = c.execute("SELECT info FROM eng_tasks WHERE task_id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            merged = {**json.loads(r["info"] or "{}"), **info}
            c.execute("UPDATE eng_tasks SET info=?, updated_at=? WHERE task_id=?",
                      (json.dumps(merged, sort_keys=True, default=str), self.now(), task_id))

    def history(self, task_id: str, limit: int = 30) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute("SELECT old_state, new_state, reason, at FROM eng_transitions WHERE task_id=? "
                             "ORDER BY id DESC LIMIT ?", (task_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    # ------------------------------------------------------------------ worktrees
    def put_worktree(self, task_id: str, **f: Any) -> None:
        now = self.now()
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO eng_worktrees(task_id, repo, branch, path, base_commit, state, "
                      "owner_pid, owner_host, head_commit, created_at, updated_at, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                      (task_id, f["repo"], f["branch"], f["path"], f["base_commit"], f["state"], f.get("owner_pid"),
                       f.get("owner_host"), f.get("head_commit"), f.get("created_at", now), now, f.get("note")))

    def get_worktree(self, task_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM eng_worktrees WHERE task_id=?", (task_id,)).fetchone()
        return dict(r) if r else None

    def update_worktree(self, task_id: str, **f: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in f)
        with self.db.tx() as c:
            c.execute(f"UPDATE eng_worktrees SET {sets}, updated_at=? WHERE task_id=?",
                      (*f.values(), self.now(), task_id))

    def worktrees(self, repo: str | None = None) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = (c.execute("SELECT * FROM eng_worktrees WHERE repo=?", (repo,)) if repo
                    else c.execute("SELECT * FROM eng_worktrees")).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ capacity blocks
    def block_capacity(self, task_id: str, provider: str, reason: str) -> str:
        bid = "cb-" + uuid.uuid4().hex[:12]
        with self.db.tx() as c:
            c.execute("INSERT INTO eng_capacity_blocks(block_id, task_id, provider, reason, created_at) "
                      "VALUES (?,?,?,?,?)", (bid, task_id, provider, redact(reason)[:300], self.now()))
        return bid

    def open_blocks(self) -> list[dict[str, Any]]:
        with self.db.read() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM eng_capacity_blocks WHERE reconciled_at IS NULL ORDER BY created_at")]

    def reconcile_block(self, block_id: str) -> int:
        with self.db.tx() as c:
            return c.execute("UPDATE eng_capacity_blocks SET reconciled_at=? WHERE block_id=? AND "
                             "reconciled_at IS NULL", (self.now(), block_id)).rowcount

    # ------------------------------------------------------------------ idempotent dispatch
    def begin_execution(self, request_id: str, task_id: str) -> tuple[str, dict[str, Any]]:
        """'new' | 'same_request' | 'task_conflict'. A subtask is dispatched at most once, ever."""
        now = self.now()
        with self.db.tx() as c:
            by_req = c.execute("SELECT * FROM eng_executions WHERE request_id=?", (request_id,)).fetchone()
            by_task = c.execute("SELECT * FROM eng_executions WHERE task_id=?", (task_id,)).fetchone()
            if by_req is not None:
                return "same_request", dict(by_req)
            if by_task is not None:
                return "task_conflict", dict(by_task)
            c.execute("INSERT INTO eng_executions(request_id, task_id, state, created_at, updated_at) "
                      "VALUES (?,?,'running',?,?)", (request_id, task_id, now, now))
        return "new", {"request_id": request_id, "task_id": task_id, "state": "running"}

    def finish_execution(self, request_id: str, state: str, summary: dict[str, Any] | None = None) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE eng_executions SET state=?, summary=?, updated_at=? WHERE request_id=?",
                      (state, json.dumps(summary, sort_keys=True, default=str) if summary else None, self.now(),
                       request_id))

    def release_execution(self, request_id: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM eng_executions WHERE request_id=? AND state='running'", (request_id,))

    def get_execution(self, task_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM eng_executions WHERE task_id=?", (task_id,)).fetchone()
        return dict(r) if r else None
