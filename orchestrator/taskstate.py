"""Persistent, minimal, resumable task state.

A future orchestrator (for example when Claude's own quota is exhausted) can read this
record to see what was asked, what finished, what is pending and which provider attempts
already happened. It deliberately holds *references and summaries only*: never prompts,
provider output, source code or credentials. Automatic hand-over is NOT implemented.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from .clock import Clock, SystemClock, iso
from .redaction import redact
from .state import StateDB

SCHEMA_VERSION = 1
STAGES = ("created", "validated", "routed", "quota_checked", "reserved", "executing", "normalizing",
          "completed", "failed", "blocked", "requires_review")
FINAL_STATUSES = ("SUCCESS", "FAILED", "BLOCKED", "REQUIRES_REVIEW", "INTERRUPTED", "NO_ELIGIBLE_PROVIDER",
                  "APPROVAL_REQUIRED", "INVALID_TASK", "DRY_RUN")
MAX_SUMMARY = 200
MAX_ITEM = 300
MAX_ITEMS = 50


def _clean(text: Any, limit: int) -> str:
    text = redact(str(text)).replace("\x00", "")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _ref(text: Any) -> str:
    """Artifact/workspace reference: a short single-line path or id, never content."""
    t = _clean(text, 260)
    if "\n" in t or "\r" in t:
        raise ValueError("references must be single-line paths or ids, not content")
    return t


class TaskStateStore:
    def __init__(self, db: StateDB, clock: Clock | None = None):
        self.db = db
        self.clock = clock or SystemClock()

    def _save(self, c, state: dict[str, Any]) -> None:
        state["updated_at"] = iso(self.clock.now())
        c.execute("INSERT OR REPLACE INTO task_states(task_id, json, updated_at) VALUES (?,?,?)",
                  (state["task_id"], json.dumps(state, sort_keys=True), state["updated_at"]))

    def create(self, task_id: str, objective: str, acceptance_criteria: list[str], workspace: str,
               relevant_files: list[str] | None = None) -> dict[str, Any]:
        now = iso(self.clock.now())
        state = {
            "schema_version": SCHEMA_VERSION, "task_id": task_id,
            "objective_ref": {"sha256": hashlib.sha256(objective.encode("utf-8")).hexdigest(),
                              "summary": _clean(objective, MAX_SUMMARY)},
            "acceptance_criteria": [_clean(a, MAX_ITEM) for a in acceptance_criteria[:MAX_ITEMS]],
            "current_stage": "created", "completed_stages": [], "pending_actions": [], "attempts": [],
            "workspace_ref": _ref(workspace), "artifact_refs": [_ref(f) for f in (relevant_files or [])[:MAX_ITEMS]],
            "final_status": None, "created_at": now, "updated_at": now,
            "handoff": {"resumable": True, "automatic_orchestrator_transfer": False,
                        "resume_note": "re-route and re-execute only after operator review if requires_review is true"},
        }
        with self.db.tx() as c:
            existing = c.execute("SELECT json FROM task_states WHERE task_id=?", (task_id,)).fetchone()
            if existing:
                return json.loads(existing["json"])
            self._save(c, state)
        return state

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT json FROM task_states WHERE task_id=?", (task_id,)).fetchone()
        return json.loads(r["json"]) if r else None

    def update(self, task_id: str, fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        with self.db.tx() as c:
            r = c.execute("SELECT json FROM task_states WHERE task_id=?", (task_id,)).fetchone()
            if r is None:
                raise KeyError(task_id)
            state = json.loads(r["json"])
            fn(state)
            self._save(c, state)
        return state

    # -- convenience mutations -------------------------------------------------
    def advance(self, task_id: str, stage: str, pending: list[str] | None = None) -> dict[str, Any]:
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage!r}")

        def mut(s: dict[str, Any]) -> None:
            if s["current_stage"] not in s["completed_stages"] and s["current_stage"] not in (
                    "failed", "blocked", "requires_review"):
                s["completed_stages"].append(s["current_stage"])
            s["current_stage"] = stage
            if pending is not None:
                s["pending_actions"] = [_clean(p, MAX_ITEM) for p in pending[:MAX_ITEMS]]
        return self.update(task_id, mut)

    def add_attempt(self, task_id: str, attempt: dict[str, Any]) -> dict[str, Any]:
        keep = {k: attempt.get(k) for k in ("attempt_id", "attempt_number", "provider", "model", "status",
                                            "failure_kind", "error_category", "started_at", "duration_s")}
        return self.update(task_id, lambda s: s["attempts"].append({k: (_clean(v, 120) if isinstance(v, str) else v)
                                                                    for k, v in keep.items()}))

    def finish(self, task_id: str, final_status: str, stage: str, pending: list[str] | None = None,
               resumable: bool = True, note: str | None = None) -> dict[str, Any]:
        assert final_status in FINAL_STATUSES, final_status

        def mut(s: dict[str, Any]) -> None:
            if s["current_stage"] not in s["completed_stages"] and s["current_stage"] not in (
                    "failed", "blocked", "requires_review", "completed"):
                s["completed_stages"].append(s["current_stage"])
            s["current_stage"], s["final_status"] = stage, final_status
            s["pending_actions"] = [_clean(p, MAX_ITEM) for p in (pending or [])[:MAX_ITEMS]]
            s["handoff"]["resumable"] = resumable
            if note:
                s["handoff"]["resume_note"] = _clean(note, MAX_ITEM)
        return self.update(task_id, mut)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.read() as c:
            rows = c.execute("SELECT json FROM task_states ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(r["json"]) for r in rows]

    def interrupted(self) -> list[str]:
        """Tasks left mid-flight (crash): never replayed automatically."""
        out = []
        for s in self.list(500):
            if s["final_status"] is None and s["current_stage"] in ("reserved", "executing", "normalizing"):
                out.append(s["task_id"])
        return out
