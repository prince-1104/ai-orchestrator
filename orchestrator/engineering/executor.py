"""One writing attempt, end to end: worktree -> tracked worker -> boundary check -> commit -> verification.

Invariants enforced here:
* a worker that has started is never retried and never replaced by another provider;
* a reservation is finished only after process-tree termination is *confirmed*; otherwise the task becomes
  REQUIRES_REVIEW and provider capacity stays blocked (``eng_capacity_blocks``) until the operator reconciles;
* timeouts, cancellations that are not operator-requested, boundary violations and provider failures that
  leave changes always end in REQUIRES_REVIEW with the worktree preserved (never auto-cleaned);
* verification commands come from the operator-approved profile only.
"""

from __future__ import annotations

import os
import socket
import threading
import traceback
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Callable

from ..budget import BudgetManager
from ..circuit import CircuitStore
from ..clock import Clock, iso, parse_ts
from ..failures import FailureKind, kind_from_category
from ..intelligence import note_outcome
from ..providers.base import ProviderAdapter, TaskRequest, TaskResult
from ..redaction import redact
from ..state import StateDB
from . import boundary
from .lifecycle import ExecutionHandle, ProcessRegistry, TrackedResult, run_tracked
from .scheduler import Scheduler
from .tasks import (CANCELLED, COMPLETED, FAILED, REQUIRES_REVIEW, RUNNING, VERIFYING, EngStore, InvalidTransition,
                    StaleTaskState, Subtask)
from .verify import VerificationProfile, run_profile
from .worktree import Snapshot, WorktreeManager, git_integrity, snapshot
from .gitutil import GitError, git, porcelain


@dataclass
class AttemptContext:
    task_id: str
    plan_id: str
    spec: Subtask
    request_id: str
    attempt_id: str
    provider: str
    model: str
    effort_label: str | None
    groups: list[str]
    unknown_quota: bool
    snapshot_refs: list[int]
    quota_group_ids: list[str]
    quota_policy: str
    prepared: dict[str, Any]
    request: TaskRequest
    adapter: ProviderAdapter
    worktree: dict[str, Any]
    repo: str
    session_id: str
    protected: tuple[str, ...]
    profile: VerificationProfile
    probes: list[str]
    budget_max_s: float
    started_iso: str = ""
    number: int = 1                      # 1 = implementation, 2 = preauthorized test-failure correction
    corrections_left: int = 0


