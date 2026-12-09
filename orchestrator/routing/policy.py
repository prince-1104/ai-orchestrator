"""Routing policies: loading, validation, selection and project-level overrides.

Global guarantees (subscription-only, confirmed eligibility, no autonomous edits, no
Claude headless routing) are fixed values: any other value makes the file invalid.
``automatic_fallback: false`` remains fixed too and means *the router itself never falls
back* (it only recommends). Phase 4C migrates the old blanket no-fallback rule into a
separate, narrowly scoped, globally enforced analysis-only fallback policy that lives in the
coordinator configuration (``coordinator.fallback``), not here. Project overrides may only *tighten* policy; every key that
could weaken it is rejected with an explicit error instead of being ignored.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError
from .schema import (COMPLEXITIES, EFFORTS, RISK_LEVELS, SENSITIVE_OPERATIONS, TASK_EXECUTION_MODES, TASK_TYPES,
                     TaskSpec, rank)

PROVIDERS = ("claude_code", "cursor", "antigravity")

# Values that no global or project configuration may change in Phase 4B.
FIXED_GUARANTEES = {
    "subscription_only": True,
    "require_confirmed_subscription_eligibility": True,
    "automatic_fallback": False,
    "autonomous_file_modification": False,
    "claude_headless_routing": False,
}
MATCH_KEYS = {"task_type": TASK_TYPES, "complexity": COMPLEXITIES, "risk_level": RISK_LEVELS,
              "sensitive_operations": SENSITIVE_OPERATIONS}
POLICY_KEYS = {"description", "match_any", "allowed_cost_tiers", "min_capabilities", "default_effort",
               "allowed_models", "provider_preferences", "requires_approval", "no_quota_downgrade",
               "require_effort_control"}
TOP_KEYS = {"schema_version", "_comment", "global_restrictions", "capability_vocabulary", "cost_tiers",
            "task_type_requirements", "direct_execution", "approval", "provider_preferences", "quota",
            "evaluation_order", "policies"}

# Project override: allowed keys and those rejected because they could weaken policy.
OVERRIDE_KEYS = {"schema_version", "_comment", "provider_preferences", "disabled_providers", "disabled_models",
                 "allowed_models", "task_type_requirements", "quota", "policies"}
OVERRIDE_POLICY_KEYS = {"min_capabilities", "allowed_cost_tiers", "allowed_models", "provider_preferences",
                        "requires_approval", "no_quota_downgrade", "require_effort_control", "default_effort"}
OVERRIDE_FORBIDDEN = {
    "global_restrictions": "global subscription-only restrictions cannot be changed by a project",
    "subscription_only": "global subscription-only restrictions cannot be changed by a project",
    "models": "the model registry (eligibility, capabilities, cost) is global; projects may only disable or allowlist",
    "subscription_eligibility": "subscription eligibility is global and cannot be overridden by a project",
    "capability_vocabulary": "the capability vocabulary is global",
    "cost_tiers": "cost tiers are global",
    "evaluation_order": "policy selection order is global",
    "approval": "approval rules are global; projects may only add requires_approval to a policy",
    "direct_execution": "direct-execution rules are global",
    # Phase 4C: execution safety is global; a project can never weaken it.
    "fallback": "the analysis-only fallback policy is global and cannot be changed by a project",
    "coordinator": "coordinator/fallback safety settings are global and cannot be changed by a project",
    "budgets": "local execution budgets are global and cannot be changed by a project",
    "circuit_breaker": "circuit-breaker settings are global and cannot be changed by a project",
    "quota_groups": "quota group definitions and snapshots are global/operator-owned, not project settings",
    "automatic_fallback": "fallback is governed by the global analysis-only fallback policy",
}


@dataclass(frozen=True)
class Policy:
    name: str
    description: str
    match_any: tuple[dict[str, tuple[str, ...]], ...]
    allowed_cost_tiers: tuple[str, ...]
    min_capabilities: tuple[str, ...]
    default_effort: str
    allowed_models: tuple[str, ...] | None
    provider_preferences: tuple[str, ...]
    requires_approval: bool
    no_quota_downgrade: bool
    require_effort_control: bool

    def matches(self, task: TaskSpec) -> bool:
        for clause in self.match_any:
            ok = True
            for key, values in clause.items():
                if key == "sensitive_operations":
                    ok = bool(set(values) & set(task.sensitive_operations))
                else:
                    ok = getattr(task, key) in values
                if not ok:
                    break
            if ok:
                return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "description": self.description,
            "match_any": [{k: list(v) for k, v in c.items()} for c in self.match_any],
            "allowed_cost_tiers": list(self.allowed_cost_tiers),
            "min_capabilities": list(self.min_capabilities),
            "default_effort": self.default_effort,
            "allowed_models": list(self.allowed_models) if self.allowed_models is not None else None,
            "provider_preferences": list(self.provider_preferences),
            "requires_approval": self.requires_approval,
            "no_quota_downgrade": self.no_quota_downgrade,
            "require_effort_control": self.require_effort_control,
        }


@dataclass
class RoutingPolicies:
    raw: dict[str, Any]
    capability_vocabulary: tuple[str, ...]
    cost_tiers: tuple[str, ...]
    task_type_requirements: dict[str, tuple[str, ...]]
    direct_execution: dict[str, Any]
    approval: dict[str, Any]
    provider_preferences: tuple[str, ...]
    quota: dict[str, Any]
    policies: dict[str, Policy]  # in evaluation order: strictest first
    disabled_providers: tuple[str, ...] = ()
    disabled_models: tuple[str, ...] = ()
    allowed_models: tuple[str, ...] | None = None
    source: str | None = None
    project_override: str | None = None
    override_changes: list[str] = field(default_factory=list)

    def select(self, task: TaskSpec) -> Policy:
        """First matching policy in ``evaluation_order`` (strictest first). Deterministic."""
        for policy in self.policies.values():
            if policy.matches(task):
                return policy
        # validate() guarantees the last policy is a catch-all; this is unreachable.
        raise ConfigError("no routing policy matched; the last policy must be a catch-all")

    def cost_rank(self, tier: str) -> int:
        return self.cost_tiers.index(tier) if tier in self.cost_tiers else len(self.cost_tiers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "project_override": self.project_override,
            "project_override_changes": self.override_changes,
            "global_restrictions": dict(FIXED_GUARANTEES),
            "capability_vocabulary": list(self.capability_vocabulary),
            "cost_tiers": list(self.cost_tiers),
            "task_type_requirements": {k: list(v) for k, v in self.task_type_requirements.items()},
            "direct_execution": self.direct_execution,
            "approval": self.approval,
            "provider_preferences": list(self.provider_preferences),
            "disabled_providers": list(self.disabled_providers),
            "disabled_models": list(self.disabled_models),
            "allowed_models": list(self.allowed_models) if self.allowed_models is not None else None,
            "quota": self.quota,
            "evaluation_order": list(self.policies),
            "policies": {n: p.to_dict() for n, p in self.policies.items()},
        }


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _str_list(value: Any, where: str, allowed: tuple[str, ...] | set[str] | None = None,
              allow_empty: bool = True) -> tuple[str, ...]:
    _req(isinstance(value, list) and all(isinstance(v, str) and v for v in value),
         f"{where} must be a list of strings")
    _req(allow_empty or bool(value), f"{where} must not be empty")
    _req(len(set(value)) == len(value), f"{where} contains duplicates")
    if allowed is not None:
        bad = sorted(set(value) - set(allowed))
        _req(not bad, f"{where} has unknown values {bad}; allowed: {sorted(allowed)}")
    return tuple(value)


def _model_key_list(value: Any, where: str) -> tuple[str, ...]:
    keys = _str_list(value, where)
    for k in keys:
        prov, _, model = k.partition(":")
        _req(prov in PROVIDERS and bool(model), f"{where} entry {k!r} must be 'provider:model_id'")
    return keys


def _parse_policy(name: str, p: Any, vocab: tuple[str, ...], tiers: tuple[str, ...]) -> Policy:
    _req(isinstance(p, dict), f"policies.{name} must be an object")
    unknown = sorted(set(p) - POLICY_KEYS)
    _req(not unknown, f"policies.{name} has unknown keys {unknown}")
    clauses = p.get("match_any")
    _req(isinstance(clauses, list) and clauses, f"policies.{name}.match_any must be a non-empty list")
    parsed = []
    for i, clause in enumerate(clauses):
        _req(isinstance(clause, dict), f"policies.{name}.match_any[{i}] must be an object")
        c = {}
        for key, values in clause.items():
            _req(key in MATCH_KEYS, f"policies.{name}.match_any[{i}] key {key!r} not in {sorted(MATCH_KEYS)}")
            c[key] = _str_list(values, f"policies.{name}.match_any[{i}].{key}", MATCH_KEYS[key], allow_empty=False)
        parsed.append(c)
    for flag in ("requires_approval", "no_quota_downgrade", "require_effort_control"):
        _req(isinstance(p.get(flag, False), bool), f"policies.{name}.{flag} must be boolean")
    _req(p.get("default_effort") in EFFORTS, f"policies.{name}.default_effort must be one of {list(EFFORTS)}")
    allowed_models = p.get("allowed_models")
    return Policy(
        name=name,
        description=str(p.get("description", "")),
        match_any=tuple(parsed),
        allowed_cost_tiers=_str_list(p.get("allowed_cost_tiers"), f"policies.{name}.allowed_cost_tiers", tiers,
                                     allow_empty=False),
        min_capabilities=tuple(sorted(_str_list(p.get("min_capabilities", []), f"policies.{name}.min_capabilities",
                                                vocab))),
        default_effort=p["default_effort"],
        allowed_models=None if allowed_models is None else _model_key_list(allowed_models,
                                                                           f"policies.{name}.allowed_models"),
        provider_preferences=_str_list(p.get("provider_preferences", []), f"policies.{name}.provider_preferences",
                                       PROVIDERS),
        requires_approval=p.get("requires_approval", False),
        no_quota_downgrade=p.get("no_quota_downgrade", False),
        require_effort_control=p.get("require_effort_control", False),
    )


def parse_policies(raw: Any, source: str | None = None) -> RoutingPolicies:
    _req(isinstance(raw, dict), "routing policies root must be a JSON object")
    _req(raw.get("schema_version") == 1, "routing policies schema_version must be 1")
    unknown = sorted(set(raw) - TOP_KEYS)
    _req(not unknown, f"routing policies have unknown keys {unknown}")

    g = raw.get("global_restrictions")
    _req(isinstance(g, dict), "global_restrictions must be an object")
    for key, required in FIXED_GUARANTEES.items():
        _req(g.get(key) is required, f"global_restrictions.{key} must be {json.dumps(required)} in Phase 4B")
    _req(not (set(g) - set(FIXED_GUARANTEES)), f"global_restrictions has unknown keys {sorted(set(g) - set(FIXED_GUARANTEES))}")

    vocab = _str_list(raw.get("capability_vocabulary"), "capability_vocabulary", allow_empty=False)
    tiers = _str_list(raw.get("cost_tiers"), "cost_tiers", allow_empty=False)
    _req("unknown" not in tiers, "'unknown' is reserved and cannot be a cost tier")

    ttr_raw = raw.get("task_type_requirements")
    _req(isinstance(ttr_raw, dict), "task_type_requirements must be an object")
    _req(set(ttr_raw) == set(TASK_TYPES), f"task_type_requirements must define exactly {list(TASK_TYPES)}")
    ttr = {t: tuple(sorted(_str_list(ttr_raw[t], f"task_type_requirements.{t}", vocab))) for t in TASK_TYPES}

    de = raw.get("direct_execution")
    _req(isinstance(de, dict), "direct_execution must be an object")
    _str_list(de.get("complexities"), "direct_execution.complexities", COMPLEXITIES)
    _str_list(de.get("simple_task_types", []), "direct_execution.simple_task_types", TASK_TYPES)
    _req(de.get("max_risk_level") in RISK_LEVELS, "direct_execution.max_risk_level must be a risk level")
    _req(not (set(de) - {"complexities", "simple_task_types", "max_risk_level"}), "direct_execution has unknown keys")

    ap = raw.get("approval")
    _req(isinstance(ap, dict), "approval must be an object")
    _str_list(ap.get("risk_levels"), "approval.risk_levels", RISK_LEVELS)
    _req(set(_str_list(ap.get("sensitive_operations"), "approval.sensitive_operations", SENSITIVE_OPERATIONS))
         == set(SENSITIVE_OPERATIONS), "approval.sensitive_operations must list every sensitive operation")
    _req("critical" in ap["risk_levels"], "approval.risk_levels must include 'critical'")
    _req("edit" in _str_list(ap.get("execution_modes"), "approval.execution_modes", TASK_EXECUTION_MODES),
         "approval.execution_modes must include 'edit' (autonomous file modification is not allowed)")
    _req(not (set(ap) - {"risk_levels", "sensitive_operations", "execution_modes"}), "approval has unknown keys")

    prefs = _str_list(raw.get("provider_preferences"), "provider_preferences", PROVIDERS)

    q = raw.get("quota")
    _req(isinstance(q, dict), "quota must be an object")
    mrf = q.get("min_remaining_fraction")
    _req(isinstance(mrf, (int, float)) and not isinstance(mrf, bool) and 0 <= mrf < 1,
         "quota.min_remaining_fraction must be a number in [0, 1)")
    _req(q.get("unknown_quota") == "allow_with_warning",
         "quota.unknown_quota must be 'allow_with_warning' (unknown quota is reported, never estimated)")
    _req(not (set(q) - {"min_remaining_fraction", "unknown_quota"}), "quota has unknown keys")

    order = _str_list(raw.get("evaluation_order"), "evaluation_order", allow_empty=False)
    pol_raw = raw.get("policies")
    _req(isinstance(pol_raw, dict) and set(pol_raw) == set(order),
         "policies must define exactly the policies named in evaluation_order")
    policies = {name: _parse_policy(name, pol_raw[name], vocab, tiers) for name in order}
    last = policies[order[-1]]
    _req(any(not c for c in last.match_any),
         f"the last policy in evaluation_order ({last.name}) must contain a catch-all clause {{}}")

    return RoutingPolicies(
        raw=copy.deepcopy(raw), capability_vocabulary=vocab, cost_tiers=tiers, task_type_requirements=ttr,
        direct_execution=copy.deepcopy(de), approval=copy.deepcopy(ap), provider_preferences=prefs,
        quota=copy.deepcopy(q), policies=policies, source=source,
    )


def load_policies(path: str | Path) -> RoutingPolicies:
    path = Path(path)
    _req(path.is_file(), f"routing policies file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from None
    return parse_policies(raw, source=str(path))


def apply_project_override(base: RoutingPolicies, override: Any, source: str | None = None) -> RoutingPolicies:
    """Return a new RoutingPolicies tightened by ``override``. Never weakens ``base``."""
    _req(isinstance(override, dict), "project override root must be a JSON object")
    for key, why in OVERRIDE_FORBIDDEN.items():
        _req(key not in override, f"project override may not set {key!r}: {why}")
    unknown = sorted(set(override) - OVERRIDE_KEYS)
    _req(not unknown, f"project override has unknown keys {unknown}")
    _req(override.get("schema_version", 1) == 1, "project override schema_version must be 1")

    out = copy.deepcopy(base)
    out.project_override = source
    changes: list[str] = []

    if "provider_preferences" in override:
        out.provider_preferences = _str_list(override["provider_preferences"], "override.provider_preferences",
                                             PROVIDERS)
        changes.append(f"provider_preferences -> {list(out.provider_preferences)}")
    if "disabled_providers" in override:
        add = _str_list(override["disabled_providers"], "override.disabled_providers", PROVIDERS)
        out.disabled_providers = tuple(sorted(set(out.disabled_providers) | set(add)))
        changes.append(f"disabled providers {list(add)}")
    if "disabled_models" in override:
        add = _model_key_list(override["disabled_models"], "override.disabled_models")
        out.disabled_models = tuple(sorted(set(out.disabled_models) | set(add)))
        changes.append(f"disabled models {list(add)}")
    if "allowed_models" in override:
        allow = _model_key_list(override["allowed_models"], "override.allowed_models")
        out.allowed_models = (tuple(sorted(set(allow))) if out.allowed_models is None
                              else tuple(sorted(set(out.allowed_models) & set(allow))))
        changes.append(f"restricted to models {list(out.allowed_models)}")
    if "task_type_requirements" in override:
        ttr = override["task_type_requirements"]
        _req(isinstance(ttr, dict), "override.task_type_requirements must be an object")
        for t, caps in ttr.items():
            _req(t in TASK_TYPES, f"override.task_type_requirements: unknown task type {t!r}")
            add = _str_list(caps, f"override.task_type_requirements.{t}", out.capability_vocabulary)
            out.task_type_requirements[t] = tuple(sorted(set(out.task_type_requirements[t]) | set(add)))
            changes.append(f"task type {t} additionally requires {list(add)}")
    if "quota" in override:
        q = override["quota"]
        _req(isinstance(q, dict) and set(q) <= {"min_remaining_fraction"},
             "override.quota may only set min_remaining_fraction")
        if "min_remaining_fraction" in q:
            v = q["min_remaining_fraction"]
            _req(isinstance(v, (int, float)) and not isinstance(v, bool) and v < 1,
                 "override.quota.min_remaining_fraction must be a number below 1")
            _req(v >= base.quota["min_remaining_fraction"],
                 f"override.quota.min_remaining_fraction may not be lower than the global "
                 f"{base.quota['min_remaining_fraction']}")
            out.quota["min_remaining_fraction"] = v
            changes.append(f"quota.min_remaining_fraction -> {v}")
    if "policies" in override:
        pols = override["policies"]
        _req(isinstance(pols, dict), "override.policies must be an object")
        for name, po in pols.items():
            _req(name in out.policies, f"override.policies: unknown policy {name!r} (projects cannot add policies)")
            _req(isinstance(po, dict), f"override.policies.{name} must be an object")
            bad = sorted(set(po) - OVERRIDE_POLICY_KEYS)
            _req(not bad, f"override.policies.{name} may not set {bad} (match rules and fixed values are global)")
            cur = out.policies[name]
            fields: dict[str, Any] = {}
            if "min_capabilities" in po:
                add = _str_list(po["min_capabilities"], f"override.policies.{name}.min_capabilities",
                                out.capability_vocabulary)
                fields["min_capabilities"] = tuple(sorted(set(cur.min_capabilities) | set(add)))
            if "allowed_cost_tiers" in po:
                tiers = _str_list(po["allowed_cost_tiers"], f"override.policies.{name}.allowed_cost_tiers",
                                  out.cost_tiers, allow_empty=False)
                extra = sorted(set(tiers) - set(cur.allowed_cost_tiers))
                _req(not extra, f"override.policies.{name}.allowed_cost_tiers may not add tiers {extra}")
                fields["allowed_cost_tiers"] = tuple(t for t in cur.allowed_cost_tiers if t in tiers)
            if "allowed_models" in po:
                allow = _model_key_list(po["allowed_models"], f"override.policies.{name}.allowed_models")
                fields["allowed_models"] = (tuple(sorted(set(allow))) if cur.allowed_models is None
                                            else tuple(sorted(set(cur.allowed_models) & set(allow))))
            if "provider_preferences" in po:
                fields["provider_preferences"] = _str_list(
                    po["provider_preferences"], f"override.policies.{name}.provider_preferences", PROVIDERS)
            for flag in ("requires_approval", "no_quota_downgrade", "require_effort_control"):
                if flag in po:
                    _req(isinstance(po[flag], bool), f"override.policies.{name}.{flag} must be boolean")
                    _req(po[flag] or not getattr(cur, flag),
                         f"override.policies.{name}.{flag} cannot be relaxed from true to false")
                    fields[flag] = po[flag]
            if "default_effort" in po:
                _req(po["default_effort"] in EFFORTS, f"override.policies.{name}.default_effort invalid")
                _req(rank(EFFORTS, po["default_effort"]) >= rank(EFFORTS, cur.default_effort),
                     f"override.policies.{name}.default_effort may not be lower than {cur.default_effort!r}")
                fields["default_effort"] = po["default_effort"]
            out.policies[name] = Policy(**{**cur.__dict__, **fields})
            if fields:
                changes.append(f"policy {name}: {sorted(fields)}")
    out.override_changes = changes
    return out


def load_project_override(base: RoutingPolicies, path: str | Path) -> RoutingPolicies:
    path = Path(path)
    _req(path.is_file(), f"project override file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from None
    return apply_project_override(base, raw, source=str(path))
