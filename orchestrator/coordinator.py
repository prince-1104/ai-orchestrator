"""Safe, bounded execution and analysis-only fallback coordinator.

Composes the Phase 4A execution layer (provider adapters) with the Phase 4B router, the
Phase 4C quota manager, circuit breakers, local budgets and task state.

Flow (one *logical task*, at most ``max_attempts_per_task`` provider *attempts*):

 1 validate task      2 workspace + mode      3 fresh quota (read-only usage queries)
 4 billing protection 5 local budgets (read)  6 ordered candidates
 7 atomic reservation 8 execute               9 normalise
10 record attempt    11 update health/quota   12 success, or evaluate safe fallback

Fallback is permitted only for approved, analysis-only tasks after an explicitly recoverable
failure, with an unchanged workspace. It is never attempted after ambiguous execution,
possible side effects, workspace modification, permission denial, billing ambiguity or an
unsafe request, and it never retries an exhausted quota group. No paid API is ever used and
no file is edited. Dry-run touches no provider inference and consumes no budget.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .budget import BudgetDenied
from .circuit import ProbeUnavailable
from .clock import iso
from .config import Config
from .failures import FailureKind, kind_from_category
from .intelligence import note_outcome, plan_mode_verified
from .logstore import UNKNOWN, UsageLog
from .project_context import ProjectContext
from .providers.base import ProviderAdapter, TaskRequest, TaskResult
from .redaction import redact, redact_obj
from .routing.engine import (APPROVAL_REQUIRED, DELEGATE, DIRECT_EXECUTION, INVALID_TASK, NO_ELIGIBLE_PROVIDER,
                             RoutingDecision, Router)
from .routing.schema import TaskSpec, TaskValidationError
from .runtime import Runtime

SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache"})
PER_PROVIDER_BUDGET_CODES = frozenset({"hourly_calls", "daily_calls", "unknown_quota_hourly", "unknown_quota_daily"})

# Final logical-task statuses.
SUCCESS, FAILED, BLOCKED, REQUIRES_REVIEW, DRY_RUN = "SUCCESS", "FAILED", "BLOCKED", "REQUIRES_REVIEW", "DRY_RUN"


class _CaptureLog(UsageLog):
    """Adapters hand their log row here instead of writing it; the coordinator writes one
    enriched attempt row instead (no duplicate or prompt-bearing records)."""

    def __init__(self) -> None:
        super().__init__(Path(os.devnull))
        self.rows: list[dict[str, Any]] = []

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        self.rows.append(entry)
        return entry


def workspace_fingerprint(root: str, max_files: int = 20000) -> tuple[dict[str, tuple[int, int]], bool]:
    """(relative path -> (size, mtime_ns), complete). Metadata only; contents are never read."""
    out: dict[str, tuple[int, int]] = {}
    base = Path(root)
    complete = True
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if len(out) >= max_files:
                return out, False
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                complete = False
                continue
            out[p.relative_to(base).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out, complete


def diff_fingerprints(before: dict, after: dict) -> list[str]:
    changed = set(before) ^ set(after)
    changed |= {k for k in set(before) & set(after) if before[k] != after[k]}
    return sorted(changed)


@dataclass
class Candidate:
    provider: str
    model: str
    effort: dict[str, Any] | None
    quota: dict[str, Any]
    requires_approval: bool
    unknown_quota: bool
    groups: list[str]
    snapshot_refs: list[int]
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "effort": self.effort, "quota": self.quota,
                "requires_approval": self.requires_approval, "rank": self.rank}


@dataclass
class Plan:
    task_id: str | None
    status: str                      # DELEGATE | blocked statuses
    decision: RoutingDecision | None
    candidates: list[Candidate]
    blockers: list[dict[str, Any]]
    rejected: list[dict[str, Any]]
    budgets: dict[str, Any]
    billing: dict[str, Any]
    quota_refresh: dict[str, Any]
    spec: TaskSpec | None = None
    approval_reasons: list[str] | None = None

    @property
    def can_execute(self) -> bool:
        return self.status == DELEGATE and bool(self.candidates)


class Coordinator:
    def __init__(self, config: Config, runtime: Runtime, router: Router,
                 adapter_factory: Callable[[str], ProviderAdapter] | None = None,
                 usage_log: UsageLog | None = None):
        self.config, self.rt, self.router = config, runtime, router
        self.clock = runtime.clock
        self._capture = _CaptureLog()
        self._adapters: dict[str, ProviderAdapter] = {}
        if adapter_factory is None:
            from .providers import get_adapter

            adapter_factory = lambda name: get_adapter(name, config, log=self._capture)  # noqa: E731
        self._factory = adapter_factory
        self.usage_log = usage_log or UsageLog(config.log_path)
        fb = config.raw["coordinator"]["fallback"]
        self.fallback_enabled = bool(fb["enabled"]) and "analysis" in fb["execution_modes"]
        self.recoverable = {FailureKind(k) for k in fb["recoverable_failures"]}
        if FailureKind.QUOTA_EXHAUSTED in self.recoverable:   # rate limits were reported as quota before 4F.5.2,
            self.recoverable.add(FailureKind.RATE_LIMITED)    # so an existing configuration keeps its fallback
        self.max_attempts = runtime.budgets.s.max_attempts_per_task
        for name in list(runtime.quota.fetchers):   # live quota queries reuse the coordinator's adapters
            runtime.quota.fetchers[name] = (lambda p=name: self.adapter(p).get_usage())

    # ------------------------------------------------------------------ helpers
    def adapter(self, provider: str) -> ProviderAdapter:
        if provider not in self._adapters:
            self._adapters[provider] = self._factory(provider)
        return self._adapters[provider]

    def _m(self, cand: "Candidate"):
        return self.router.registry.get(cand.provider, cand.model)

    def _validate_workspace(self, spec: TaskSpec) -> list[dict[str, Any]]:
        problems = []
        ws = Path(spec.workspace)
        if not ws.is_dir():
            problems.append({"code": "workspace_missing", "detail": "workspace directory does not exist"})
            return problems
        root = self.config.workspace_root
        if root is not None:
            try:
                ws.resolve().relative_to(root.resolve())
            except ValueError:
                problems.append({"code": "workspace_outside_root",
                                 "detail": f"workspace is outside the configured workspace root {root}"})
        if spec.execution_mode not in self.config.execution["allowed_execution_modes"]:
            problems.append({"code": "execution_mode_not_allowed",
                             "detail": f"execution mode {spec.execution_mode!r} is not allowed: this phase performs "
                                       "read-only analysis only (no autonomous file editing)"})
        return problems

    def refresh_quota(self, providers: list[str]) -> dict[str, Any]:
        """Fresh read-only quota information where a supported command exists (never a model call)."""
        out = {}
        for p in providers:
            if self.rt.quota.live_groups(p):
                try:
                    out[p] = self.rt.quota.refresh_live(p)
                except Exception as exc:   # a failing usage query must not abort planning
                    out[p] = {"provider": p, "refreshed": False, "error": redact(f"{type(exc).__name__}: {exc}")}
            else:
                out[p] = {"provider": p, "supported": False,
                          "detail": "no programmatic quota command; relies on operator snapshots"}
        return out

    # ------------------------------------------------------------------ planning (steps 1-6)
    def plan(self, task_input: Any, *, approved: bool = False, refresh: bool = True, check_billing: bool = True,
             exclude: set[tuple[str, str]] | None = None, exclude_providers: set[str] | None = None,
             task_id_for_budget: str | None = None, allowed_providers: set[str] | None = None) -> Plan:
        exclude, exclude_providers = exclude or set(), exclude_providers or set()
        # 1. validate
        try:
            spec = task_input if isinstance(task_input, TaskSpec) else TaskSpec.from_dict(
                task_input, self.router.policies.capability_vocabulary, self.router.registry.providers)
        except TaskValidationError as exc:
            tid = task_input.get("task_id") if isinstance(task_input, dict) else None
            return Plan(tid if isinstance(tid, str) else None, INVALID_TASK, None, [],
                        [{"code": "invalid_task", "detail": "; ".join(exc.errors)}], [], {}, {}, {})
        # 2. workspace + mode
        problems = self._validate_workspace(spec)
        if problems:
            return Plan(spec.task_id, BLOCKED, None, [], problems, [], {}, {}, {}, spec)
        # 3. fresh quota where supported
        providers = sorted({m.provider for m in self.router.registry.models if m.enabled})
        refreshed = self.refresh_quota(providers) if refresh else {"skipped": "refresh disabled"}
        # 4-6. route (quota groups, circuits, thresholds all applied by the router)
        decision = self.router.route(spec, allowed_providers=allowed_providers)
        if decision.decision_status in (INVALID_TASK, NO_ELIGIBLE_PROVIDER, DIRECT_EXECUTION):
            return Plan(spec.task_id, decision.decision_status, decision, [], list(decision.blockers),
                        decision.rejected_candidates, {}, {}, refreshed, spec)
        if decision.decision_status == APPROVAL_REQUIRED and not approved:
            held = [self._rejection(c, *self._approval_rejection(c, decision.approval_reasons))
                    for c in self._cands(decision)]
            return Plan(spec.task_id, APPROVAL_REQUIRED, decision, self._cands(decision),
                        list(decision.blockers) + [{"code": "approval_required",
                                                    "detail": "; ".join(decision.approval_reasons)}],
                        held + decision.rejected_candidates, {}, {}, refreshed, spec, decision.approval_reasons)
        cands, rejected, budgets, billing = [], list(decision.rejected_candidates), {}, {}
        for cand in self._cands(decision):
            key = (cand.provider, cand.model)
            reason = None
            if cand.provider == "claude_code":
                reason = ("claude_headless_disabled", "Claude headless execution is disabled")
            elif allowed_providers is not None and cand.provider not in allowed_providers:
                reason = ("provider_not_authorized", "provider is outside the operator-authorized set")
            elif key in exclude or cand.provider in exclude_providers:
                reason = ("already_attempted", "this provider/model failed or was already attempted for this task")
            elif cand.requires_approval and not approved:
                reason = self._approval_rejection(cand, [])
            if reason is None and check_billing:
                if cand.provider not in billing:
                    billing[cand.provider] = self.adapter(cand.provider).billing_verdict()
                v = billing[cand.provider]
                if v.get("verdict") != "subscription":
                    reason = ("billing_not_verified", f"subscription-only billing not verified "
                                                      f"({v.get('verdict')}: {v.get('reason', '')})")
                elif self._m(cand).plan_routing and not plan_mode_verified(self._m(cand), v.get("plan")):
                    reason = ("billing_mode_unverified",
                              f"account plan {v.get('plan')!r} no longer fixes this model's billing pool")
            if reason is None:
                b = self.rt.budgets.preview(cand.provider, task_id_for_budget, cand.unknown_quota)
                budgets[cand.provider] = b
                if b["would_be_denied"]:
                    reason = ("local_budget_" + b["would_be_denied"]["code"], b["would_be_denied"]["detail"])
            if reason:
                rejected.append(self._rejection(cand, *reason))
            else:
                cands.append(cand)
        for p in providers:
            budgets.setdefault(p, self.rt.budgets.preview(p, task_id_for_budget))
        status = DELEGATE if cands else NO_ELIGIBLE_PROVIDER
        held = [] if cands else [[r["provider"], r["model"], r["reasons"][0]["code"]]
                                 for r in rejected if r["reasons"][0]["stage"] == "coordinator"]
        blockers = [] if cands else [{"code": "no_executable_candidate",
                                      "detail": "every routed candidate was rejected by coordinator checks: "
                                                + "; ".join(f"{p}/{m}: {c}" for p, m, c in held),
                                      "rejected": held}]
        return Plan(spec.task_id, status, decision, cands, blockers, rejected, budgets, billing, refreshed, spec,
                    decision.approval_reasons)

    @staticmethod
    def _rejection(cand: Candidate, code: str, detail: str) -> dict[str, Any]:
        return {"provider": cand.provider, "model": cand.model, "first_failed_stage": "coordinator",
                "reasons": [{"stage": "coordinator", "code": code, "detail": detail}]}

    @staticmethod
    def _approval_rejection(cand: Candidate, task_reasons: list[str]) -> tuple[str, str]:
        """Name the quota problem (e.g. stale evidence) when it is why approval is needed."""
        code = cand.quota.get("code")
        if cand.requires_approval and code and code != "quota_unknown":
            return code, f"{cand.quota.get('detail', '')} (operator approval required)"
        return "approval_required", ("; ".join(task_reasons)
                                     or "quota evidence requires operator approval for this candidate")

    def _cands(self, decision: RoutingDecision) -> list[Candidate]:
        out = []
        for c in decision.ordered_candidates:
            q = c.get("quota") or {}
            out.append(Candidate(
                provider=c["provider"], model=c["model"], effort=c.get("effort"), quota=q,
                requires_approval=bool(q.get("requires_approval")), unknown_quota=bool(q.get("unknown_quota")),
                groups=list(q.get("quota_groups") or []), snapshot_refs=list(q.get("quota_snapshot_refs") or []),
                rank=c.get("rank", 0)))
        return out

    # ------------------------------------------------------------------ dry run
    def dry_run(self, task_input: Any, *, approved: bool = False, refresh: bool = True,
                check_billing: bool = True, allowed_providers: set[str] | None = None) -> dict[str, Any]:
        """Everything the real run would decide; no inference, no reservation, no state written."""
        plan = self.plan(task_input, approved=approved, refresh=refresh, check_billing=check_billing,
                         allowed_providers=allowed_providers)
        d = plan.decision
        selected = plan.candidates[0] if plan.candidates else None
        circuits = self.rt.circuits.status()
        fb_applies = self.fallback_enabled and plan.spec is not None and plan.spec.execution_mode == "analysis"
        return redact_obj({
            "dry_run": True, "inference_invoked": False, "budget_consumed": False,
            "logical_task_id": plan.task_id, "decision_status": plan.status,
            "selected": None if not selected else {"provider": selected.provider, "model": selected.model},
            "requested_effort": None if not selected else selected.effort,
            "required_quota_groups": None if not selected else selected.groups,
            "quota_evidence": None if not selected else {
                "snapshot_refs": selected.snapshot_refs, "assessment": selected.quota},
            "quota_groups": {} if d is None else d.quota_groups,
            "quota_refresh": plan.quota_refresh,
            "rejected_candidates": plan.rejected,
            "ordered_fallback_candidates": [c.to_dict() for c in plan.candidates[1:]] if fb_applies else [],
            "fallback_policy": {"enabled": self.fallback_enabled, "max_total_attempts": self.max_attempts,
                                "recoverable_failures": sorted(k.value for k in self.recoverable),
                                "applies_to": "approved analysis-only tasks"},
            "local_budgets": plan.budgets,
            "billing_checks": plan.billing,
            "blockers": plan.blockers,
            "approval_reasons": plan.approval_reasons or [],
            "open_circuits": [c for c in circuits if c["state"] != "CLOSED"],
            "warnings": [] if d is None else d.warnings,
        })

    # ------------------------------------------------------------------ execution
    def execute(self, task_input: Any, prompt: str | None = None, *, approved: bool = False,
                refresh: bool = True, allowed_providers: set[str] | None = None,
                max_attempts: int | None = None) -> dict[str, Any]:
        """``allowed_providers`` / ``max_attempts`` only ever *narrow* what the configuration permits
        (used by the MCP layer to bind an operator authorization); None keeps the Phase 4C behaviour."""
        self._recover_interrupted()
        attempt_limit = self.max_attempts if max_attempts is None else min(self.max_attempts, max(1, max_attempts))
        plan = self.plan(task_input, approved=approved, refresh=refresh, allowed_providers=allowed_providers)
        spec = plan.spec
        if not plan.can_execute:
            if spec is not None and plan.status != INVALID_TASK:
                self._record_blocked(spec, plan)
            return self._outcome(plan.task_id, plan.status, plan, [], None, stop_reason=self._why(plan))
        assert spec is not None
        tasks = self.rt.tasks
        tasks.create(spec.task_id, spec.objective, list(spec.acceptance_criteria), spec.workspace,
                     list(spec.relevant_files))
        tasks.advance(spec.task_id, "validated")
        tasks.advance(spec.task_id, "routed")
        tasks.advance(spec.task_id, "quota_checked", pending=["execute selected candidate"])
        prompt = prompt or self.default_prompt(spec, self.handoff(spec)["text"])

        attempts: list[dict[str, Any]] = []
        tried: set[tuple[str, str]] = set()
        excluded_providers: set[str] = set()
        started = time.monotonic()
        fallback_reason: str | None = None
        final: dict[str, Any] | None = None
        cands = list(plan.candidates)
        while True:
            cand = self._next_candidate(cands, tried, excluded_providers)
            if cand is None:
                final = {"status": BLOCKED, "stop_reason": "no further executable candidate"}
                break
            res = self._run_attempt(spec, prompt, cand, len(attempts) + 1, fallback_reason)
            if res["status"] == "denied":
                # Reservation refused. Per-provider limits let another provider try; anything else stops.
                if res["code"] in PER_PROVIDER_BUDGET_CODES or res["code"] == "circuit_open":
                    excluded_providers.add(cand.provider)
                    continue
                final = {"status": BLOCKED, "stop_reason": f"local budget: {res['code']} ({res['detail']})"}
                break
            attempts.append(res["record"])
            tried.add((cand.provider, cand.model))
            if res["status"] == "success":
                final = {"status": SUCCESS, "response": res["response"]}
                break
            kind: FailureKind = res["kind"]
            ok, why = self._may_fall_back(spec, kind, res, len(attempts), plan, approved, attempt_limit)
            if not ok:
                review = kind in (FailureKind.AMBIGUOUS_EXECUTION, FailureKind.WORKSPACE_MODIFIED)
                final = {"status": REQUIRES_REVIEW if review else FAILED, "stop_reason": why,
                         "failure_kind": kind.value, "diagnostic": res.get("diagnostic")}
                break
            # Re-plan from fresh state: exhausted groups, opened circuits and budgets are re-evaluated.
            if kind in (FailureKind.TRANSIENT_NETWORK_FAILURE, FailureKind.RATE_LIMITED):
                excluded_providers.add(cand.provider)
            nxt = self.plan(spec, approved=approved, refresh=True, exclude=tried,
                            exclude_providers=excluded_providers, task_id_for_budget=spec.task_id,
                            allowed_providers=allowed_providers)
            cands = nxt.candidates
            if not nxt.can_execute:
                final = {"status": FAILED, "failure_kind": kind.value,
                         "stop_reason": f"{kind.value}: no safe alternative remains ({self._why(nxt)})"}
                break
            fallback_reason = f"{kind.value} on {cand.provider}:{cand.model}"
        return self._finalise(spec, plan, attempts, final, time.monotonic() - started)

    # ------------------------------------------------------------------ one attempt (steps 7-11)
    def _run_attempt(self, spec: TaskSpec, prompt: str, cand: Candidate, number: int,
                     fallback_reason: str | None) -> dict[str, Any]:
        attempt_id = f"{spec.task_id}-a{number}-{uuid.uuid4().hex[:8]}"
        started_at = iso(self.clock.now())
        try:                                                                       # 7. atomic reservation
            resv = self.rt.budgets.reserve(spec.task_id, attempt_id, cand.provider, cand.groups, cand.unknown_quota)
        except BudgetDenied as exc:
            return {"status": "denied", "code": exc.code, "detail": exc.detail}
        owner = attempt_id
        try:
            held = self.rt.circuits.acquire_probes(cand.provider, cand.model, cand.groups, owner)
        except ProbeUnavailable as exc:
            self.rt.budgets.release(attempt_id)
            return {"status": "denied", "code": "circuit_open", "detail": str(exc)}
        adapter = self.adapter(cand.provider)
        try:
            self.rt.tasks.advance(spec.task_id, "executing")
            self.rt.budgets.mark_running(attempt_id)
            before, complete_before = workspace_fingerprint(spec.workspace)
            eff = (cand.effort or {}).get("provider_value")
            req = TaskRequest(prompt=prompt, workspace=spec.workspace, mode="analysis", model=cand.model, effort=eff,
                              timeout_seconds=resv.max_seconds, task_id=attempt_id)
            result: TaskResult = adapter.execute(req)                              # 8. execute
            after, complete_after = workspace_fingerprint(spec.workspace)
            changed = diff_fingerprints(before, after)
            verifiable = complete_before and complete_after
        except BaseException:
            self.rt.circuits.release_probes(held, owner)
            raise
        self.rt.tasks.advance(spec.task_id, "normalizing")                       # 9. normalise
        never_started = result.status == "refused"
        kind: FailureKind | None = None
        if result.status != "success":
            kind = kind_from_category(result.error_category)
        if changed:
            kind = FailureKind.WORKSPACE_MODIFIED
        if never_started:
            self.rt.budgets.release(attempt_id)
        else:
            self.rt.budgets.finish(attempt_id, result.duration_s)
        status = "success" if kind is None else ("workspace_modified" if kind == FailureKind.WORKSPACE_MODIFIED
                                                  else result.status)
        record = {                                                                  # 10. record attempt
            "attempt_id": attempt_id, "logical_task_id": spec.task_id, "attempt_number": number,
            "provider": cand.provider, "requested_model": cand.model,
            "actual_model": result.actual_model or UNKNOWN,
            "requested_effort": (cand.effort or {}).get("applied"),
            "quota_groups": list(cand.groups), "quota_snapshot_refs": list(cand.snapshot_refs),
            "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
            "duration_s": result.duration_s, "status": status,
            "error_category": result.error_category if kind else "none",
            "failure_kind": kind.value if kind else None, "fallback_reason": fallback_reason,
            "started_at": started_at, "provider_started": not never_started,
            "workspace_changed_files": len(changed), "workspace_verifiable": verifiable,
            "output_truncated": result.output_truncated,
        }
        # 11. health + quota-group state
        effect = None
        model = self._m(cand)
        if kind is None:
            self.rt.circuits.record_success(cand.provider, cand.model, cand.groups)
        elif kind == FailureKind.QUOTA_EXHAUSTED:
            # Only a model that draws from exactly one group identifies the exhausted group reliably.
            ident = list(model.quota_group_ids) if model and len(model.quota_group_ids) == 1 \
                and model.quota_consumption_policy == "shared_group" else []
            effect = self.rt.circuits.record_failure(kind, cand.provider, cand.model, cand.groups,
                                                     result.error_message or "", identified_groups=ident)
            if self.rt.quota.live_groups(cand.provider):
                try:
                    self.rt.quota.refresh_live(cand.provider, force=True)
                except Exception:
                    pass
        elif kind not in (FailureKind.UNSAFE_REQUEST, FailureKind.CONFIGURATION, FailureKind.LOCAL_BUSY):
            effect = self.rt.circuits.record_failure(kind, cand.provider, cand.model, cand.groups,
                                                     result.error_message or "",
                                                     retry_after_s=result.retry_after_s, retry_at=result.retry_at)
        self.rt.circuits.release_probes(held, owner)
        note_outcome(self.rt.quota, cand.provider, cand.model, kind)
        record["circuit_effect"] = effect
        self._persist_attempt(record, final=False)
        self.rt.tasks.add_attempt(spec.task_id, {**record, "model": cand.model})
        return {"status": "success" if kind is None else "failed", "record": record, "kind": kind,
                "changed": changed, "verifiable": verifiable, "response": result.response_text,
                "diagnostic": result.diagnostic}

    # ------------------------------------------------------------------ fallback policy
    def _may_fall_back(self, spec: TaskSpec, kind: FailureKind, res: dict[str, Any], attempts: int, plan: Plan,
                       approved: bool, attempt_limit: int | None = None) -> tuple[bool, str]:
        attempt_limit = self.max_attempts if attempt_limit is None else attempt_limit
        if kind == FailureKind.WORKSPACE_MODIFIED:
            return False, (f"{res['record']['workspace_changed_files']} file(s) changed during an analysis-only "
                           "attempt: possible unauthorized side effects; no fallback, operator review required")
        if kind == FailureKind.AMBIGUOUS_EXECUTION:
            return False, "execution outcome is ambiguous: never replayed automatically; operator review required"
        if kind == FailureKind.BILLING_AMBIGUITY:
            return False, "billing ambiguity: failing closed with no fallback"
        if kind == FailureKind.PERMISSION_DENIED:
            return False, "permission denied: stopped without attempting to circumvent permissions"
        if kind == FailureKind.UNSAFE_REQUEST:
            return False, "unsafe request refused by the execution layer"
        if kind == FailureKind.MISSING_OUTPUT:
            return False, ("provider reported success but returned no answer: the task is incomplete and is not "
                           "replayed automatically")
        if not self.fallback_enabled:
            return False, "fallback is disabled"
        if spec.execution_mode != "analysis":
            return False, "fallback is limited to analysis-only tasks"
        if kind not in self.recoverable:
            return False, f"{kind.value} is not a recoverable failure under the fallback policy"
        if not res["verifiable"]:
            return False, "workspace could not be fingerprinted, so it cannot be shown unchanged"
        if attempts >= attempt_limit:
            return False, f"attempt limit reached ({attempt_limit} provider attempts per logical task)"
        if plan.decision is not None and plan.decision.approval_required and not approved:
            return False, "task was not approved for execution; fallback requires approval"
        return True, "recoverable failure on an approved analysis-only task"

    @staticmethod
    def _next_candidate(cands: list[Candidate], tried: set, excluded: set) -> Candidate | None:
        for c in cands:
            if (c.provider, c.model) not in tried and c.provider not in excluded:
                return c
        return None

    # ------------------------------------------------------------------ persistence / output
    def _persist_attempt(self, rec: dict[str, Any], final: bool) -> None:
        with self.rt.db.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO attempts(attempt_id, task_id, attempt_number, provider, requested_model, "
                "actual_model, requested_effort, quota_groups, quota_snapshot_refs, input_tokens, output_tokens, "
                "duration_s, status, error_category, failure_kind, fallback_reason, started_at, final) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rec["attempt_id"], rec["logical_task_id"], rec["attempt_number"], rec["provider"],
                 rec["requested_model"], rec["actual_model"], rec["requested_effort"], ",".join(rec["quota_groups"]),
                 ",".join(str(x) for x in rec["quota_snapshot_refs"]), rec["input_tokens"], rec["output_tokens"],
                 rec["duration_s"], rec["status"], rec["error_category"], rec["failure_kind"], rec["fallback_reason"],
                 rec["started_at"], 1 if final else 0))
        self.usage_log.record({
            "task_id": rec["attempt_id"], "logical_task_id": rec["logical_task_id"], "attempt_id": rec["attempt_id"],
            "attempt_number": rec["attempt_number"], "provider": rec["provider"],
            "requested_model": rec["requested_model"], "actual_model": rec["actual_model"],
            "requested_effort": rec["requested_effort"], "quota_groups": rec["quota_groups"],
            "quota_snapshot_refs": rec["quota_snapshot_refs"], "mode": "analysis", "status": rec["status"],
            "error_category": rec["error_category"], "failure_kind": rec["failure_kind"],
            "duration_s": rec["duration_s"], "input_tokens": rec["input_tokens"],
            "output_tokens": rec["output_tokens"], "fallback_reason": rec["fallback_reason"], "kind": "attempt"})

    def _finalise(self, spec: TaskSpec, plan: Plan, attempts: list[dict[str, Any]], final: dict[str, Any],
                  elapsed: float) -> dict[str, Any]:
        status = final["status"]
        tasks = self.rt.tasks
        if attempts:
            with self.rt.db.tx() as c:
                c.execute("UPDATE attempts SET final=1 WHERE attempt_id=?", (attempts[-1]["attempt_id"],))
        if status == SUCCESS:
            tasks.finish(spec.task_id, "SUCCESS", "completed", resumable=False)
        elif status == REQUIRES_REVIEW:
            tasks.finish(spec.task_id, "REQUIRES_REVIEW", "requires_review",
                         pending=["operator must review the workspace and provider state before any re-run"],
                         resumable=False, note="do not replay automatically")
        elif status == BLOCKED:
            tasks.finish(spec.task_id, "BLOCKED", "blocked", pending=["resolve the blocker, then re-run"])
        else:
            tasks.finish(spec.task_id, "FAILED", "failed", pending=["re-route after the failure cause is resolved"])
        out = self._outcome(spec.task_id, status, plan, attempts, final.get("response"),
                            stop_reason=final.get("stop_reason"), failure_kind=final.get("failure_kind"),
                            diagnostic=final.get("diagnostic"))
        out["aggregate_duration_s"] = round(elapsed, 3)
        return out

    def _outcome(self, task_id, status, plan: Plan, attempts, response, stop_reason=None,
                 failure_kind=None, diagnostic=None) -> dict[str, Any]:
        return redact_obj({
            "logical_task_id": task_id, "final_status": status, "attempt_count": len(attempts),
            "fallback_used": len(attempts) > 1, "attempts": attempts, "failure_kind": failure_kind,
            "stop_reason": stop_reason, "blockers": plan.blockers, "rejected_candidates": plan.rejected,
            "approval_reasons": plan.approval_reasons or [],
            "response": response,   # returned to the caller only; never written to logs or task state
            "diagnostic": diagnostic,   # same rule
        })

    def _why(self, plan: Plan) -> str:
        return "; ".join(b.get("detail", b.get("code", "")) for b in plan.blockers) or plan.status

    def _record_blocked(self, spec: TaskSpec, plan: Plan) -> None:
        tasks = self.rt.tasks
        tasks.create(spec.task_id, spec.objective, list(spec.acceptance_criteria), spec.workspace,
                     list(spec.relevant_files))
        final = {"NO_ELIGIBLE_PROVIDER": "NO_ELIGIBLE_PROVIDER", "APPROVAL_REQUIRED": "APPROVAL_REQUIRED"}.get(
            plan.status, "BLOCKED")
        tasks.finish(spec.task_id, final, "blocked", pending=[self._why(plan)[:250]])

    def _recover_interrupted(self) -> None:
        """Crash recovery: tasks whose reservation expired are flagged for review, never replayed."""
        for r in self.rt.budgets.recover():
            st = self.rt.tasks.get(r["task_id"])
            if st and st["final_status"] is None:
                self.rt.tasks.finish(r["task_id"], "INTERRUPTED", "requires_review",
                                     pending=["a provider attempt was interrupted; operator review required"],
                                     resumable=False, note="interrupted attempt; never replayed automatically")

    @staticmethod
    def handoff(spec: TaskSpec) -> dict[str, Any]:
        """Project context selected for this task from ``<workspace>/.ai/`` (empty when absent or unreadable)."""
        try:
            return ProjectContext(spec.workspace).select(spec.task_id, spec.objective, spec.relevant_files,
                                                         spec.acceptance_criteria)
        except (OSError, ValueError):
            return {"text": "", "sections": [], "decisions": [], "findings": [], "chars": 0}

    @staticmethod
    def default_prompt(spec: TaskSpec, context: str = "") -> str:
        parts = [spec.objective.strip()]
        if spec.acceptance_criteria:
            parts.append("Acceptance criteria:\n" + "\n".join(f"- {c}" for c in spec.acceptance_criteria))
        if spec.relevant_files:
            parts.append("Relevant files:\n" + "\n".join(f"- {f}" for f in spec.relevant_files))
        if context:
            parts.append("Project context (selected for this task; findings were verified by the lead engineer):\n"
                         + context)
        parts.append("This is a read-only analysis task. Do not create, modify or delete any file. "
                     "You may read and search files, but shell commands (including running tests) are not "
                     "available and a denied command ends your turn without an answer: reason from the source "
                     "instead. Always finish with your complete answer as plain text.")
        return "\n\n".join(parts)
