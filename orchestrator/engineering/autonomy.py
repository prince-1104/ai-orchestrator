"""Phase 4F: operator preauthorization for autonomous sessions.

An autonomy record is attached to one write session. It is written only by the operator CLI
(``mcp-auth autonomous``); MCP-reachable code only reads it. It preauthorizes two things:

* ``max_corrections``: automatic test-failure corrections per task;
* ``dev_branch``: integrating a fully verified plan into one dedicated ``ai-dev/...`` branch.

Integration uses Git plumbing only (``merge-tree`` / ``commit-tree`` / compare-and-swap ``update-ref``): it never
touches a checkout, never merges into any other branch, and never pushes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..clock import iso
from .boundary import effective_protected
from .gitutil import git
from .paths import matches_any
from .tasks import WRITE_MODES, EngStore
from .worktree import WorktreeManager

DEV_BRANCH_PREFIX = "ai-dev/"
MAX_CORRECTIONS = 1          # budgets.max_attempts_per_task is 2: one implementation plus one correction


class AutonomyError(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def validate_dev_branch(repo: Path, name: str) -> str:
    """The prefix structurally excludes main, master, release and every other ordinary branch."""
    if (not isinstance(name, str) or not name.startswith(DEV_BRANCH_PREFIX)
            or git(repo, ["check-ref-format", "--branch", name], check=False).code != 0):
        raise AutonomyError("dev_branch_invalid", f"the development branch must be a valid name starting with "
                                                  f"{DEV_BRANCH_PREFIX!r}")
    return name


def checked_out(repo: Path, branch: str) -> bool:
    out = git(repo, ["worktree", "list", "--porcelain"]).out
    return f"branch refs/heads/{branch}" in out.splitlines()


def ref_head(repo: Path, branch: str) -> str | None:
    r = git(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
    return r.out.strip() if r.code == 0 else None


def changed_files(repo: Path, start: str, end: str) -> list[str]:
    out = git(repo, ["diff", "--name-only", "--no-renames", start, end]).out
    return [f for f in out.split("\n") if f]


# ------------------------------------------------------------------ record (written by the operator CLI only)
def record(store: EngStore, *, session_id: str, repo: str, dev_branch: str | None, max_corrections: int) -> None:
    if not 0 <= max_corrections <= MAX_CORRECTIONS:
        raise AutonomyError("too_many_corrections", f"corrections must be 0..{MAX_CORRECTIONS}")
    with store.db.tx() as c:
        c.execute("INSERT INTO eng_autonomy(session_id, repo, dev_branch, max_corrections, created_at) "
                  "VALUES (?,?,?,?,?)", (session_id, repo, dev_branch, max_corrections, store.now()))


def get(store: EngStore, session_id: str) -> dict[str, Any] | None:
    with store.db.read() as c:
        r = c.execute("SELECT * FROM eng_autonomy WHERE session_id=?", (session_id,)).fetchone()
    return dict(r) if r else None


# ------------------------------------------------------------------ preauthorized integration
def integrate(store: EngStore, auth: Any, proposal: dict[str, Any],
              verify: Callable[[Path, str, list[str]], bool]) -> dict[str, Any] | None:
    """Apply ``proposal`` to the session's development branch if, and only if, every condition holds.

    Returns None when no session involved preauthorized integration (the operator flow applies), otherwise
    ``{"applied": bool, ...}``. All-or-nothing: the branch moves once, after every merge succeeded."""
    plan = store.get_plan(proposal["plan_id"])
    assert plan is not None
    repo = Path(plan["workspace"])
    tasks = [t for t in store.plan_tasks(proposal["plan_id"]) if t["spec"]["execution_mode"] in WRITE_MODES]
    records = [get(store, t["info"].get("session_id") or "") for t in tasks]
    if not any(r and r["dev_branch"] for r in records):
        return None

    def no(code: str, detail: str = "") -> dict[str, Any]:
        return {"applied": False, "reason": code, **({"detail": detail} if detail else {})}

    branches = {r["dev_branch"] if r else None for r in records}
    if len(branches) != 1:
        return no("mixed_preauthorization", "not every task ran under the same preauthorized development branch")
    branch = validate_dev_branch(repo, str(branches.pop()))
    sessions = {s["session_id"]: s for s in auth.sessions(active_only=True)}
    entries = {e["task_id"]: e for e in proposal["tasks"]}
    if any(c["between"][0] != "<target>" for c in proposal["potential_conflicts"]):
        return no("task_branches_conflict")
    for t in tasks:
        session = sessions.get(t["info"]["session_id"])
        if session is None:
            return no("authorization_ended", "the write session expired or was revoked")
        if session["canary"]:
            return no("canary_session", "canary results are always reviewed by the operator")
        e = entries[t["task_id"]]
        if not e["mechanical_verification_passed"] or not e["commit"]:
            return no("not_verified", t["task_id"])
        if ref_head(repo, e["branch"]) != e["commit"]:
            return no("task_branch_moved", t["task_id"])
        # The task's own changes start where its worktree started, after prerequisites were merged in: they must fit
        # the task's own allowed and protected paths. Inherited files were checked as their own task's changes.
        wt = store.get_worktree(t["task_id"])
        start = (wt["head_commit"] or wt["base_commit"]) if wt else None
        if not start or git(repo, ["merge-base", "--is-ancestor", start, e["commit"]], check=False).code != 0:
            return no("task_start_unknown", t["task_id"])
        own_protected = effective_protected(session["protected_paths"], t["spec"]["protected_paths"])
        for f in changed_files(repo, start, e["commit"]):
            if matches_any(own_protected, f) or not matches_any(t["spec"]["allowed_paths"], f):
                return no("path_not_authorized", f"{t['task_id']}: {f}"[:200])
        # The whole branch, inherited files included, must stay within the plan and the session's protected paths.
        plan_allowed = [p for dep in tasks for p in dep["spec"]["allowed_paths"]]
        session_protected = effective_protected(session["protected_paths"])
        for f in changed_files(repo, plan["base_commit"], e["commit"]):
            if matches_any(session_protected, f) or not matches_any(plan_allowed, f):
                return no("path_not_authorized", f"{t['task_id']}: {f}"[:200])

    head = ref_head(repo, branch)
    if head is None:
        return no("dev_branch_missing")
    if checked_out(repo, branch):
        return no("dev_branch_checked_out", "switch that checkout to another branch first")
    tip, merged = head, []
    for e in proposal["tasks"]:                            # already in dependency order
        task_id = e["task_id"]
        if git(repo, ["merge-base", "--is-ancestor", e["commit"], tip], check=False).code == 0:
            continue
        if WorktreeManager.merge_conflicts(repo, tip, e["commit"]):
            return no("merge_conflict", task_id)
        tree = git(repo, ["merge-tree", "--write-tree", "--no-messages", tip, e["commit"]]).out.split()[0]
        tip = git(repo, ["commit-tree", tree, "-p", tip, "-p", e["commit"], "-m", f"ai: integrate {task_id}"],
                  identity=True).out.strip()
        merged.append(task_id)
    if tip != head:
        # branches that passed separately may fail together: verify the merged tree unless it is one verified tree
        verified = {git(repo, ["rev-parse", f"{e['commit']}^{{tree}}"]).out.strip() for e in proposal["tasks"]}
        if git(repo, ["rev-parse", f"{tip}^{{tree}}"]).out.strip() not in verified:
            if not verify(repo, tip, sorted({t["spec"]["verification_profile"] for t in tasks})):
                return no("merged_verification_failed")
        git(repo, ["update-ref", f"refs/heads/{branch}", tip, head])      # compare-and-swap on the old head
    with store.db.tx() as c:
        c.execute("UPDATE eng_proposals SET status='INTEGRATED_DEV', applied_at=? WHERE proposal_id=?",
                  (iso(store.clock.now()), proposal["proposal_id"]))
    return {"applied": True, "branch": branch, "merged": merged, "head_before": head, "head_after": tip,
            "pushed": False, "semantic_review_required": True}
