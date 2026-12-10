"""Deterministic, capability-aware routing engine.

The router never calls an LLM and never executes anything. Given a validated
:class:`TaskSpec`, the model registry, routing policies, a view of the Phase 4A
harness configuration and (optionally) quota snapshots, it returns a structured
:class:`RoutingDecision`.

Routing order:
 1. validate the task                       6. effort and execution-mode compatibility
 2. decide whether delegation is necessary  7. prefer the lowest sufficient cost tier
 3. drop unavailable / disabled providers   8. apply provider preferences
 4. filter by required capabilities         9. consider known quota
 5. require confirmed subscription          10. return a structured decision
    eligibility

Same inputs → same output: candidates are evaluated in a fixed order, rankings use
total-order keys, and the decision contains no timestamps or random values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import Config
from .policy import Policy, RoutingPolicies
from .quota import NoProviderStateGate, ProviderStateGate, QuotaSource, UnknownQuotaSource
from .quota_gate import BAND_ORDER, QuotaAssessment, QuotaGate
from .registry import ModelRecord, ModelRegistry
from .schema import RISK_LEVELS, TaskSpec, TaskValidationError, rank

ROUTER_VERSION = "4c.1"

DIRECT_EXECUTION = "DIRECT_EXECUTION"
DELEGATE = "DELEGATE"
APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
NO_ELIGIBLE_PROVIDER = "NO_ELIGIBLE_PROVIDER"
INVALID_TASK = "INVALID_TASK"
DECISION_STATUSES = (DIRECT_EXECUTION, DELEGATE, APPROVAL_REQUIRED, NO_ELIGIBLE_PROVIDER, INVALID_TASK)

# Rejection stages (also the order checks are reported in).
STAGE_PROVIDER = "3_provider_availability"
STAGE_CAPABILITY = "4_capabilities"
STAGE_ELIGIBILITY = "5_subscription_eligibility"
STAGE_COMPAT = "6_effort_and_mode"
STAGE_COST = "7_cost_tier"
STAGE_QUOTA = "9_quota"
STAGE_CIRCUIT = "3_provider_availability"


@dataclass(frozen=True)
class HarnessView:
    """The parts of the Phase 4A configuration the router must respect."""

    allowed_execution_modes: tuple[str, ...]
    provider_enabled: dict[str, bool]
    verified_models: dict[str, tuple[str, ...]]
    claude_headless_enabled: bool = False

    @classmethod
    def from_config(cls, config: Config) -> "HarnessView":
        return cls(
            allowed_execution_modes=tuple(config.execution["allowed_execution_modes"]),
            provider_enabled={n: p.enabled for n, p in config.providers.items()},
            verified_models={n: tuple(p.verified_models) for n, p in config.providers.items()},
            claude_headless_enabled=bool(config.providers["claude_code"].get("headless_execution_enabled", False)),
        )


@dataclass
class RoutingDecision:
    task_id: str | None
    decision_status: str
    selected_provider: str | None = None
    selected_model: str | None = None
    selected_effort: dict[str, Any] | None = None
    execution_mode: str | None = None
    selection_reasons: list[str] = field(default_factory=list)
    rejected_candidates: list[dict[str, Any]] = field(default_factory=list)
    quota_information: dict[str, Any] = field(default_factory=dict)
    applicable_policy: dict[str, Any] | None = None
    approval_required: bool = False
    approval_reasons: list[str] = field(default_factory=list)
    alternative_candidates: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    effective_requirements: dict[str, Any] = field(default_factory=dict)
    validation_errors: list[str] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    # Phase 4C: every viable candidate in rank order (selected first) plus quota-group evidence.
    ordered_candidates: list[dict[str, Any]] = field(default_factory=list)
    quota_groups: dict[str, Any] = field(default_factory=dict)
    importance: str | None = None

    def to_dict(self, include_trace: bool = False) -> dict[str, Any]:
        d = {
            "router_version": ROUTER_VERSION,
            "task_id": self.task_id,
            "decision_status": self.decision_status,
            "selected_provider": self.selected_provider,
            "selected_model": self.selected_model,
            "selected_effort": self.selected_effort,
            "execution_mode": self.execution_mode,
            "selection_reasons": self.selection_reasons,
            "rejected_candidates": self.rejected_candidates,
            "quota_information": self.quota_information,
            "applicable_policy": self.applicable_policy,
            "approval_required": self.approval_required,
            "approval_reasons": self.approval_reasons,
            "alternative_candidates": self.alternative_candidates,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "effective_requirements": self.effective_requirements,
            "executed": False,
        }
        if self.ordered_candidates or self.quota_groups:
            d["ordered_candidates"] = self.ordered_candidates
            d["quota_groups"] = self.quota_groups
            d["importance"] = self.importance
        if self.validation_errors:
            d["validation_errors"] = self.validation_errors
        if include_trace:
            d["trace"] = self.trace
        return d


@dataclass
class _Candidate:
    model: ModelRecord
    reasons: list[dict[str, str]] = field(default_factory=list)
    effort: dict[str, Any] | None = None
    assessment: QuotaAssessment | None = None

    def reject(self, stage: str, code: str, detail: str) -> None:
        self.reasons.append({"stage": stage, "code": code, "detail": detail})

    @property
    def eligible(self) -> bool:
        return not self.reasons

    def summary(self) -> dict[str, Any]:
        d = {"provider": self.model.provider, "model": self.model.model_id,
             "cost_tier": self.model.relative_cost_tier, "capabilities": list(self.model.capability_tags),
             "effort": self.effort}
        if self.assessment is not None:
            d["quota"] = self.assessment.to_dict()
        return d


class Router:
    def __init__(self, registry: ModelRegistry, policies: RoutingPolicies, harness: HarnessView,
                 quota_source: QuotaSource | None = None, state_gate: ProviderStateGate | None = None,
                 quota_gate: QuotaGate | None = None):
        self.registry = registry
        self.policies = policies
        self.harness = harness
        self.quota_source = quota_source or UnknownQuotaSource()
        self.state_gate = state_gate or NoProviderStateGate()
        self.quota_gate = quota_gate

    # ------------------------------------------------------------------
    def route(self, task: TaskSpec | dict[str, Any], *,
              allowed_providers: set[str] | None = None) -> RoutingDecision:
        """``allowed_providers`` is a hard authorization constraint applied before ranking (an
        operator session), unlike ``preferred_provider``. None means recommendation only."""
        trace: list[dict[str, Any]] = []

        # 1. Validate --------------------------------------------------------------------
        if not isinstance(task, TaskSpec):
            try:
                task = TaskSpec.from_dict(task, self.policies.capability_vocabulary, self.registry.providers)
            except TaskValidationError as exc:
                tid = task.get("task_id") if isinstance(task, dict) and isinstance(task.get("task_id"), str) else None
                d = RoutingDecision(task_id=tid, decision_status=INVALID_TASK, validation_errors=exc.errors)
                d.blockers.append({"code": "invalid_task", "detail": "task specification failed validation",
                                   "errors": exc.errors})
                d.trace = [{"step": 1, "name": "validate_task", "result": "failed", "errors": exc.errors}]
                return d
        else:
            # Re-validate vocabularies that depend on the loaded configuration.
            bad = sorted(set(task.required_capabilities) - set(self.policies.capability_vocabulary))
            if bad:
                return RoutingDecision(task_id=task.task_id, decision_status=INVALID_TASK,
                                       validation_errors=[f"unknown required_capabilities {bad}"],
                                       blockers=[{"code": "invalid_task", "detail": f"unknown capabilities {bad}"}])
        policy = self.policies.select(task)
        effort = task.recommended_effort or policy.default_effort
        required = sorted(set(task.required_capabilities) | set(self.policies.task_type_requirements[task.task_type])
                          | set(policy.min_capabilities))
        d = RoutingDecision(task_id=task.task_id, decision_status=NO_ELIGIBLE_PROVIDER,
                            applicable_policy={"name": policy.name, "description": policy.description,
                                               "allowed_cost_tiers": list(policy.allowed_cost_tiers),
                                               "min_capabilities": list(policy.min_capabilities),
                                               "requires_approval": policy.requires_approval,
                                               "no_quota_downgrade": policy.no_quota_downgrade,
                                               "project_override": self.policies.project_override})
        d.effective_requirements = {
            "capabilities": required,
            "effort": effort,
            "effort_source": "task" if task.recommended_effort else f"policy {policy.name} default",
            "execution_mode": task.execution_mode,
            "task_type": task.task_type, "complexity": task.complexity, "risk_level": task.risk_level,
            "classification_source": task.classification_source,
        }
        trace.append({"step": 1, "name": "validate_task", "result": "ok",
                      "policy": policy.name, "required_capabilities": required, "effort": effort})

        d.approval_reasons = self._approval_reasons(task, policy)
        d.approval_required = bool(d.approval_reasons)
        if task.classification_source == "keyword_suggestion":
            d.warnings.append("classification came from the keyword classifier (low confidence); "
                              "the orchestrator should confirm it")

        # 2. Is external delegation necessary? ---------------------------------------------
        direct, why = self._direct_execution(task)
        trace.append({"step": 2, "name": "delegation_necessity", "result": "direct" if direct else "delegate",
                      "detail": why})
        if direct:
            d.execution_mode = "direct"
            d.selected_provider = None
            d.selection_reasons = [why, "recommendation only: direct operations are not executed by the router",
                                   "no external agent session or subscription quota is needed"]
            d.decision_status = APPROVAL_REQUIRED if d.approval_required else DIRECT_EXECUTION
            d.trace = trace
            return d

        # 3–6. Evaluate every registry model against every hard filter ----------------------
        important = self._important(task, policy)
        d.importance = "important" if important else "routine"
        if self.quota_gate is not None:
            quota = {p: self.quota_gate.provider_summary(p) for p in sorted(self.registry.providers)}
        else:
            quota = {p: self.quota_source.snapshot(p) for p in sorted(self.registry.providers)}
            for p, q in quota.items():
                if q.get("status") != "known" and self._provider_has_enabled_models(p):
                    d.warnings.append(f"remaining quota for {p} is unknown; it was not estimated")
        d.quota_information = quota

        candidates = [self._evaluate(m, task, policy, required, effort, allowed_providers)
                      for m in self._ordered_models()]
        eligible = [c for c in candidates if c.eligible]
        trace.append({"step": "3-7", "name": "filter_candidates",
                      "evaluated": len(candidates), "eligible": [c.model.key for c in eligible]})

        # 9. Quota (evaluated for EVERY eligible candidate so fallbacks are ordered and checked too)
        threshold = self.policies.quota["min_remaining_fraction"]
        quota_skipped: list[_Candidate] = []
        if self.quota_gate is not None:
            for c in eligible:
                a = self.quota_gate.assess(c.model, important)
                c.assessment = a
                if a.blocked:
                    c.reject(STAGE_QUOTA, a.code or "quota_blocked", a.detail)
                    quota_skipped.append(c)
            d.quota_groups = {g: st for g, st in self._group_states(eligible).items()}
        else:
            for c in eligible:
                q = quota.get(c.model.provider, {})
                if q.get("status") == "known" and (q.get("exhausted") or q.get("min_remaining_fraction", 1) < threshold):
                    c.reject(STAGE_QUOTA, "quota_below_threshold",
                             f"known remaining quota {q.get('min_remaining_fraction')} is below the "
                             f"threshold {threshold}")
                    quota_skipped.append(c)
        viable = [c for c in eligible if c.eligible]
        quota_skipped.sort(key=lambda c: self._rank_key(c, task, policy))

        # Preferences that could not be honoured are reported, never forced.
        self._report_preferences(task, candidates, d)

        # 7–8. Rank: task preference → quota penalty → lowest cost tier → capacity band → provider preference
        viable.sort(key=lambda c: self._rank_key(c, task, policy))
        trace.append({"step": "7-9", "name": "rank_and_quota", "order": [c.model.key for c in viable],
                      "provider_preferences": list(policy.provider_preferences or self.policies.provider_preferences),
                      "threshold": threshold, "skipped_for_quota": [c.model.key for c in quota_skipped],
                      "importance": d.importance, "statuses": {p: q.get("status") for p, q in quota.items()}})
        selected = viable[0] if viable else None
        d.ordered_candidates = [{**c.summary(), "rank": i + 1} for i, c in enumerate(viable)]
        eligible = viable

        rejected = [c for c in candidates if not c.eligible]
        d.rejected_candidates = [{"provider": c.model.provider, "model": c.model.model_id,
                                  "first_failed_stage": c.reasons[0]["stage"], "reasons": c.reasons}
                                 for c in rejected]
        d.rejected_candidates += self._unroutable_providers()

        # 10. Decision ---------------------------------------------------------------------
        if selected is None:
            d.decision_status = NO_ELIGIBLE_PROVIDER
            d.blockers.append(self._no_route_blocker(task, policy, required, candidates, quota_skipped))
            d.trace = trace + [{"step": 10, "name": "decision", "result": NO_ELIGIBLE_PROVIDER}]
            return d

        d.selected_provider = selected.model.provider
        d.selected_model = selected.model.model_id
        d.selected_effort = selected.effort
        d.execution_mode = task.execution_mode
        d.selection_reasons = self._selection_reasons(selected, task, policy, required, eligible)
        d.alternative_candidates = [c.summary() for c in eligible if c is not selected and c.eligible]

        if selected.assessment is not None:
            for note in ([selected.assessment.approval_reason] if selected.assessment.requires_approval else []):
                d.approval_reasons.append(note)
                d.approval_required = True
            if selected.assessment.unknown_quota:
                d.warnings.append(f"quota for {selected.model.key} is unknown: execution is bounded by the "
                                  "conservative unknown-quota request budget")
        if quota_skipped and policy.no_quota_downgrade:
            d.approval_reasons.append(
                f"policy {policy.name} forbids silent quota-driven substitution: preferred candidate(s) "
                f"{[c.model.key for c in quota_skipped]} are below the quota threshold; using "
                f"{selected.model.key} instead needs explicit approval")
            d.approval_required = True
        elif quota_skipped:
            d.selection_reasons.append(
                f"higher-ranked {[c.model.key for c in quota_skipped]} skipped because known quota is below "
                f"{threshold} (low-risk policy {policy.name} permits this)")

        d.decision_status = APPROVAL_REQUIRED if d.approval_required else DELEGATE
        d.trace = trace + [{"step": 10, "name": "decision", "result": d.decision_status,
                            "selected": selected.model.key}]
        return d

    # ------------------------------------------------------------------
    def _important(self, task: TaskSpec, policy: Policy) -> bool:
        """Important work may use capacity that is reserved from routine delegation."""
        return (policy.no_quota_downgrade or task.risk_level in ("high", "critical")
                or task.complexity in ("complex", "critical"))

    def _group_states(self, candidates: list["_Candidate"]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for c in candidates:
            if c.assessment:
                for summary in c.assessment.group_summaries:
                    out.setdefault(summary["quota_group"], summary)
        return out

    def _ordered_models(self) -> list[ModelRecord]:
        return sorted(self.registry.models, key=lambda m: (m.provider, m.model_id))

    def _provider_has_enabled_models(self, provider: str) -> bool:
        return any(m.enabled and m.provider == provider for m in self.registry.models)

    def _approval_reasons(self, task: TaskSpec, policy: Policy) -> list[str]:
        ap = self.policies.approval
        reasons = []
        if task.risk_level in ap["risk_levels"]:
            reasons.append(f"risk level '{task.risk_level}' requires explicit approval")
        for op in task.sensitive_operations:
            if op in ap["sensitive_operations"]:
                reasons.append(f"sensitive operation '{op}' requires explicit approval")
        if task.execution_mode in ap["execution_modes"]:
            reasons.append(f"execution mode '{task.execution_mode}' (file modification) requires explicit approval")
        if policy.requires_approval:
            reasons.append(f"policy {policy.name} requires explicit approval")
        if task.classification_source == "keyword_suggestion" and not (
                task.risk_level == "low" and task.complexity in ("trivial", "simple")):
            reasons.append("keyword classification is not authoritative beyond low-risk simple tasks; "
                           "the orchestrator must confirm the classification")
        return reasons

    def _direct_execution(self, task: TaskSpec) -> tuple[bool, str]:
        de = self.policies.direct_execution
        if rank(RISK_LEVELS, task.risk_level) > rank(RISK_LEVELS, de["max_risk_level"]):
            return False, f"risk '{task.risk_level}' exceeds the direct-execution maximum '{de['max_risk_level']}'"
        if task.sensitive_operations:
            return False, "sensitive operations are never recommended for direct execution"
        if task.complexity in de["complexities"]:
            return True, (f"complexity '{task.complexity}' is handled directly by the orchestrator "
                          "(known-file read, directory listing, symbol search or predetermined command)")
        if task.complexity == "simple" and task.task_type in de.get("simple_task_types", []):
            return True, f"simple {task.task_type} task is handled directly by the orchestrator"
        return False, f"{task.complexity} {task.task_type} task benefits from delegation"

    def _evaluate(self, m: ModelRecord, task: TaskSpec, policy: Policy, required: list[str],
                  effort: str, allowed_providers: set[str] | None = None) -> _Candidate:
        c = _Candidate(model=m)
        prov = self.registry.providers[m.provider]
        key = m.key
        if allowed_providers is not None and m.provider not in allowed_providers:
            c.reject(STAGE_PROVIDER, "provider_not_authorized", "provider is outside the operator-authorized set")
        # 3. provider / model availability
        if not prov.routable:
            c.reject(STAGE_PROVIDER, "provider_not_routable", prov.not_routable_reason or "provider not routable")
        if m.provider == "claude_code":
            c.reject(STAGE_PROVIDER, "claude_headless_disabled",
                     "Claude headless execution is disabled; the orchestrator delegates to Claude via native "
                     "subagents, not through the router")
        if not self.harness.provider_enabled.get(m.provider, False):
            c.reject(STAGE_PROVIDER, "provider_disabled", f"providers.{m.provider}.enabled is false")
        if m.provider in self.policies.disabled_providers:
            c.reject(STAGE_PROVIDER, "provider_disabled_by_project", "disabled by the project override")
        if not m.enabled:
            c.reject(STAGE_PROVIDER, "model_disabled", "not in the enabled (approved) model subset")
        if key in self.policies.disabled_models:
            c.reject(STAGE_PROVIDER, "model_disabled_by_project", "disabled by the project override")
        if self.policies.allowed_models is not None and key not in self.policies.allowed_models:
            c.reject(STAGE_PROVIDER, "model_not_allowed_by_project", "not in the project's allowed_models")
        if policy.allowed_models is not None and key not in policy.allowed_models:
            c.reject(STAGE_PROVIDER, "model_not_allowed_by_policy", f"not in policy {policy.name} allowed_models")
        if m.availability_status != "available":
            c.reject(STAGE_PROVIDER, "model_unavailable",
                     f"availability '{m.availability_status}' ({m.availability_source})")
        if m.model_id not in self.harness.verified_models.get(m.provider, ()):
            c.reject(STAGE_PROVIDER, "not_harness_verified",
                     f"not in providers.{m.provider}.verified_models; the execution layer would refuse it")
        gate = self.state_gate.blocked_reason(m.provider, m.model_id)
        if gate:
            c.reject(STAGE_PROVIDER, "provider_state_blocked", gate)
        # 4. capabilities
        missing = sorted(set(required) - set(m.capability_tags))
        if missing:
            c.reject(STAGE_CAPABILITY, "missing_capabilities", f"lacks required capabilities {missing}")
        # 5. subscription eligibility
        if m.subscription_eligibility != "confirmed":
            c.reject(STAGE_ELIGIBILITY, "subscription_eligibility_not_confirmed",
                     f"subscription eligibility is '{m.subscription_eligibility}'; unconfirmed models are never "
                     "treated as included in the subscription")
        # 6. execution mode and effort
        if task.execution_mode not in self.harness.allowed_execution_modes:
            c.reject(STAGE_COMPAT, "execution_mode_not_allowed",
                     f"execution mode '{task.execution_mode}' is not allowed by the harness "
                     f"(allowed: {list(self.harness.allowed_execution_modes)})")
        elif task.execution_mode not in prov.execution_modes:
            c.reject(STAGE_COMPAT, "execution_mode_unsupported",
                     f"provider supports {list(prov.execution_modes)}, not '{task.execution_mode}'")
        c.effort = self._resolve_effort(c, prov, m, effort, policy)
        # 7. cost tier allowed by policy
        if m.relative_cost_tier == "unknown":
            c.reject(STAGE_COST, "cost_tier_unknown", "relative cost tier is unknown; not routable")
        elif m.relative_cost_tier not in policy.allowed_cost_tiers:
            c.reject(STAGE_COST, "cost_tier_not_allowed",
                     f"cost tier '{m.relative_cost_tier}' not allowed by policy {policy.name} "
                     f"({list(policy.allowed_cost_tiers)})")
        return c

    def _resolve_effort(self, c: _Candidate, prov, m: ModelRecord, effort: str, policy: Policy) -> dict[str, Any]:
        if prov.effort_control == "none":
            info = {"requested": effort, "applied": None, "provider_value": None,
                    "note": f"{m.provider} has no effort control; effort '{effort}' will not be passed"}
            if policy.require_effort_control:
                c.reject(STAGE_COMPAT, "effort_control_required",
                         f"policy {policy.name} requires effort control; {m.provider} has none")
            return info
        if effort not in m.supported_efforts:
            c.reject(STAGE_COMPAT, "unsupported_effort",
                     f"effort '{effort}' is not supported (supported: {list(m.supported_efforts)}); "
                     "no substitute is chosen silently")
            return {"requested": effort, "applied": None, "provider_value": None, "note": "unsupported"}
        value = prov.effort_values[effort]
        if m.discovered_effort_values is not None and value not in m.discovered_effort_values:
            c.reject(STAGE_COMPAT, "unsupported_effort",
                     f"installed CLI does not accept {prov.effort_flag} {value} "
                     f"(discovered: {list(m.discovered_effort_values)})")
            return {"requested": effort, "applied": None, "provider_value": None, "note": "unsupported by CLI"}
        return {"requested": effort, "applied": effort, "provider_value": value,
                "flag": prov.effort_flag,
                "verified": "live --help" if m.discovered_effort_values is not None else "registry snapshot"}

    def _rank_key(self, c: _Candidate, task: TaskSpec, policy: Policy) -> tuple:
        prefs = list(policy.provider_preferences or self.policies.provider_preferences)
        m = c.model
        a = c.assessment
        return (
            a.penalty if a and a.penalty >= 2 else 0,   # unverified quota outranks even task preferences
            0 if task.preferred_model and m.model_id == task.preferred_model else 1,
            0 if task.preferred_provider and m.provider == task.preferred_provider else 1,
            a.penalty if a else 0,      # verified quota before unknown, unknown before stale
            self.policies.cost_rank(m.relative_cost_tier),
            BAND_ORDER[a.band] if a else 0,   # more remaining capacity first within a cost tier
            prefs.index(m.provider) if m.provider in prefs else len(prefs),
            m.provider, m.model_id,
        )

    def _report_preferences(self, task: TaskSpec, candidates: list[_Candidate], d: RoutingDecision) -> None:
        if task.preferred_model:
            matches = [c for c in candidates if c.model.model_id == task.preferred_model
                       and (not task.preferred_provider or c.model.provider == task.preferred_provider)]
            if not matches:
                d.warnings.append(f"preferred_model '{task.preferred_model}' is not in the model registry; "
                                  "preference ignored")
            elif not any(c.eligible for c in matches):
                why = "; ".join(r["detail"] for c in matches for r in c.reasons)
                d.warnings.append(f"preferred_model '{task.preferred_model}' was not honoured "
                                  f"(preferences cannot bypass policy): {why}")
        if task.preferred_provider and not any(c.eligible and c.model.provider == task.preferred_provider
                                               for c in candidates):
            d.warnings.append(f"preferred_provider '{task.preferred_provider}' has no eligible model for this "
                              "task; preference not honoured (preferences cannot bypass policy)")

    def _selection_reasons(self, s: _Candidate, task: TaskSpec, policy: Policy, required: list[str],
                           eligible: list[_Candidate]) -> list[str]:
        m = s.model
        reasons = [
            f"policy {policy.name} selected for {task.complexity}/{task.risk_level}-risk {task.task_type} task",
            f"has all required capabilities {required}" if required else "no specific capabilities required",
            f"subscription eligibility confirmed: {m.eligibility_evidence}",
            f"availability '{m.availability_status}' ({m.availability_source})",
        ]
        if task.preferred_model == m.model_id:
            reasons.append("matches the task's preferred_model")
        elif task.preferred_provider == m.provider:
            reasons.append("matches the task's preferred_provider")
        cheaper = [c for c in eligible if self.policies.cost_rank(c.model.relative_cost_tier)
                   < self.policies.cost_rank(m.relative_cost_tier)]
        if not cheaper:
            reasons.append(f"lowest sufficient cost tier among eligible candidates ('{m.relative_cost_tier}')")
        same = [c for c in eligible if c.model.relative_cost_tier == m.relative_cost_tier and c is not s]
        if same:
            reasons.append(f"provider preference order breaks the tie with {[c.model.key for c in same]}")
        if s.effort and s.effort.get("applied") is None:
            reasons.append(s.effort["note"])
        return reasons

    def _unroutable_providers(self) -> list[dict[str, Any]]:
        out = []
        for name, prov in sorted(self.registry.providers.items()):
            if not prov.routable and not any(m.provider == name for m in self.registry.models):
                out.append({"provider": name, "model": None, "first_failed_stage": STAGE_PROVIDER,
                            "reasons": [{"stage": STAGE_PROVIDER, "code": "provider_not_routable",
                                         "detail": prov.not_routable_reason}]})
        return out

    def _no_route_blocker(self, task: TaskSpec, policy: Policy, required: list[str],
                          candidates: list[_Candidate], quota_skipped: list[_Candidate]) -> dict[str, Any]:
        codes: dict[str, int] = {}
        for c in candidates:
            for r in c.reasons:
                codes[r["code"]] = codes.get(r["code"], 0) + 1
        capable_unconfirmed = sorted(
            c.model.key for c in candidates
            if not any(r["stage"] == STAGE_CAPABILITY for r in c.reasons)
            and any(r["code"] == "subscription_eligibility_not_confirmed" for r in c.reasons))
        next_steps = ["keep the task in the orchestrator session (native Claude Code), or split it into "
                      "smaller lower-risk tasks"]
        if capable_unconfirmed:
            next_steps.append(f"capable but unconfirmed models {capable_unconfirmed}: confirm their subscription "
                              "eligibility in config/model_registry.json (with evidence) if appropriate")
        if quota_skipped:
            next_steps.append("wait for the quota reset shown in quota_information")
        if task.execution_mode == "edit":
            next_steps.append("edit-mode delegation is not available in Phase 4B; request analysis instead")
        return {
            "code": "no_eligible_provider",
            "detail": (f"no model satisfies policy {policy.name} for this task "
                       f"(required capabilities {required}, cost tiers {list(policy.allowed_cost_tiers)})"),
            "rejection_counts": dict(sorted(codes.items())),
            "next_steps": next_steps,
            "fallback": "none: automatic fallback is disabled",
        }


def explain(decision: RoutingDecision) -> list[str]:
    """Human-readable explanation lines (also emitted inside the JSON by explain-route)."""
    d = decision
    lines = [f"Task {d.task_id}: {d.decision_status}"]
    if d.decision_status == INVALID_TASK:
        lines += [f"  invalid: {e}" for e in d.validation_errors]
        return lines
    if d.applicable_policy:
        lines.append(f"Policy: {d.applicable_policy['name']} — {d.applicable_policy.get('description', '')}")
    req = d.effective_requirements
    lines.append(f"Requirements: capabilities={req.get('capabilities')}, effort={req.get('effort')} "
                 f"({req.get('effort_source')}), mode={req.get('execution_mode')}")
    if d.execution_mode == "direct":
        lines.append("Delegation: not needed — the orchestrator should perform this directly.")
    elif d.selected_model:
        eff = d.selected_effort or {}
        applied = (f"{eff.get('flag')} {eff.get('provider_value')}" if eff.get("applied")
                   else f"not applied ({eff.get('note')})")
        lines.append(f"Selected: {d.selected_provider}:{d.selected_model}, effort {applied}")
    lines += [f"  + {r}" for r in d.selection_reasons]
    for alt in d.alternative_candidates:
        lines.append(f"  alternative: {alt['provider']}:{alt['model']} ({alt['cost_tier']})")
    for rc in d.rejected_candidates:
        lines.append(f"  - rejected {rc['provider']}:{rc['model'] or '(all models)'}: "
                     + "; ".join(f"[{r['code']}] {r['detail']}" for r in rc["reasons"]))
    for p, q in sorted(d.quota_information.items()):
        if q.get("status") == "known":
            lines.append(f"Quota {p}: min remaining {q.get('min_remaining_fraction')} (next reset {q.get('next_reset')})")
        else:
            lines.append(f"Quota {p}: unknown — {q.get('reason')}")
    if d.approval_required:
        lines += [f"APPROVAL REQUIRED: {r}" for r in d.approval_reasons]
    for b in d.blockers:
        lines.append(f"BLOCKER: {b['detail']}")
        lines += [f"  next: {s}" for s in b.get("next_steps", [])]
    lines += [f"warning: {w}" for w in d.warnings]
    return lines
