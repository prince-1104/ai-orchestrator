"""Lightweight deterministic DAG scheduler (no queue infrastructure).

Claude decomposes work; this module validates and coordinates it: dependency validation, cycle detection,
topological order, ready/independent discovery, failure and cancellation propagation. All state is persisted
in ``EngStore`` so a restart resumes exactly where the plan stood (recovery never re-runs a write).
"""

from __future__ import annotations

from typing import Any

from .paths import sets_overlap
from .tasks import (BLOCKED, CANCELLED, COMPLETED, FAILED, PENDING, READY, REQUIRES_REVIEW, RUNNING, TERMINAL,
                    VERIFYING, EngStore, InvalidTransition, StaleTaskState, Subtask)


def topological_order(subtasks: dict[str, Subtask]) -> tuple[list[str], list[list[str]]]:
    """(order, cycles). Kahn's algorithm with sorted ties: identical input gives identical order."""
    indeg = {k: 0 for k in subtasks}
    users: dict[str, list[str]] = {k: [] for k in subtasks}
    for k, st in subtasks.items():
        for d in st.dependencies:
            if d in subtasks:
                indeg[k] += 1
                users[d].append(k)
    ready = sorted(k for k, n in indeg.items() if n == 0)
    order: list[str] = []
    while ready:
        k = ready.pop(0)
        order.append(k)
        for u in sorted(users[k]):
            indeg[u] -= 1
            if indeg[u] == 0:
                ready.append(u)
        ready.sort()
    if len(order) == len(subtasks):
        return order, []
    return order, _cycles(subtasks, set(order))


def _cycles(subtasks: dict[str, Subtask], resolved: set[str]) -> list[list[str]]:
    """One representative cycle per strongly-connected remnant (for a precise error message)."""
    remaining = {k for k in subtasks if k not in resolved}
    found: list[list[str]] = []
    seen_nodes: set[str] = set()
    for start in sorted(remaining):
        if start in seen_nodes:
            continue
        path: list[str] = []
        pos: dict[str, int] = {}
        node = start
        while node not in pos and node in remaining:
            pos[node] = len(path)
            path.append(node)
            nxt = [d for d in subtasks[node].dependencies if d in remaining]
            if not nxt:
                break
            node = sorted(nxt)[0]
        if node in pos:
            cyc = path[pos[node]:] + [node]
            found.append(cyc)
            seen_nodes.update(cyc)
        seen_nodes.update(path)
    return found


def ancestors(subtasks: dict[str, Subtask], sid: str) -> set[str]:
    out, stack = set(), list(subtasks[sid].dependencies)
    while stack:
        d = stack.pop()
        if d in out or d not in subtasks:
            continue
        out.add(d)
        stack.extend(subtasks[d].dependencies)
    return out


def validate_plan(subtasks: dict[str, Subtask]) -> dict[str, Any]:
    """Structural validation. Returns errors, warnings, order, independent pairs and ownership conflicts."""
    errors: list[dict[str, Any]] = []
    for sid, st in subtasks.items():
        for d in st.dependencies:
            if d not in subtasks:
                errors.append({"code": "unknown_dependency", "task": sid, "detail": f"depends on unknown subtask {d!r}"})
    order, cycles = topological_order(subtasks)
    for cyc in cycles:
        errors.append({"code": "dependency_cycle", "detail": " -> ".join(cyc)})
    overlaps: list[dict[str, Any]] = []
    independent: list[list[str]] = []
    if not cycles and not any(e["code"] == "unknown_dependency" for e in errors):
        anc = {k: ancestors(subtasks, k) for k in subtasks}
        ids = sorted(subtasks)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if a in anc[b] or b in anc[a]:
                    continue                                    # ordered by dependencies: never concurrent
                independent.append([a, b])
                if subtasks[a].writes and subtasks[b].writes:
                    hit = sets_overlap(subtasks[a].allowed_paths, subtasks[b].allowed_paths)
                    if hit:
                        overlaps.append({"tasks": [a, b], "patterns": [list(h) for h in hit[:3]]})
        for o in overlaps:
            errors.append({"code": "conflicting_file_ownership", "tasks": o["tasks"],
                           "detail": f"independent writing tasks own overlapping paths {o['patterns']}; add a "
                                     "dependency between them or make their allowed_paths disjoint"})
    return {"errors": errors, "order": order, "independent_pairs": independent, "ownership_conflicts": overlaps}


