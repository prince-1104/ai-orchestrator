"""Integration proposals. Preparing one is read-only; applying one is an explicit operator action.

``prepare`` inspects completed task branches (it never merges, never writes to the application checkout).
``approve`` / ``apply`` are reachable only from the operator CLI (``python -m orchestrator eng ...``); no MCP
tool calls them. ``apply`` revalidates the target branch and a *clean* working tree, refuses on any conflict,
never stashes or overwrites user changes, never pushes.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from ..clock import Clock, iso
from .gitutil import GitError, git, porcelain
from .scheduler import Scheduler, ancestors, topological_order
from .tasks import COMPLETED, WRITE_MODES, EngStore
from .worktree import WorktreeManager


class IntegrationError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def prepare(store: EngStore, wt: WorktreeManager, sched: Scheduler, clock: Clock, plan_id: str) -> dict[str, Any]:
    plan = store.get_plan(plan_id)
    if plan is None:
        raise IntegrationError("plan_not_found", "no such plan")
    tasks = {t["subtask_id"]: t for t in store.plan_tasks(plan_id)}
    not_done = {sid: t["state"] for sid, t in tasks.items() if t["state"] != COMPLETED}
    if not_done:
        raise IntegrationError("plan_not_complete", f"every subtask must be COMPLETED first: {not_done}")
    repo = Path(plan["workspace"])
    specs = sched.specs(plan_id)
    order, _ = topological_order(specs)
    order = [sid for sid in order if specs[sid].execution_mode in WRITE_MODES]     # read-only tasks have no branch
    entries, conflicts, risks = [], [], []
    for sid in order:
        t = tasks[sid]
        w = store.get_worktree(t["task_id"])
        if w is None:
            raise IntegrationError("worktree_missing", f"no worktree recorded for {t['task_id']}")
        commit = t["info"].get("commit") or ""
        files = git(repo, ["diff", "--name-only", f"{plan['base_commit']}..{w['branch']}"]).out.split("\n")
        v = (t["info"].get("verification") or {}).get("levels", {})
        entries.append({"task_id": t["task_id"], "branch": w["branch"], "worktree": w["path"], "commit": commit,
                        "changed_files": [f for f in files if f][:100],
                        "mechanical_verification_passed": bool(v.get("mechanical_verification_passed")),
                        "semantic_review_required": True})
        if not v.get("mechanical_verification_passed"):
            risks.append(f"{t['task_id']}: mechanical verification did not pass")
    # Independent branches can conflict: simulate the merge read-only. Dependent branches contain their ancestors.
    for i, a in enumerate(order):
        for b in order[i + 1:]:
            if a in ancestors(specs, b) or b in ancestors(specs, a):
                continue
            ba, bb = store.get_worktree(tasks[a]["task_id"]), store.get_worktree(tasks[b]["task_id"])
            hit = WorktreeManager.merge_conflicts(repo, ba["branch"], bb["branch"])
            if hit:
                conflicts.append({"between": [tasks[a]["task_id"], tasks[b]["task_id"]], "paths": hit[:20]})
    target_branch = WorktreeManager.current_branch(repo)
    target_head = WorktreeManager.head(repo)
    dirty = WorktreeManager.dirty_files(repo)
    if target_head != plan["base_commit"]:
        risks.append("the target branch moved since the plan's base commit; apply will re-check every branch")
        for e in entries:
            hit = WorktreeManager.merge_conflicts(repo, target_head, e["branch"])
            if hit:
                conflicts.append({"between": ["<target>", e["task_id"]], "paths": hit[:20]})
    if dirty:
        risks.append(f"the application checkout has {len(dirty)} uncommitted change(s); apply will refuse until clean")
    risks.append("semantic review of every diff is still required; mechanical verification is not proof of correctness")
    status = "BLOCKED_CONFLICTS" if conflicts else "READY_FOR_OPERATOR_REVIEW"
    proposal = {
        "proposal_id": "ip-" + uuid.uuid4().hex[:12], "parent_task_id": plan_id, "plan_id": plan_id,
        "base_commit": plan["base_commit"], "target_branch": target_branch, "target_head": target_head,
        "dependency_order": order, "tasks": entries, "potential_conflicts": conflicts, "outstanding_risks": risks,
        "status": status, "integration_approved": False, "application_branch_modified": False,
        "operator_steps": ["review each diff", "python -m orchestrator eng approve-integration <proposal_id>",
                           "python -m orchestrator eng integrate <proposal_id>"],
    }
    with store.db.tx() as c:
        c.execute("INSERT INTO eng_proposals(proposal_id, plan_id, json, status, created_at) VALUES (?,?,?,?,?)",
                  (proposal["proposal_id"], plan_id, json.dumps(proposal, sort_keys=True), status,
                   iso(clock.now())))
    return proposal


def get(store: EngStore, proposal_id: str) -> dict[str, Any] | None:
    with store.db.read() as c:
        r = c.execute("SELECT * FROM eng_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
    if r is None:
        return None
    d = json.loads(r["json"])
    d.update(status=r["status"], approved_at=r["approved_at"], applied_at=r["applied_at"])
    return d


def approve(store: EngStore, clock: Clock, proposal_id: str) -> dict[str, Any]:
    """Operator-only (CLI, after an interactive confirmation)."""
    p = get(store, proposal_id)
    if p is None:
        raise IntegrationError("proposal_not_found", proposal_id)
    if p["status"] != "READY_FOR_OPERATOR_REVIEW":
        raise IntegrationError("proposal_not_approvable", f"status is {p['status']}")
    with store.db.tx() as c:
        c.execute("UPDATE eng_proposals SET status='APPROVED', approved_at=? WHERE proposal_id=? AND "
                  "status='READY_FOR_OPERATOR_REVIEW'", (iso(clock.now()), proposal_id))
    return get(store, proposal_id)  # type: ignore[return-value]


def apply(store: EngStore, wt: WorktreeManager, clock: Clock, proposal_id: str) -> dict[str, Any]:
    """Operator-only. Merge the approved task branches, in dependency order, into the recorded target branch."""
    p = get(store, proposal_id)
    if p is None:
        raise IntegrationError("proposal_not_found", proposal_id)
    if p["status"] != "APPROVED":
        raise IntegrationError("not_approved", f"proposal status is {p['status']}; explicit approval is required")
    plan = store.get_plan(p["plan_id"])
    repo = Path(plan["workspace"])                       # type: ignore[index]
    if WorktreeManager.current_branch(repo) != p["target_branch"]:
        raise IntegrationError("target_branch_changed", "the checked-out branch is not the proposal's target branch")
    dirty = WorktreeManager.dirty_files(repo)
    if dirty:
        raise IntegrationError("target_dirty", f"{len(dirty)} uncommitted change(s) in the application checkout; "
                                               "commit or stash them yourself first (the orchestrator never does)")
    head_before = WorktreeManager.head(repo)
    for e in p["tasks"]:                                 # re-simulate every merge against the *current* head
        hit = WorktreeManager.merge_conflicts(repo, head_before, e["branch"])
        if hit:
            raise IntegrationError("merge_conflict", f"{e['task_id']} conflicts with the target: {hit[:5]}")
    merged = []
    for e in p["tasks"]:
        r = git(repo, ["merge", "--no-ff", "--no-edit", "-m", f"ai: integrate {e['task_id']}", e["branch"]],
                check=False, identity=True)
        if r.code != 0:
            git(repo, ["merge", "--abort"], check=False)
            raise IntegrationError("merge_failed", f"{e['task_id']}: {r.err.strip()[:200]} (merge aborted; "
                                                   f"already merged: {merged})")
        merged.append(e["task_id"])
        store.update_worktree(e["task_id"], state="integrated")
    with store.db.tx() as c:
        c.execute("UPDATE eng_proposals SET status='APPLIED', applied_at=? WHERE proposal_id=?",
                  (iso(clock.now()), proposal_id))
    return {"applied": merged, "head_before": head_before, "head_after": WorktreeManager.head(repo)}