class AttemptRunner:
    def __init__(self, *, store: EngStore, db: StateDB, state_db: StateDB, wt: WorktreeManager, registry: ProcessRegistry,
                 sched: Scheduler, budgets: BudgetManager, circuits: CircuitStore, quota: Any, clock: Clock,
                 usage_log: Any, authorized: Callable[[str], bool], correct: Callable[..., Any] | None = None,
                 tracked: Callable[..., TrackedResult] = run_tracked,
                 verify: Callable[..., dict[str, Any]] = run_profile, max_patch_chars: int = 6000):
        self.store, self.db, self.wt, self.registry, self.sched = store, db, wt, registry, sched
        self.state_db = state_db             # Phase 4C runtime database (attempts / reservations / quota)
        self.budgets, self.circuits, self.quota, self.clock = budgets, circuits, quota, clock
        self.usage_log, self.tracked, self.verify = usage_log, tracked, verify
        self.authorized, self.correct = authorized, correct
        self.max_patch_chars = max_patch_chars

    # ------------------------------------------------------------------ entry (runs in a worker thread)
    def run(self, ctx: AttemptContext) -> dict[str, Any]:
        handle = ExecutionHandle(ctx.task_id, ctx.attempt_id, worktree=ctx.worktree["path"])
        self.registry.add(handle)
        outcome: dict[str, Any] = {"state": REQUIRES_REVIEW, "reason": "orchestrator_error"}
        self._current = (ctx, handle)                    # the correction replaces it
        try:
            outcome = self._run(ctx, handle)
        except BaseException as exc:                     # never lose a started worker's accounting
            outcome = self._fail_safe(*self._current, exc)
        finally:
            self.registry.remove(self.registry.get(ctx.task_id) or handle)
            try:
                self.sched.refresh(ctx.plan_id)
            except Exception:
                pass
        return outcome

    # ------------------------------------------------------------------ main flow
    def _run(self, ctx: AttemptContext, handle: ExecutionHandle) -> dict[str, Any]:
        outcome = self._pass(ctx, handle)
        while "correct" in outcome:
            diagnosis = outcome.pop("correct")
            if handle.cancel_requested:
                break
            nxt, refusal = self.correct(ctx, diagnosis) if self.correct else (None, "unavailable")
            if nxt is None:
                self.store.update_info(ctx.task_id, correction_refused=refusal)
                break
            ctx, handle = nxt, ExecutionHandle(ctx.task_id, nxt.attempt_id, worktree=ctx.worktree["path"])
            self.registry.add(handle)
            self._current = (ctx, handle)
            outcome = self._pass(ctx, handle)
        if "pending" in outcome:                  # failed verification and no (further) correction
            return self._finish(ctx, FAILED, "mechanical_verification_failed", outcome["pending"]["evidence"],
                                verification=outcome["pending"]["verification"])
        return outcome

    def _pass(self, ctx: AttemptContext, handle: ExecutionHandle) -> dict[str, Any]:
        wt_path, repo = ctx.worktree["path"], ctx.repo
        before = snapshot(wt_path)
        integ_before = git_integrity(wt_path)
        main_before = self._main_state(repo)
        started_at = self.clock.now()
        ctx.started_iso = iso(started_at)
        timeout = max(10.0, min(ctx.budget_max_s, float(ctx.spec.max_duration_s)))

        def on_started(h: ExecutionHandle) -> None:     # persisted before the worker executes any instruction
            self._handle_row(ctx, h, timeout, started_at)
            self.budgets.mark_running(ctx.attempt_id)

        def heartbeat(h: ExecutionHandle) -> None:      # expiry / revocation stops a running worker
            self.budgets.heartbeat(ctx.attempt_id)
            if not self.authorized(ctx.session_id):
                h.request_cancel("authorization_ended")

        res = self.tracked(
            ctx.prepared["command"], ctx.prepared["args"], cwd=wt_path, env=ctx.prepared["env"], timeout=timeout,
            handle=handle, max_output_bytes=ctx.prepared["max_output_bytes"],
            value_flags=ctx.prepared["value_flags"], allow_flag_values=ctx.prepared["allow_flag_values"],
            on_started=on_started, heartbeat=heartbeat)

        if res.launch_error and handle.pid is None:       # the worker never ran: nothing to review, nothing counted
            self.budgets.release(ctx.attempt_id)
            self.circuits.release_probes(ctx.probes, ctx.attempt_id)
            self._handle_done(ctx, "NEVER_STARTED", res.launch_error)
            return self._finish(ctx, FAILED, "worker_launch_failed", {"detail": redact(res.launch_error)[:200]},
                                counted=False)

        after = snapshot(wt_path)
        report = boundary.check(
            before, after, allowed=ctx.spec.allowed_paths, protected=ctx.protected,
            expected_artifacts=ctx.spec.expected_artifacts, allow_deletions=ctx.spec.allow_deletions,
            integrity_before=integ_before, integrity_after=git_integrity(wt_path),
            main_before=main_before, main_after=self._main_state(repo))
        result = TaskResult(task_id=ctx.attempt_id, provider=ctx.provider, mode="implementation",
                            requested_model=ctx.model, effort_applied=ctx.effort_label)
        ctx.adapter.normalize_response(res, result)       # type: ignore[arg-type]  (duck-typed process result)
        kind = None if result.status == "success" else kind_from_category(result.error_category)
        if res.timed_out or res.cancelled:
            kind = FailureKind.AMBIGUOUS_EXECUTION

        # -- capacity: only a *confirmed* termination releases the reservation
        if not res.termination_confirmed:
            self.store.block_capacity(ctx.task_id, ctx.provider, "process-tree termination could not be confirmed")
            self._handle_done(ctx, "UNCONFIRMED", "termination unconfirmed")
            self._persist_attempt(ctx, result, "unconfirmed_termination", kind)
            self.circuits.release_probes(ctx.probes, ctx.attempt_id)
            return self._finish(ctx, REQUIRES_REVIEW, "termination_unconfirmed",
                                self._evidence(res, report, after, before), counted=True, release_reservation=False)
        self.budgets.finish(ctx.attempt_id, res.duration_s)
        self._handle_done(ctx, "CANCELLED" if res.cancelled else "TIMED_OUT" if res.timed_out else "EXITED",
                          res.cancel_reason or "")
        self._record_health(ctx, kind, result.error_message or "", result.retry_after_s, result.retry_at)
        self.circuits.release_probes(ctx.probes, ctx.attempt_id)

        evidence = self._evidence(res, report, after, before)
        if res.cancelled:
            operator = res.cancel_reason == "operator_cancel"
            self._persist_attempt(ctx, result, "cancelled", kind)
            return self._finish(ctx, CANCELLED if operator else REQUIRES_REVIEW,
                                "cancelled_by_operator" if operator else f"interrupted:{res.cancel_reason}", evidence)
        if res.timed_out:
            self._persist_attempt(ctx, result, "timeout", kind)
            return self._finish(ctx, REQUIRES_REVIEW, "worker_timeout_partial_changes_preserved", evidence)
        if not report.ok:
            self._persist_attempt(ctx, result, "boundary_violation", kind)
            return self._finish(ctx, REQUIRES_REVIEW, "write_boundary_violation", evidence)
        if result.status != "success":
            self._persist_attempt(ctx, result, result.status, kind)
            if report.change_count:
                return self._finish(ctx, REQUIRES_REVIEW, "provider_failed_after_changes", evidence)
            return self._finish(ctx, FAILED, f"provider_failed:{result.error_category}", evidence)
        self._persist_attempt(ctx, result, "success", None)
        if ctx.number > 1:
            weakened = self._base_tests_changed(ctx, report)
            if weakened:
                return self._finish(ctx, REQUIRES_REVIEW, "correction_modified_existing_tests",
                                    {**evidence, "tests": weakened[:10]})
        if report.change_count == 0:
            return self._finish(ctx, FAILED, "no_changes_produced", evidence)

        # -- commit exactly what the boundary check approved, then verify mechanically
        try:
            commit = self.wt.commit(ctx.task_id, f"ai task {ctx.task_id}")
        except GitError as exc:
            return self._finish(ctx, REQUIRES_REVIEW, "commit_failed", {**evidence, "detail": str(exc)[:200]})
        if ctx.number == 1:
            self.store.transition(ctx.task_id, VERIFYING, "worker finished within boundary", expect=RUNNING,
                                  info={"commit": commit})
        else:
            self.store.update_info(ctx.task_id, commit=commit)
        verification = self._verify(ctx, report, commit, evidence)
        state = COMPLETED if verification["levels"]["mechanical_verification_passed"] else FAILED
        reason = "mechanical_verification_passed" if state == COMPLETED else "mechanical_verification_failed"
        self.wt.store.update_worktree(ctx.task_id, state="verified" if state == COMPLETED else "failed_verification")
        if state == FAILED and ctx.corrections_left > 0:
            diagnosis = self._diagnose(verification)
            if diagnosis:
                return {"correct": diagnosis,
                        "pending": {"evidence": {**evidence, "commit": commit}, "verification": verification}}
        return self._finish(ctx, state, reason, {**evidence, "commit": commit}, verification=verification)

    # ------------------------------------------------------------------ correction eligibility
    @staticmethod
    def _diagnose(verification: dict[str, Any]) -> str | None:
        """Only a plain, fully-observed test failure is correctable: no timeout, launch error, unconfirmed process,
        or files left behind by verification. Returns the compact diagnosis for the worker."""
        cmds = verification["results"]["commands"]
        dirty = verification["git_status_after_verification"]
        bad = [c for c in cmds if c["required"] and c["status"] != "passed"]
        if (not bad or dirty["modified_tracked"] or dirty["untracked"]
                or any(c["status"] != "failed" or not c.get("termination_confirmed") for c in bad)):
            return None
        return "\n".join(f"[{c['id']}] exit {c.get('exit_code')}\n{c.get('output_tail', '')[-1200:]}" for c in bad[:2])

    def _base_tests_changed(self, ctx: AttemptContext, report: boundary.BoundaryReport) -> list[str]:
        """Tests that existed before the task may not be edited by a correction (no passing by weakening)."""
        out = []
        for rel in [*report.changes.get("modified", []), *report.changes.get("deleted", [])]:
            parts = rel.lower().split("/")
            if not (set(parts[:-1]) & {"test", "tests", "__tests__"} or parts[-1].startswith("test_")
                    or ".test." in parts[-1] or ".spec." in parts[-1] or "_test." in parts[-1]):
                continue
            if git(ctx.repo, ["cat-file", "-e", f"{ctx.worktree['base_commit']}:{rel}"], check=False).code == 0:
                out.append(rel)
        return out

    # ------------------------------------------------------------------ verification
    def _verify(self, ctx: AttemptContext, report: boundary.BoundaryReport, commit: str,
                evidence: dict[str, Any]) -> dict[str, Any]:
        wt_path = ctx.worktree["path"]
        run = self.verify(ctx.profile, wt_path, task_id=ctx.task_id)
        status = [(s, p) for s, p in porcelain(wt_path)]
        tracked_mods = [p for s, p in status if not s.startswith("??")]
        artifacts = [p for s, p in status if s.startswith("??")]
        diff = self.wt.diff_summary(ctx.task_id, max_files=50)
        by_kind: dict[str, list[str]] = {}
        for c in run["commands"]:
            by_kind.setdefault(c["kind"], []).append(f"{c['id']}:{c['status']}")
        mechanical = run["all_required_passed"] and not tracked_mods and report.ok
        risks = ["semantic review required: tests passing does not establish correctness or security",
                 "verification executed generated code with the operator's OS permissions"]
        if not any(c["kind"] == "test" for c in run["commands"]):
            risks.append("profile has no test command")
        if tracked_mods:
            risks.append("verification modified tracked files: " + ", ".join(tracked_mods[:5]))
        if artifacts:
            risks.append(f"verification left {len(artifacts)} untracked file(s) (not committed)")
        return {
            "levels": {"implementation_completed": True, "mechanical_verification_passed": bool(mechanical),
                       "semantic_review_required": True, "integration_approved": False},
            "git_status_after_verification": {"modified_tracked": tracked_mods[:20], "untracked": artifacts[:20]},
            "changed_files": report.to_dict()["changed"], "diff": {"files": diff["files"][:50],
                                                                    "files_total": diff["files_total"]},
            "file_boundary_compliant": not any(v.code in ("outside_allowed_boundary", "unauthorized_file_creation",
                                                          "unexpected_deletion") for v in report.violations),
            "protected_path_compliant": not any(v.code == "protected_path_modified" for v in report.violations),
            "acceptance_criteria": [{"criterion": c[:300], "evidence": "requires_semantic_review"}
                                    for c in ctx.spec.acceptance_criteria],
            "results": {"profile": run["profile"], "commands": run["commands"], "by_kind": by_kind},
            "conflicts": [], "remaining_risks": risks, "commit": commit,
        }

    # ------------------------------------------------------------------ helpers
    def _main_state(self, repo: str) -> tuple[str, tuple[tuple[str, str], ...]]:
        try:
            return (self.wt.head(Path(repo)), tuple(porcelain(repo)))
        except GitError:
            return ("?", ())

    @staticmethod
    def _evidence(res: TrackedResult, report: boundary.BoundaryReport, after: Snapshot, before: Snapshot) -> dict[str, Any]:
        return {"boundary": report.to_dict(), "exit_code": res.exit_code, "duration_s": res.duration_s,
                "timed_out": res.timed_out, "cancelled": res.cancelled, "cancel_reason": res.cancel_reason,
                "termination_confirmed": res.termination_confirmed, "orphans_terminated": res.orphans_terminated}

    def _handle_row(self, ctx: AttemptContext, h: ExecutionHandle, timeout: float, started) -> None:
        from datetime import timedelta
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO eng_handles(attempt_id, task_id, provider, pid, process_identity, "
                      "job_name, started_at, timeout_s, deadline_at, status, cancel_status, worktree, owner_pid, "
                      "owner_host) VALUES (?,?,?,?,?,?,?,?,?,'RUNNING','none',?,?,?)",
                      (ctx.attempt_id, ctx.task_id, ctx.provider, h.pid, h.identity, h.job_name, iso(started),
                       timeout, iso(started + timedelta(seconds=timeout)), ctx.worktree["path"], os.getpid(),
                       socket.gethostname()))

    def _handle_done(self, ctx: AttemptContext, status: str, detail: str) -> None:
        with self.db.tx() as c:
            c.execute("UPDATE eng_handles SET status=?, finished_at=?, detail=? WHERE attempt_id=?",
                      (status, iso(self.clock.now()), redact(detail)[:200], ctx.attempt_id))

    def _persist_attempt(self, ctx: AttemptContext, result: TaskResult, status: str, kind: FailureKind | None) -> None:
        with self.state_db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO attempts(attempt_id, task_id, attempt_number, provider, requested_model, "
                "actual_model, requested_effort, quota_groups, quota_snapshot_refs, input_tokens, output_tokens, "
                "duration_s, status, error_category, failure_kind, fallback_reason, started_at, final) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                (ctx.attempt_id, ctx.task_id, ctx.number, ctx.provider, ctx.model, result.actual_model or "unknown",
                 ctx.effort_label, ",".join(ctx.groups), ",".join(str(x) for x in ctx.snapshot_refs),
                 result.input_tokens, result.output_tokens, result.duration_s, status,
                 result.error_category if kind else "none", kind.value if kind else None, None,
                 ctx.started_iso or iso(self.clock.now())))
        self.usage_log.record({"task_id": ctx.attempt_id, "logical_task_id": ctx.task_id, "attempt_id": ctx.attempt_id,
                               "attempt_number": ctx.number, "provider": ctx.provider, "requested_model": ctx.model,
                               "mode": "implementation", "status": status,
                               "failure_kind": kind.value if kind else None, "duration_s": result.duration_s,
                               "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                               "quota_groups": ctx.groups, "kind": "attempt"})

    def _record_health(self, ctx: AttemptContext, kind: FailureKind | None, message: str,
                       retry_after_s: float | None = None, retry_at: str | None = None) -> None:
        note_outcome(self.circuits.quota, ctx.provider, ctx.model, kind)
        if kind is None:
            self.circuits.record_success(ctx.provider, ctx.model, ctx.groups)
        elif kind == FailureKind.QUOTA_EXHAUSTED:
            ident = list(ctx.quota_group_ids) if len(ctx.quota_group_ids) == 1 and ctx.quota_policy == "shared_group" else []
            self.circuits.record_failure(kind, ctx.provider, ctx.model, ctx.groups, message, identified_groups=ident)
        elif kind not in (FailureKind.UNSAFE_REQUEST, FailureKind.CONFIGURATION, FailureKind.LOCAL_BUSY):
            self.circuits.record_failure(kind, ctx.provider, ctx.model, ctx.groups, message,
                                         retry_after_s=retry_after_s, retry_at=retry_at)

    def _finish(self, ctx: AttemptContext, state: str, reason: str, evidence: dict[str, Any], *,
                verification: dict[str, Any] | None = None, counted: bool = True,
                release_reservation: bool = True) -> dict[str, Any]:
        info = {"outcome": reason, "evidence": evidence, "finished_at": iso(self.clock.now()),
                "provider": ctx.provider, "model": ctx.model, "attempt_id": ctx.attempt_id}
        if verification is not None:
            info["verification"] = verification
        try:
            self.store.transition(ctx.task_id, state, reason, info=info)
        except (InvalidTransition, StaleTaskState):
            self.store.update_info(ctx.task_id, **info)
        self.store.finish_execution(ctx.request_id, "completed" if state in (COMPLETED, FAILED, CANCELLED) else "review",
                                    {"state": state, "reason": reason})
        return {"state": state, "reason": reason}

    def _fail_safe(self, ctx: AttemptContext, handle: ExecutionHandle, exc: BaseException) -> dict[str, Any]:
        confirmed = True
        try:
            confirmed = handle.terminate()
        except Exception:
            confirmed = False
        if confirmed:
            try:
                self.budgets.finish(ctx.attempt_id, None)
            except Exception:
                pass
        else:
            self.store.block_capacity(ctx.task_id, ctx.provider, "orchestrator error; termination unconfirmed")
        try:
            self._handle_done(ctx, "ERROR" if confirmed else "UNCONFIRMED", type(exc).__name__)
            self.circuits.release_probes(ctx.probes, ctx.attempt_id)
        except Exception:
            pass
        return self._finish(ctx, REQUIRES_REVIEW, "orchestrator_error",
                            {"error": type(exc).__name__, "trace": redact(traceback.format_exc())[-600:]})