class Scheduler:
    def __init__(self, store: EngStore):
        self.store = store

    def specs(self, plan_id: str) -> dict[str, Subtask]:
        out = {}
        for t in self.store.plan_tasks(plan_id):
            d = dict(t["spec"])
            d.pop("task_id", None)
            parent = d.pop("parent_id")
            out[t["subtask_id"]] = Subtask.from_dict(parent, d)
        return out

    def refresh(self, plan_id: str) -> list[dict[str, str]]:
        """Propagate terminal outcomes and promote PENDING/BLOCKED tasks whose dependencies are COMPLETED.
        Idempotent; returns the transitions performed."""
        changes: list[dict[str, str]] = []
        for _ in range(64):                                    # fixed point (bounded by plan depth)
            rows = {t["subtask_id"]: t for t in self.store.plan_tasks(plan_id)}
            progressed = False
            for sid, t in rows.items():
                if t["state"] not in (PENDING, BLOCKED):
                    continue
                deps = [rows[d]["state"] for d in t["spec"]["dependencies"] if d in rows]
                target, reason = None, ""
                if any(s == CANCELLED for s in deps):
                    target, reason = CANCELLED, "dependency cancelled"
                elif any(s == FAILED for s in deps):
                    target, reason = FAILED, "dependency failed"
                elif any(s == REQUIRES_REVIEW for s in deps):
                    target, reason = BLOCKED, "dependency requires operator review"
                elif all(s == COMPLETED for s in deps):
                    target, reason = READY, "dependencies completed"
                elif t["state"] == PENDING:
                    target, reason = BLOCKED, "waiting for dependencies"
                if target is None or target == t["state"]:
                    continue
                try:
                    self.store.transition(t["task_id"], target, reason, expect=t["state"],
                                          info={"blocked_by": [d for d in t["spec"]["dependencies"]
                                                               if rows.get(d, {}).get("state") != COMPLETED]}
                                          if target == BLOCKED else None)
                except (InvalidTransition, StaleTaskState):
                    continue
                changes.append({"task_id": t["task_id"], "to": target, "reason": reason})
                progressed = True
            if not progressed:
                break
        self._plan_status(plan_id)
        return changes

    def _plan_status(self, plan_id: str) -> None:
        states = [t["state"] for t in self.store.plan_tasks(plan_id)]
        if states and all(s == COMPLETED for s in states):
            self.store.set_plan_status(plan_id, "COMPLETED")
        elif states and all(s in TERMINAL for s in states):
            self.store.set_plan_status(plan_id, "FAILED" if any(s == FAILED for s in states) else "CANCELLED")
        elif any(s == REQUIRES_REVIEW for s in states):
            self.store.set_plan_status(plan_id, "REQUIRES_REVIEW")
        else:
            self.store.set_plan_status(plan_id, "ACTIVE")

    def dispatchable(self, plan_id: str, concurrency: int) -> list[str]:
        """READY tasks that may start now: deterministic order, disjoint file ownership among themselves and
        against tasks already RUNNING/VERIFYING, bounded by the concurrency limit."""
        self.refresh(plan_id)
        specs = self.specs(plan_id)
        rows = {t["subtask_id"]: t for t in self.store.plan_tasks(plan_id)}
        order, _ = topological_order(specs)
        active = [sid for sid, t in rows.items() if t["state"] in (RUNNING, VERIFYING)]
        slots = max(0, concurrency - len(active))
        chosen: list[str] = []
        for sid in order:
            if len(chosen) >= slots:
                break
            if rows[sid]["state"] != READY:
                continue
            st = specs[sid]
            clash = any(specs[o].writes and st.writes and sets_overlap(st.allowed_paths, specs[o].allowed_paths)
                        for o in [*active, *chosen])
            if not clash:
                chosen.append(sid)
        return chosen

    def cancel_plan(self, plan_id: str, reason: str) -> list[str]:
        """Cancel every non-terminal task that is not mid-execution (running ones are cancelled by the service)."""
        out = []
        for t in self.store.plan_tasks(plan_id):
            if t["state"] in (PENDING, BLOCKED, READY):
                try:
                    self.store.transition(t["task_id"], CANCELLED, reason, expect=t["state"])
                    out.append(t["task_id"])
                except (InvalidTransition, StaleTaskState):
                    pass
        self._plan_status(plan_id)
        return out
