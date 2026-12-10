"""Tool logic for the MCP server: a thin composition of the existing Phase 4A-4C services.

No routing, quota, budget, circuit-breaker or provider logic lives here. Every call builds fresh
runtime services so nothing (quota, health, billing, authorization, circuits) is ever served from a
stale in-process cache. This module is protocol-agnostic and standard-library only: it returns plain
dicts, which ``tools.py`` exposes over MCP.

Security stance
* Caller-supplied selection, permissions, approvals and prompts are never trusted. Live execution
  requires an operator-created execution session (see authorization.py); ``approved`` is always False.
* Provider output is untrusted data and is framed as such.
* Operator-only operations (quota overrides, circuit reset, policy/eligibility/billing changes,
  authorization changes) have no code path here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from typing import Any, Callable

from ..clock import Clock, SystemClock, iso, parse_ts
from ..config import Config, PROVIDER_NAMES
from ..coordinator import Coordinator
from ..intelligence import EXTERNAL_PROVIDERS, Refresher, availability, catalog
from ..project_context import KINDS as CONTEXT_KINDS, ProjectContext, task_snapshot
from ..routing.context import build_router
from ..routing.engine import DELEGATE
from ..routing.schema import TASK_ID_RE, TaskSpec, TaskValidationError
from ..runtime import Runtime, build_runtime
from ..usage import usage_summary
from . import response_formatter as rf
from .authorization import AuthorizationDenied, Authorizer
from .settings import McpSettings
from .store import McpStore
from .workspace import WorkspaceError, check_relevant_files, is_within

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{7,127}$")
REUSABLE_TASK_FINALS = ("BLOCKED", "NO_ELIGIBLE_PROVIDER", "APPROVAL_REQUIRED", "INVALID_TASK")
CANCEL_UNSUPPORTED = (
    "Cancellation is not supported. The execution engine runs each provider attempt as a blocking child "
    "process with no cancellation handle shared with the MCP layer, so a reliable, race-free cancel (process "
    "tree termination plus reservation release) cannot be guaranteed. Every attempt is bounded by "
    "budgets.max_attempt_seconds; on timeout the engine terminates the whole process tree and the task is "
    "recorded as failed. An orphaned attempt (server killed) is recovered as INTERRUPTED and never replayed.")


def _err(code: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "detail": detail}, **extra}


def spec_hash(spec: TaskSpec) -> str:
    return hashlib.sha256(json.dumps(spec.to_dict(), sort_keys=True).encode("utf-8")).hexdigest()


class OrchestratorService:
    def __init__(self, config: Config, settings: McpSettings, store: McpStore | None = None, *,
                 clock: Clock | None = None, adapter_factory: Callable[[str], Any] | None = None,
                 project_override: str | None = None):
        self.config, self.settings = config, settings
        self.clock = clock or SystemClock()
        self.store = store or McpStore(config.state_dir / "mcp.db", self.clock)
        self.store.stale_s = settings.execution_stale_s
        self.auth = Authorizer(self.store, self.clock)
        self.adapter_factory = adapter_factory
        self.project_override = project_override

    # ------------------------------------------------------------------ plumbing
    def _rt(self) -> Runtime:
        return build_runtime(self.config, self.clock, self.adapter_factory)

    def _router(self, rt: Runtime):
        return build_router(self.config, self.project_override, runtime=rt)

    def _fresh_router(self, rt: Runtime):
        """Refresh stale login, catalog and quota evidence (read-only, cached, single-flight), then route."""
        Refresher(self.config, rt, self._adapter).ensure(EXTERNAL_PROVIDERS)
        return self._router(rt)

    def _coordinator(self, rt: Runtime, router) -> Coordinator:
        return Coordinator(self.config, rt, router, adapter_factory=self.adapter_factory)

    def _adapter(self, name: str):
        if self.adapter_factory is not None:
            return self.adapter_factory(name)
        from ..providers import get_adapter

        return get_adapter(name, self.config)

    def _out(self, payload: dict[str, Any]) -> dict[str, Any]:
        return rf.finalize(payload, self.settings.limit("max_response_chars"))

    def _prepare(self, task: Any, router) -> tuple[TaskSpec | None, dict[str, Any] | None]:
        """Authorize + canonicalise the workspace, then validate the task with the Phase 4B schema."""
        if not isinstance(task, dict):
            return None, _err("invalid_task", "task must be an object")
        try:
            decision = self.auth.authorize_workspace(task.get("workspace"))
        except WorkspaceError as exc:
            return None, _err(exc.code, exc.detail)
        task = {**task, "workspace": decision.canonical}
        try:
            spec = TaskSpec.from_dict(task, router.policies.capability_vocabulary, router.registry.providers)
        except TaskValidationError as exc:
            return None, _err("invalid_task", "; ".join(exc.errors[: self.settings.limit("max_blockers")]))
        problems = check_relevant_files(decision.canonical, spec.relevant_files)
        if problems:
            return None, _err("relevant_file_outside_workspace", "; ".join(problems[:5]))
        return spec, None

    # ------------------------------------------------------------------ orchestrator_status
    def orchestrator_status(self) -> dict[str, Any]:
        rt = self._rt()
        router = self._router(rt)
        providers: dict[str, Any] = {}
        actions: list[str] = []
        for name in PROVIDER_NAMES:
            if not self.config.providers[name].enabled:
                providers[name] = {"enabled": False}
                continue
            try:
                h = self._adapter(name).health_check()      # discovery/auth queries only: never inference
            except Exception as exc:
                h = {"status": "error", "error": type(exc).__name__}
            billing = h.get("billing") or {}
            blocks = rt.circuits.check(name, None, [])
            models = [m for m in router.registry.models if m.provider == name]
            eligible = [m for m in models if self._eligible(router, m)[0]]
            providers[name] = {
                "enabled": True, "health": h.get("status"), "authenticated": h.get("authenticated"),
                "billing_verdict": billing.get("verdict", "unknown"),
                "billing_detail": rf.clean_text(billing.get("reason", ""))[:200] or None,
                "models": {"registered": len(models), "eligible": len(eligible)},
                "circuit_blocks": [{"scope": b["scope"], "state": b["state"], "blocker": b["blocker"],
                                    "retry_at": b["retry_at"]} for b in blocks],
                "overage_protection_confirmed": rt.quota.overage_confirmed(name),
                "headless_execution": "disabled by policy" if name == "claude_code" else "analysis-only",
            }
            if name != "claude_code":
                if billing.get("verdict") != "subscription":
                    actions.append(f"{name}: subscription billing not verified ({billing.get('verdict', 'unknown')}); "
                                   "live execution is blocked")
                if not rt.quota.overage_confirmed(name):
                    actions.append(f"{name}: overage protection not confirmed by the operator "
                                   "(`quota confirm-overage`)")
        circuits = [c for c in rt.circuits.status() if c["state"] != "CLOSED"]
        latched = [g for g, s in rt.quota.evaluate_all().items() if s.latched]
        for c in circuits:
            actions.append(f"circuit {c['scope_type']}:{c['scope_id']} is {c['state']} ({c['blocker']})")
        for g in latched:
            actions.append(f"quota group {g} is latched exhausted; a fresh snapshot is needed")
        review = [s["task_id"] for s in rt.tasks.list(200) if s["current_stage"] == "requires_review"]
        review += [t for t in rt.tasks.interrupted() if t not in review]
        for t in review[:5]:
            actions.append(f"task {t} requires operator review (never replayed automatically)")
        sessions = self.store.sessions(active_only=True)
        workspaces = self.store.workspaces()
        if not workspaces:
            actions.append("no workspaces are allowlisted (`mcp-auth allow-workspace`); every request is refused")
        if not sessions:
            actions.append("no active execution session: delegate_task runs dry-run only until the operator grants "
                           "one (`mcp-auth grant`)")
        cap = self.settings.limit("max_list_items")
        return self._out({
            "ok": True,
            "execution_mode": {
                "default": "dry_run",
                "live_execution": ("operator_authorized_sessions_only" if self.settings.live_execution_enabled
                                   else "disabled_by_server_settings"),
                "allowed_task_modes": list(self.config.execution["allowed_execution_modes"]),
                "paid_api_fallback": False, "claude_headless_execution": "disabled",
                "max_concurrent_workers": self.config.execution["max_concurrent_workers"]},
            "providers": providers,
            "active_circuit_breakers": [{"scope": f"{c['scope_type']}:{c['scope_id']}", "state": c["state"],
                                         "blocker": c["blocker"], "retry_at": c["open_until"]}
                                        for c in circuits][:cap],
            "latched_quota_groups": latched,
            "authorization": {"allowlisted_workspaces": len(workspaces),
                              "active_sessions": [{"workspace": s["workspace"], "providers": s["providers"],
                                                   "expires_at": s["expires_at"],
                                                   "attempts_remaining": s["max_attempts"] - s["attempts_used"]}
                                                  for s in sessions][:cap]},
            "operator_actions": actions[: self.settings.limit("max_blockers")],
        })

    # ------------------------------------------------------------------ list_models
    @staticmethod
    def _eligible(router, m) -> tuple[bool, str | None]:
        prov = router.registry.providers.get(m.provider)
        if prov is None or not prov.routable:
            return False, "provider is not routable (Claude headless execution is disabled)"
        if not m.enabled:
            return False, "model is disabled in the registry"
        if m.subscription_eligibility != "confirmed":
            return False, f"subscription eligibility is {m.subscription_eligibility}"
        if m.billing_class == "routing_ambiguous":
            return False, "billing behaviour of automatic routing is unverified; blocked"
        return True, None

    def list_models(self, provider: str | None = None, capability: str | None = None,
                    include_ineligible: bool = False, include_discovered: bool = False,
                    limit: int | None = None, offset: int = 0) -> dict[str, Any]:
        if provider is not None and provider not in PROVIDER_NAMES:
            return _err("invalid_provider", f"provider must be one of {list(PROVIDER_NAMES)}")
        page = min(limit or self.settings.limit("max_models_page_size"), self.settings.limit("max_models_page_size"))
        offset = max(0, min(int(offset), self.settings.limit("max_models_offset")))
        rt = self._rt()
        router = self._router(rt)
        if include_discovered:
            if provider is None:
                return _err("provider_required", "include_discovered needs a provider (bounded, paginated listing)")
            live = self._adapter(provider).list_models()
            ids = [m.get("id") for m in (live.get("models") or []) if isinstance(m, dict) and m.get("id")]
            registered = {m.model_id for m in router.registry.models if m.provider == provider}
            chunk = ids[offset: offset + page]
            return self._out({
                "ok": True, "provider": provider, "source": "provider CLI model listing (read-only)",
                "supported": bool(live.get("supported")), "total": len(ids), "offset": offset, "limit": page,
                "next_offset": offset + page if offset + page < len(ids) else None,
                "models": [{"model_id": i, "registered": i in registered} for i in chunk],
                "note": "unregistered models are never routed; eligibility comes from the operator's registry"})
        rows = []
        for m in router.registry.models:
            if provider and m.provider != provider:
                continue
            if capability and capability not in m.capability_tags:
                continue
            ok, why = self._eligible(router, m)
            if not ok and not include_ineligible:
                continue
            rows.append({"provider": m.provider, "model_id": m.model_id, "eligible": ok,
                         **({} if ok else {"ineligible_reason": why}),
                         "capabilities": list(m.capability_tags), "cost_tier": m.relative_cost_tier,
                         "efforts": list(m.supported_efforts), "billing_class": m.billing_class,
                         "quota_groups": list(m.quota_group_ids), "quota_policy": m.quota_consumption_policy,
                         "execution_modes": list(router.registry.providers[m.provider].execution_modes),
                         **availability(m, rt)})
        chunk = rows[offset: offset + page]
        registered = {(m.provider, m.model_id) for m in router.registry.models}
        restricted = {p: sum(1 for i, e in (catalog(rt.quota, p) or {}).get("models", {}).items()
                             if e.get("listed") and (p, i) not in registered)
                      for p in EXTERNAL_PROVIDERS if not provider or p == provider}
        return self._out({"ok": True, "source": "operator model registry (not a live listing)",
                          "discovered_but_restricted": restricted,
                          "total": len(rows), "offset": offset, "limit": page,
                          "next_offset": offset + page if offset + page < len(rows) else None, "models": chunk})

    # ------------------------------------------------------------------ get_quota
    def get_quota(self, provider: str | None = None, refresh: bool = False) -> dict[str, Any]:
        if provider is not None and provider not in PROVIDER_NAMES:
            return _err("invalid_provider", f"provider must be one of {list(PROVIDER_NAMES)}")
        rt = self._rt()
        refreshed: dict[str, Any] = {}
        if refresh:       # read-only provider usage command (e.g. `agy usage`); never an inference call
            for p in ([provider] if provider else sorted({g.provider for g in rt.quota_config.groups.values()})):
                try:
                    r = rt.quota.refresh_live(p, force=True)
                except Exception as exc:
                    r = {"supported": True, "refreshed": False, "error": type(exc).__name__}
                refreshed[p] = {k: r[k] for k in ("supported", "refreshed", "detail", "error") if k in r}
        groups = []
        for gid, st in rt.quota.evaluate_all().items():
            if provider and st.provider != provider:
                continue
            groups.append({
                "provider": st.provider, "quota_group": gid, "kind": st.kind,
                "availability": st.availability_status, "freshness": st.freshness_status,
                "remaining_percentage": (None if st.effective_remaining is None
                                         else round(st.effective_remaining * 100, 2)),
                "constraint_window": st.effective_window, "exhaustion_latched": st.latched,
                "blocking_reasons": st.reasons,
                "windows": [{"window": w.window_type, "remaining_percentage": w.remaining_percentage,
                             "freshness": w.freshness_status, "observed_at": w.observed_at,
                             "reset_at": w.reset_at, "reset_date": w.reset_date, "reset_status": w.reset_status,
                             "source": w.source_kind or w.source} for w in st.windows],
            })
        budgets = {}
        for p in sorted({g["provider"] for g in groups}):
            if p == "claude_code":
                continue
            b = rt.budgets.preview(p)
            budgets[p] = {k: b[k] for k in ("calls_last_hour", "max_calls_per_hour", "calls_last_24h",
                                            "max_calls_per_day", "running_workers", "max_concurrent_workers",
                                            "max_attempt_seconds", "would_be_denied")}
        return self._out({
            "ok": True, "groups": groups, "live_refresh": refreshed or "not requested (cached evidence)",
            "local_budgets": budgets, "local_budgets_are": "local safety limits, not official subscription limits",
            "notes": ["unknown stays unknown; stale evidence is never treated as available quota",
                      "token usage is never used to infer remaining subscription quota"]})

    def _session(self, spec: TaskSpec) -> tuple[dict[str, Any] | None, str | None]:
        """The session live execution would use (same choice as ``require_live``), or why there is none."""
        usable, reason = self.auth.sessions_for(spec.workspace, spec.task_id)
        return (usable[0] if usable else None), reason

    def _rejections(self, rejected: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """One compact row per rejected candidate; authorized providers first so the cap never hides them."""
        rows = []
        for r in sorted(rejected, key=lambda r: r["reasons"][0]["code"] == "provider_not_authorized"):
            first, *rest = r["reasons"]
            rows.append({"provider": r["provider"], "model": r["model"], "code": first["code"],
                         "detail": rf.clean_text(first["detail"])[:200],
                         **({"also": [x["code"] for x in rest]} if rest else {})})
        return rows[: self.settings.limit("max_list_items")]

    # ------------------------------------------------------------------ route_task
    def route_task(self, task: Any) -> dict[str, Any]:
        rt = self._rt()
        spec, err = self._prepare(task, self._router(rt))
        if err:
            return err
        router = self._fresh_router(rt)          # rank on the evidence execution will see; never inference
        session, _ = self._session(spec)
        allowed = set(session["providers"]) if session else None
        d =router.route(spec, allowed_providers=allowed)      # deterministic; never invokes inference
        dd = d.to_dict()
        cap = self.settings.limit("max_list_items")
        ordered = dd.get("ordered_candidates") or []
        fallbacks = [{"provider": c["provider"], "model": c["model"]} for c in ordered[1:]]
        reasons, reasons_omitted = rf.cap_list([rf.clean_text(r) for r in d.selection_reasons], cap)
        blockers = [{"code": b.get("code"), "detail": rf.clean_text(b.get("detail", ""))} for b in d.blockers]
        row = self.store.save_decision(spec.task_id, spec_hash(spec), spec.workspace, self.settings.decision_ttl_s,
                                       {"decision_status": d.decision_status,
                                        "selected": [d.selected_provider, d.selected_model]})
        quota_groups = sorted({g for c in ordered[:1] for g in ((c.get("quota") or {}).get("quota_groups") or [])})
        effort = d.selected_effort
        return self._out({
            "ok": d.decision_status != "INVALID_TASK",
            "routing_decision_id": row["decision_id"], "expires_at": row["expires_at"],
            "task_id": spec.task_id, "decision_status": d.decision_status, "inference_invoked": False,
            "selected": None if not d.selected_provider else {
                "provider": d.selected_provider, "model": d.selected_model,
                "effort": effort.get("applied") if isinstance(effort, dict) else effort},
            "quota_groups": quota_groups,
            "session_scope": None if not allowed else sorted(allowed),
            "selection_reasons": reasons, "selection_reasons_omitted": reasons_omitted,
            "fallback_candidates": fallbacks[:cap],
            "approval_required": d.approval_required, "approval_reasons": d.approval_reasons,
            "blockers": blockers[: self.settings.limit("max_blockers")],
            "rejected_candidates": self._rejections(d.rejected_candidates), "rejected_total": len(d.rejected_candidates),
            "warnings": d.warnings[:cap],
            "next_step": ("delegate_task (dry-run first); live execution additionally needs an operator-authorized "
                          "session and a fresh pre-execution validation" if d.decision_status == DELEGATE
                          else "do not delegate; see blockers / approval_reasons"),
        })

    # ------------------------------------------------------------------ delegate_task
    def delegate_task(self, task: Any, execution_request_id: str, routing_decision_id: str | None = None,
                      dry_run: bool = True, refresh_quota: bool = False) -> dict[str, Any]:
        if not isinstance(execution_request_id, str) or not REQUEST_ID_RE.match(execution_request_id):
            return _err("invalid_request_id", "execution_request_id must be 8-128 chars of [A-Za-z0-9._:-]")
        rt = self._rt()
        router = self._router(rt)
        spec, err = self._prepare(task, router)
        if err:
            return err
        router = self._fresh_router(rt)
        sh = spec_hash(spec)
        if dry_run:
            return self._dry_run(rt, router, spec, sh, execution_request_id, routing_decision_id, refresh_quota)
        return self._live(rt, router, spec, sh, execution_request_id, routing_decision_id)

    def _decision_check(self, spec: TaskSpec, sh: str, decision_id: str | None) -> dict[str, Any]:
        if not decision_id:
            return _err("routing_decision_required", "live execution needs the routing_decision_id from route_task")
        d = self.store.get_decision(decision_id)
        if d is None:
            return _err("routing_decision_unknown", "unknown routing decision; call route_task again")
        if d["expired"]:
            return _err("routing_decision_expired", "the routing decision expired; call route_task again so quota, "
                                                    "health and authorization are re-evaluated")
        if d["spec_hash"] != sh or d["task_id"] != spec.task_id:
            return _err("routing_decision_mismatch", "the routing decision was issued for a different task "
                                                     "specification; call route_task again")
        if d["status"] != DELEGATE:
            return _err("routing_decision_not_delegable", f"the routing decision status is {d['status']}")
        return {"ok": True, "decision": d}

    def _dry_run(self, rt, router, spec, sh, request_id, decision_id, refresh) -> dict[str, Any]:
        session, reason = self._session(spec)
        allowed = set(session["providers"]) if session else None
        # inside a session live execution always refreshes quota, so the dry run must too
        out = self._coordinator(rt, router).dry_run(spec, approved=False, refresh=bool(refresh or session),
                                                    allowed_providers=allowed)
        cap = self.settings.limit("max_list_items")
        check = None
        if decision_id:
            c = self._decision_check(spec, sh, decision_id)
            check = {"valid": True} if c.get("ok") else {"valid": False, **c["error"]}
        return self._out({
            "ok": out["decision_status"] == DELEGATE, "mode": "dry_run", "task_id": spec.task_id,
            "execution_request_id": request_id, "decision_status": out["decision_status"],
            "inference_invoked": False, "budget_consumed": False,
            "would_select": out.get("selected"), "effort": out.get("requested_effort"),
            "quota_groups": out.get("required_quota_groups"),
            "fallback_candidates": [{"provider": c["provider"], "model": c["model"]}
                                    for c in out["ordered_fallback_candidates"]][:cap],
            "billing": {p: v.get("verdict") for p, v in (out.get("billing_checks") or {}).items()},
            "local_budgets": {p: {k: b.get(k) for k in ("calls_last_hour", "max_calls_per_hour", "calls_last_24h",
                                                        "max_calls_per_day", "would_be_denied")}
                              for p, b in (out.get("local_budgets") or {}).items() if p != "claude_code"},
            "blockers": [{"code": b.get("code"), "detail": rf.clean_text(b.get("detail", ""))}
                         for b in out["blockers"]][: self.settings.limit("max_blockers")],
            "approval_reasons": out.get("approval_reasons", []),
            "rejected_candidates": self._rejections(out["rejected_candidates"]),
            "rejected_total": len(out["rejected_candidates"]),
            "open_circuits": [{"scope": f"{c['scope_type']}:{c['scope_id']}", "state": c["state"]}
                              for c in out.get("open_circuits", [])][:cap],
            "routing_decision": check,
            "handoff_context": {k: v for k, v in Coordinator.handoff(spec).items() if k != "text"},
            "live_authorization": ({"authorized": True, "providers": sorted(allowed or []),
                                    "attempts_remaining": session["max_attempts"] - session["attempts_used"]}
                                   if session else {"authorized": False, "reason": reason}),
            "next_step": "re-call with dry_run=false only if the operator has granted an execution session",
        })

    def _live(self, rt, router, spec, sh, request_id, decision_id) -> dict[str, Any]:
        existing = self.store.get_execution(request_id=request_id)
        if existing is not None:         # a repeat of a known request never executes: report the recorded state
            return self._replay(existing, sh, spec)
        if not self.settings.live_execution_enabled:
            return _err("live_execution_disabled", "live execution is disabled in the MCP server settings")
        try:
            session = self.auth.require_live(spec.workspace, spec.task_id)
        except AuthorizationDenied as exc:
            return _err(exc.code, exc.detail, live_authorized=False)
        if spec.execution_mode != "analysis":
            return _err("execution_mode_not_allowed", "only analysis execution is supported")
        chk = self._decision_check(spec, sh, decision_id)
        if not chk.get("ok"):
            return chk
        remaining = (parse_ts(session["expires_at"]) - self.clock.now()).total_seconds()
        if remaining < 10:
            return _err("session_expired", "the operator's execution session is about to expire", live_authorized=False)
        b = rt.budgets.s                  # no attempt (or fallback) may outlive the session
        rt.budgets.s = dataclasses.replace(b, max_attempt_seconds=min(b.max_attempt_seconds, remaining),
                                           max_task_seconds=min(b.max_task_seconds, remaining))
        # a task id may pre-exist (CLI, or an earlier blocked request); only an unattempted blocked one is reusable
        prior = rt.tasks.get(spec.task_id)
        if prior is not None and self.store.get_execution(task_id=spec.task_id) is None and not (
                prior["final_status"] in REUSABLE_TASK_FINALS and not prior["attempts"]):
            return _err("task_id_in_use", "a task with this id already exists; use a new task_id")
        claim, row = self.store.begin_execution(request_id, spec.task_id, sh, session["session_id"])
        if claim == "task_conflict":
            return _err("task_already_delegated",
                        "this task_id was already delegated under a different execution_request_id; "
                        "duplicate inference is refused. Use get_task_status or a new task_id.",
                        delegation_state=self.store.effective_state(row))
        if claim == "same_request":
            return self._replay(row, sh, spec)
        reserved = self.store.reserve_session_attempts(session["session_id"], rt.budgets.s.max_attempts_per_task)
        if reserved < 1:
            self.store.release_execution(request_id)
            return _err("session_attempts_exhausted", "the execution session has no provider attempts left")
        try:
            out = self._coordinator(rt, router).execute(
                spec, None, approved=False, refresh=True, allowed_providers=set(session["providers"]),
                max_attempts=reserved)
        except Exception as exc:        # outcome unknown: keep the attempts consumed, never replay
            self.store.finish_execution(request_id, "ambiguous", {"error": type(exc).__name__})
            return self._out(_err("execution_error", f"execution failed unexpectedly ({type(exc).__name__}); the "
                                  "outcome is ambiguous and will not be replayed", requires_operator_review=True,
                                  task_id=spec.task_id))
        used = int(out.get("attempt_count", 0))
        self.store.refund_session_attempts(session["session_id"], reserved - used)
        started = any(a.get("provider_started") for a in out.get("attempts", []))
        summary = {"final_status": out["final_status"], "attempt_count": used,
                   "failure_kind": out.get("failure_kind"),
                   "stop_reason": rf.clean_text(out.get("stop_reason") or "")[:300], "inference_invoked": started}
        if used == 0:
            self.store.release_execution(request_id)         # nothing reached a provider: the task may be retried
        else:
            self.store.finish_execution(request_id, "completed", summary)
        self._sync_tasks(rt, spec.workspace)
        first = (out.get("attempts") or [{}])[0]
        previous = (chk["decision"]["summary"] or {}).get("selected")
        changed = bool(first and previous and [first.get("provider"), first.get("requested_model")] != previous)
        return self._out(self._compact_outcome(out, spec, request_id, session, reserved, started, changed))

    def _compact_outcome(self, out, spec, request_id, session, reserved, started, route_changed) -> dict[str, Any]:
        attempts = [{"n": a["attempt_number"], "provider": a["provider"], "model": a["requested_model"],
                     "status": a["status"], "failure_kind": a.get("failure_kind"), "duration_s": a.get("duration_s"),
                     "input_tokens": a.get("input_tokens"), "output_tokens": a.get("output_tokens"),
                     "output_truncated": a.get("output_truncated")}
                    for a in out.get("attempts", [])][: self.settings.limit("max_task_status_attempts")]
        status = out["final_status"]
        return {
            "ok": status == "SUCCESS", "mode": "live", "status": status, "task_id": spec.task_id,
            "execution_request_id": request_id, "inference_invoked": started, "idempotent_replay": False,
            "attempt_count": out["attempt_count"], "fallback_used": out["fallback_used"], "attempts": attempts,
            "failure_kind": out.get("failure_kind"), "stop_reason": out.get("stop_reason"),
            "blockers": [{"code": b.get("code"), "detail": rf.clean_text(b.get("detail", ""))}
                         for b in out.get("blockers", [])][: self.settings.limit("max_blockers")],
            "approval_reasons": out.get("approval_reasons", []),
            "requires_operator_review": status == "REQUIRES_REVIEW",
            "rejected_candidates": [] if status == "SUCCESS" else self._rejections(out.get("rejected_candidates", [])),
            "route_changed_since_decision": route_changed,
            "worker_output": rf.worker_output(out.get("response"), self.settings.limit("max_result_chars")),
            "authorization": {"session_expires_at": session["expires_at"], "attempts_reserved": reserved,
                              "providers": session["providers"]},
            # only present when the answer is missing: the provider's own stderr notice, framed as untrusted
            **({"provider_notice": rf.worker_output(out["diagnostic"], 600)} if out.get("diagnostic") else {}),
        }

    def _replay(self, row: dict[str, Any], sh: str, spec: TaskSpec) -> dict[str, Any]:
        if row["spec_hash"] != sh:
            return _err("request_id_reuse_mismatch",
                        "this execution_request_id was used for a different task specification")
        state = self.store.effective_state(row)
        base = {"mode": "live", "task_id": spec.task_id, "execution_request_id": row["request_id"],
                "idempotent_replay": True, "inference_invoked": False}
        if state == "completed":
            s = json.loads(row["summary"]) if isinstance(row.get("summary"), str) else row.get("summary")
            return self._out({**base, "ok": (s or {}).get("final_status") == "SUCCESS",
                              "status": (s or {}).get("final_status"), "recorded": s, "response_retained": False,
                              "note": "duplicate request: nothing was executed. The worker output is delivered "
                                      "once and is not retained."})
        if state == "running":
            return self._out({**base, "ok": False, "status": "IN_PROGRESS",
                              "note": "the original request is still executing; poll get_task_status"})
        return self._out({**base, "ok": False, "status": "AMBIGUOUS_EXECUTION", "requires_operator_review": True,
                          "note": "the original execution did not finish cleanly; it is never replayed "
                                  "automatically. The operator must review the task."})

    # ------------------------------------------------------------------ shared project context
    def record_context(self, workspace: str, kind: str, task_id: str, summary: str, details: str = "",
                       files: list[str] | None = None) -> dict[str, Any]:
        """Append a lead-engineer-verified finding, decision, blocker or next step to ``<workspace>/.ai/``."""
        try:
            canonical = self.auth.authorize_workspace(workspace).canonical
        except WorkspaceError as exc:
            return _err(exc.code, exc.detail)
        if kind not in CONTEXT_KINDS:
            return _err("invalid_kind", f"kind must be one of {list(CONTEXT_KINDS)}")
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            return _err("invalid_task_id", "task_id has an invalid format")
        problems = check_relevant_files(canonical, files or [])
        if problems:
            return _err("relevant_file_outside_workspace", "; ".join(problems[:5]))
        if self._writer_running(canonical):     # a change to the user's checkout would fail the writer's boundary check
            return _err("writer_running", "a writing task is running in this workspace; record context after it "
                                          "finishes (get_plan)")
        try:
            rec = ProjectContext(canonical).record(kind, task_id, summary, details, files or [],
                                                   date=iso(self.clock.now())[:10])
        except ValueError as exc:
            return _err("invalid_context", str(exc)[:200])
        except OSError as exc:
            return _err("context_write_failed", type(exc).__name__)
        self._sync_tasks(self._rt(), canonical)
        return self._out({"ok": True, **rec, "tasks_file": ".ai/TASKS.json",
                          "note": "workers receive this when their task shares files or keywords with it"})

    def _sync_tasks(self, rt: Runtime, workspace: str) -> None:
        """Regenerate ``.ai/TASKS.json`` from the task state (only if the project uses ``.ai/``). Never fails a call."""
        ctx = ProjectContext(workspace)
        if not ctx.exists():
            return
        try:
            analysis = [t for t in rt.tasks.list(500) if t.get("workspace_ref") and is_within(t["workspace_ref"], workspace)]
            ctx.write_tasks(task_snapshot(workspace, analysis, self._plans(workspace), iso(self.clock.now())))
        except (OSError, ValueError):
            pass

    def _writer_running(self, workspace: str) -> bool:
        try:
            with self.store.db.read() as c:
                rows = c.execute("SELECT p.workspace FROM eng_tasks t JOIN eng_plans p ON p.plan_id = t.plan_id "
                                 "WHERE t.state IN ('RUNNING', 'VERIFYING')").fetchall()
        except Exception:          # engineering tables absent: nothing can be running
            return False
        return any(is_within(r["workspace"], workspace) for r in rows)

    def _plans(self, workspace: str) -> list[dict[str, Any]]:
        try:
            with self.store.db.read() as c:
                plans = c.execute("SELECT plan_id, status, workspace FROM eng_plans ORDER BY created_at").fetchall()
                out = []
                for p in plans:
                    if not is_within(p["workspace"], workspace):
                        continue
                    rows = c.execute("SELECT task_id, state, json, info FROM eng_tasks WHERE plan_id=? "
                                     "ORDER BY created_at, task_id", (p["plan_id"],)).fetchall()
                    tasks = []
                    for r in rows:
                        spec, info = json.loads(r["json"]), json.loads(r["info"] or "{}")
                        tasks.append({"task_id": r["task_id"], "state": r["state"], "mode": spec.get("execution_mode"),
                                      "objective": str(spec.get("objective", ""))[:200],
                                      "depends_on": spec.get("dependencies", []),
                                      "acceptance_criteria": spec.get("acceptance_criteria", []),
                                      "outcome": info.get("outcome")})
                    out.append({"plan_id": p["plan_id"], "status": p["status"], "tasks": tasks})
                return out
        except Exception:          # engineering tables absent or unreadable: analysis tasks are still exported
            return []

    # ------------------------------------------------------------------ get_task_status
    def _visible(self, workspace_ref: str | None) -> bool:
        if not workspace_ref:
            return False
        return any(is_within(workspace_ref, w) for w in self.store.workspaces())

    def get_task_status(self, task_id: str | None = None) -> dict[str, Any]:
        rt = self._rt()
        rt.budgets.recover()
        cap = self.settings.limit("max_status_tasks")
        if task_id is None:
            rows = [s for s in rt.tasks.list(200) if self._visible(s.get("workspace_ref"))][:cap]
            return self._out({"ok": True, "tasks": [{"task_id": s["task_id"], "stage": s["current_stage"],
                                                     "final_status": s["final_status"], "updated_at": s["updated_at"]}
                                                    for s in rows]})
        if not isinstance(task_id, str) or not TASK_ID_RE.match(task_id):
            return _err("invalid_task_id", "task_id has an invalid format")
        st = rt.tasks.get(task_id)
        ex = self.store.get_execution(task_id=task_id)
        if (st is None and ex is None) or (st is not None and not self._visible(st.get("workspace_ref"))):
            return _err("task_not_found", "no such task")       # unrelated/unauthorized tasks look absent
        out: dict[str, Any] = {"ok": True, "task_id": task_id}
        if st is not None:
            atts, omitted = rf.cap_list(st["attempts"], self.settings.limit("max_task_status_attempts"))
            out.update(stage=st["current_stage"], final_status=st["final_status"],
                       completed=st["final_status"] is not None, pending_actions=st["pending_actions"],
                       attempts=atts, attempts_omitted=omitted, workspace=st["workspace_ref"],
                       updated_at=st["updated_at"], resumable=st["handoff"]["resumable"],
                       artifact_refs=st["artifact_refs"][: self.settings.limit("max_list_items")])
        if ex is not None:
            state = ex["state"]
            out["delegation"] = {"state": state, "recorded": ex.get("summary"), "response_retained": False,
                                 "requires_operator_review": state == "ambiguous" or (st or {}).get(
                                     "final_status") in ("REQUIRES_REVIEW", "INTERRUPTED")}
        return self._out(out)

    # ------------------------------------------------------------------ get_usage_summary
    def get_usage_summary(self, provider: str | None = None) -> dict[str, Any]:
        if provider is not None and provider not in PROVIDER_NAMES:
            return _err("invalid_provider", f"provider must be one of {list(PROVIDER_NAMES)}")
        u = usage_summary(self._rt(), provider)
        with self.store.db.read() as c:
            deleg = {r[0]: r[1] for r in c.execute("SELECT state, COUNT(*) FROM mcp_executions GROUP BY state")}
        keys = ("calls", "successful", "failed", "by_failure_kind", "input_tokens_reported", "output_tokens_reported",
                "attempts_with_reported_tokens", "attempts_without_reported_tokens", "average_duration_s")
        return self._out({
            "ok": True, "attempts_recorded": u["attempts_recorded"], "logical_tasks": u["logical_tasks"],
            "calls_per_provider": {p: {k: v[k] for k in keys} for p, v in u["calls_per_provider"].items()},
            "fallback": u["fallback"], "local_budget_utilization": u["local_budget_utilization"],
            "blocked": {"circuits": u["blocked"]["circuits"][: self.settings.limit("max_list_items")],
                        "quota_groups": [g["quota_group"] for g in u["blocked"]["quota_groups"]]},
            "mcp_delegations_by_state": deleg,
            "notes": u["notes"] + ["unknown token counts are reported as null, never estimated"]})

    # ------------------------------------------------------------------ cancel_task
    def cancel_task(self, task_id: str) -> dict[str, Any]:
        status = self.get_task_status(task_id)
        return self._out({"ok": False, "supported": False, "cancelled": False, "task_id": task_id,
                          "reason": CANCEL_UNSUPPORTED, "task_status": status if status.get("ok") else None})
