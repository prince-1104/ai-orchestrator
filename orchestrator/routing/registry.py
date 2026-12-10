"""Model capability registry.

Each record separates two kinds of information:

* **configured** (operator decisions, never derived from a model's name):
  ``capability_tags``, ``relative_cost_tier``, ``enabled``, ``subscription_eligibility``
  and its evidence, ``supported_efforts``.
* **discovered** (observed from the installed CLI): whether the model id is listed,
  its CLI label, and the effort values the CLI actually accepts. Without a live
  refresh the router uses the registry's recorded snapshot and says so.

Unknown values stay unknown: a model whose subscription eligibility is not
``confirmed`` (with evidence) is never routable.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..errors import ConfigError
from .schema import EFFORTS

PROVIDERS = ("claude_code", "cursor", "antigravity")
ELIGIBILITY = ("confirmed", "unconfirmed", "unknown", "excluded")
AVAILABILITY = ("available", "unavailable", "unknown", "unverifiable")
EFFORT_CONTROLS = ("flag", "none")
QUOTA_VISIBILITY = ("live", "none")
PROVIDER_KEYS = {"routable", "not_routable_reason", "execution_modes", "effort_control", "effort_flag",
                 "effort_values", "quota_visibility", "notes"}
CONSUMPTION_POLICIES = ("shared_group", "depends_on_routing_mode", "unknown")
BILLING_CLASSES = ("first_party", "third_party", "provider_subscription", "routing_ambiguous", "unknown")
ROUTING_MODES = ("explicit", "auto_cost", "auto_balance", "auto_intelligence", "auto_unspecified")
MODEL_VISIBILITY = ("reported", "not_reported", "unknown")
MODEL_KEYS = {"provider", "model_id", "display_name", "capability_tags", "relative_cost_tier", "supported_efforts",
              "enabled", "subscription_eligibility", "eligibility_evidence", "availability", "assessment", "notes",
              # Phase 4C
              "quota_group_ids", "quota_consumption_policy", "billing_class", "evidence_timestamp",
              "supported_routing_modes", "verified_first_party_modes", "actual_model_visibility", "plan_routing"}


@dataclass(frozen=True)
class ProviderRecord:
    name: str
    routable: bool
    not_routable_reason: str | None
    execution_modes: tuple[str, ...]
    effort_control: str
    effort_flag: str | None
    effort_values: dict[str, str]  # canonical effort -> CLI value
    quota_visibility: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "routable": self.routable, "not_routable_reason": self.not_routable_reason,
                "execution_modes": list(self.execution_modes), "effort_control": self.effort_control,
                "effort_flag": self.effort_flag, "effort_values": dict(self.effort_values),
                "quota_visibility": self.quota_visibility, "notes": self.notes}


@dataclass(frozen=True)
class ModelRecord:
    provider: str
    model_id: str
    display_name: str
    # -- configured -----------------------------------------------------------
    capability_tags: tuple[str, ...]
    relative_cost_tier: str
    supported_efforts: tuple[str, ...]
    enabled: bool
    subscription_eligibility: str
    eligibility_evidence: str | None
    assessment: dict[str, Any]
    # -- discovered -----------------------------------------------------------
    availability_status: str
    availability_source: str
    discovered_label: str | None = None
    discovered_effort_values: tuple[str, ...] | None = None
    notes: str = ""
    # -- Phase 4C quota-group awareness (configured; unknown by default) ---------
    quota_group_ids: tuple[str, ...] = ()
    quota_consumption_policy: str = "unknown"
    billing_class: str = "unknown"
    evidence_timestamp: str | None = None
    supported_routing_modes: tuple[str, ...] = ("explicit",)
    verified_first_party_modes: tuple[str, ...] = ()
    actual_model_visibility: str = "unknown"
    # Account plans whose only routing mode makes this model bill one known quota pool.
    plan_routing: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.model_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_id": self.model_id,
            "display_name": self.display_name,
            "configured": {
                "capability_tags": list(self.capability_tags),
                "relative_cost_tier": self.relative_cost_tier,
                "supported_efforts": list(self.supported_efforts),
                "enabled": self.enabled,
                "subscription_eligibility": self.subscription_eligibility,
                "eligibility_evidence": self.eligibility_evidence,
                "assessment": self.assessment,
                "quota_group_ids": list(self.quota_group_ids),
                "quota_consumption_policy": self.quota_consumption_policy,
                "billing_class": self.billing_class,
                "evidence_timestamp": self.evidence_timestamp,
                "supported_routing_modes": list(self.supported_routing_modes),
                "verified_first_party_modes": list(self.verified_first_party_modes),
                "actual_model_visibility": self.actual_model_visibility,
            },
            "discovered": {
                "availability_status": self.availability_status,
                "availability_source": self.availability_source,
                "label": self.discovered_label,
                "effort_values": (list(self.discovered_effort_values)
                                  if self.discovered_effort_values is not None else "not discovered"),
            },
            "notes": self.notes,
        }


@dataclass
class ModelRegistry:
    providers: dict[str, ProviderRecord]
    models: list[ModelRecord]
    verified_at: str | None = None
    source: str | None = None
    discovery: dict[str, Any] = field(default_factory=dict)
    # Phase 4C: when true every model's quota_group_ids are enforced by the quota gate.
    quota_groups_enforced: bool = False

    def get(self, provider: str, model_id: str) -> ModelRecord | None:
        return next((m for m in self.models if m.provider == provider and m.model_id == model_id), None)

    def find_model(self, model_id: str) -> list[ModelRecord]:
        return [m for m in self.models if m.model_id == model_id]

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "verified_at": self.verified_at,
                "providers": {n: p.to_dict() for n, p in self.providers.items()},
                "models": [m.to_dict() for m in self.models],
                "discovery": self.discovery or "not run (registry snapshot in use)"}

    def summary(self) -> list[dict[str, Any]]:
        return [{"model": m.key, "enabled": m.enabled, "eligibility": m.subscription_eligibility,
                 "availability": m.availability_status, "cost_tier": m.relative_cost_tier,
                 "capabilities": list(m.capability_tags)} for m in self.models]


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def parse_registry(raw: Any, capability_vocabulary: tuple[str, ...], cost_tiers: tuple[str, ...],
                   source: str | None = None) -> ModelRegistry:
    _req(isinstance(raw, dict), "model registry root must be a JSON object")
    _req(raw.get("schema_version") == 1, "model registry schema_version must be 1")
    unknown = sorted(set(raw) - {"schema_version", "_comment", "verified_at", "providers", "models",
                              "quota_groups_enforced"})
    _req(not unknown, f"model registry has unknown keys {unknown}")

    praw = raw.get("providers")
    _req(isinstance(praw, dict) and set(praw) == set(PROVIDERS), f"registry.providers must define {list(PROVIDERS)}")
    providers: dict[str, ProviderRecord] = {}
    for name in PROVIDERS:
        p = praw[name]
        where = f"registry.providers.{name}"
        _req(isinstance(p, dict), f"{where} must be an object")
        bad = sorted(set(p) - PROVIDER_KEYS)
        _req(not bad, f"{where} has unknown keys {bad}")
        _req(isinstance(p.get("routable"), bool), f"{where}.routable must be boolean")
        modes = p.get("execution_modes", [])
        _req(isinstance(modes, list) and set(modes) <= {"analysis"},
             f"{where}.execution_modes may only contain 'analysis' in Phase 4B")
        _req(p.get("effort_control") in EFFORT_CONTROLS, f"{where}.effort_control must be one of {EFFORT_CONTROLS}")
        ev = p.get("effort_values", {})
        _req(isinstance(ev, dict) and set(ev) <= set(EFFORTS) and all(isinstance(v, str) and v for v in ev.values()),
             f"{where}.effort_values must map canonical efforts {list(EFFORTS)} to CLI values")
        if p["effort_control"] == "flag":
            _req(isinstance(p.get("effort_flag"), str) and p["effort_flag"].startswith("--") and ev,
                 f"{where}: effort_control 'flag' requires effort_flag and effort_values")
        else:
            _req(not ev, f"{where}: effort_values must be empty when effort_control is 'none'")
        _req(p.get("quota_visibility") in QUOTA_VISIBILITY, f"{where}.quota_visibility must be one of {QUOTA_VISIBILITY}")
        if name == "claude_code":
            _req(p["routable"] is False, "registry.providers.claude_code.routable must be false: Claude headless "
                                         "execution stays disabled in Phase 4B")
        if not p["routable"]:
            _req(isinstance(p.get("not_routable_reason"), str) and p["not_routable_reason"],
                 f"{where}.not_routable_reason is required when routable is false")
        providers[name] = ProviderRecord(
            name=name, routable=p["routable"], not_routable_reason=p.get("not_routable_reason"),
            execution_modes=tuple(modes), effort_control=p["effort_control"], effort_flag=p.get("effort_flag"),
            effort_values=dict(ev), quota_visibility=p["quota_visibility"], notes=str(p.get("notes", "")))

    mraw = raw.get("models")
    _req(isinstance(mraw, list), "registry.models must be a list")
    models: list[ModelRecord] = []
    seen = set()
    for i, m in enumerate(mraw):
        where = f"registry.models[{i}]"
        _req(isinstance(m, dict), f"{where} must be an object")
        bad = sorted(set(m) - MODEL_KEYS)
        _req(not bad, f"{where} has unknown keys {bad}")
        prov = m.get("provider")
        _req(prov in PROVIDERS, f"{where}.provider must be one of {PROVIDERS}")
        mid = m.get("model_id")
        _req(isinstance(mid, str) and mid and mid == mid.strip(), f"{where}.model_id must be a non-empty string")
        where = f"registry model {prov}:{mid}"
        _req((prov, mid) not in seen, f"{where} is duplicated")
        seen.add((prov, mid))
        tags = m.get("capability_tags")
        _req(isinstance(tags, list) and all(isinstance(t, str) for t in tags), f"{where}.capability_tags must be a list")
        bad_tags = sorted(set(tags) - set(capability_vocabulary))
        _req(not bad_tags, f"{where}.capability_tags has unknown tags {bad_tags}")
        tier = m.get("relative_cost_tier")
        _req(tier in cost_tiers or tier == "unknown", f"{where}.relative_cost_tier must be one of {list(cost_tiers)} or 'unknown'")
        efforts = m.get("supported_efforts", [])
        _req(isinstance(efforts, list) and set(efforts) <= set(EFFORTS), f"{where}.supported_efforts must be within {list(EFFORTS)}")
        pr = providers[prov]
        if pr.effort_control == "none":
            _req(not efforts, f"{where}.supported_efforts must be empty: provider {prov} has no effort control")
        else:
            missing = sorted(set(efforts) - set(pr.effort_values))
            _req(not missing, f"{where}.supported_efforts {missing} have no CLI value in providers.{prov}.effort_values")
        _req(isinstance(m.get("enabled"), bool), f"{where}.enabled must be boolean")
        elig = m.get("subscription_eligibility")
        _req(elig in ELIGIBILITY, f"{where}.subscription_eligibility must be one of {ELIGIBILITY}")
        evidence = m.get("eligibility_evidence")
        if elig == "confirmed":
            _req(isinstance(evidence, str) and evidence.strip(),
                 f"{where}: 'confirmed' subscription eligibility requires eligibility_evidence")
        av = m.get("availability")
        _req(isinstance(av, dict) and av.get("status") in AVAILABILITY,
             f"{where}.availability.status must be one of {AVAILABILITY}")
        assessment = m.get("assessment", {})
        _req(isinstance(assessment, dict), f"{where}.assessment must be an object")
        gids = m.get("quota_group_ids", [])
        _req(isinstance(gids, list) and all(isinstance(g, str) and g for g in gids) and len(set(gids)) == len(gids),
             f"{where}.quota_group_ids must be a list of unique quota group ids")
        policy = m.get("quota_consumption_policy", "unknown")
        _req(policy in CONSUMPTION_POLICIES, f"{where}.quota_consumption_policy must be one of {CONSUMPTION_POLICIES}")
        bclass = m.get("billing_class", "unknown")
        _req(bclass in BILLING_CLASSES, f"{where}.billing_class must be one of {BILLING_CLASSES}")
        rmodes = m.get("supported_routing_modes", ["explicit"])
        _req(isinstance(rmodes, list) and rmodes and set(rmodes) <= set(ROUTING_MODES),
             f"{where}.supported_routing_modes must be a non-empty list within {ROUTING_MODES}")
        vmodes = m.get("verified_first_party_modes", [])
        _req(isinstance(vmodes, list) and set(vmodes) <= set(rmodes),
             f"{where}.verified_first_party_modes must be a subset of supported_routing_modes")
        vis = m.get("actual_model_visibility", "unknown")
        _req(vis in MODEL_VISIBILITY, f"{where}.actual_model_visibility must be one of {MODEL_VISIBILITY}")
        ets = m.get("evidence_timestamp")
        _req(ets is None or (isinstance(ets, str) and ets.strip()), f"{where}.evidence_timestamp must be a string")
        if policy == "shared_group":
            _req(bool(gids), f"{where}: quota_consumption_policy 'shared_group' requires quota_group_ids")
        routing = m.get("plan_routing")
        if routing is not None:
            _req(policy == "depends_on_routing_mode", f"{where}.plan_routing needs 'depends_on_routing_mode'")
            _req(isinstance(routing, dict) and set(routing) == {"plans", "quota_group_ids", "billing_class", "evidence"},
                 f"{where}.plan_routing must define plans, quota_group_ids, billing_class and evidence")
            _req(isinstance(routing["plans"], list) and routing["plans"]
                 and all(isinstance(x, str) and x and x == x.lower() for x in routing["plans"]),
                 f"{where}.plan_routing.plans must be lower-case plan names")
            _req(bool(routing["quota_group_ids"]) and set(routing["quota_group_ids"]) <= set(gids),
                 f"{where}.plan_routing.quota_group_ids must be a subset of quota_group_ids")
            _req(routing["billing_class"] == "first_party", f"{where}.plan_routing.billing_class must be first_party")
            _req(isinstance(routing["evidence"], str) and bool(routing["evidence"].strip()),
                 f"{where}.plan_routing requires evidence")
        models.append(ModelRecord(
            provider=prov, model_id=mid, display_name=str(m.get("display_name") or mid),
            capability_tags=tuple(sorted(set(tags))), relative_cost_tier=tier,
            supported_efforts=tuple(e for e in EFFORTS if e in efforts), enabled=m["enabled"],
            subscription_eligibility=elig, eligibility_evidence=evidence, assessment=copy.deepcopy(assessment),
            availability_status=av["status"],
            availability_source=f"registry snapshot ({av.get('source', 'unspecified')}, {av.get('checked', 'undated')})",
            discovered_label=av.get("label"), notes=str(m.get("notes", "")),
            quota_group_ids=tuple(gids), quota_consumption_policy=policy, billing_class=bclass,
            evidence_timestamp=ets, supported_routing_modes=tuple(rmodes), verified_first_party_modes=tuple(vmodes),
            actual_model_visibility=vis, plan_routing=copy.deepcopy(routing),
        ))
    enforced = raw.get("quota_groups_enforced", False)
    _req(isinstance(enforced, bool), "registry.quota_groups_enforced must be boolean")
    return ModelRegistry(providers=providers, models=models, verified_at=raw.get("verified_at"), source=source,
                         quota_groups_enforced=enforced)


def load_registry(path: str | Path, capability_vocabulary: tuple[str, ...], cost_tiers: tuple[str, ...]) -> ModelRegistry:
    path = Path(path)
    _req(path.is_file(), f"model registry file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from None
    return parse_registry(raw, capability_vocabulary, cost_tiers, source=str(path))


def apply_discovery(registry: ModelRegistry, observed: dict[str, dict[str, Any]]) -> ModelRegistry:
    """Overlay live discovery onto the registry. Configured fields are never changed.

    ``observed[provider]`` keys: ``installed`` (bool), ``model_ids`` (dict id->label, or
    None when the CLI cannot list models), ``effort_choices`` (list or None), ``source``.
    """
    models = []
    for m in registry.models:
        obs = observed.get(m.provider)
        if obs is None:
            models.append(m)
            continue
        src = f"live ({obs.get('source', 'discovery')})"
        if not obs.get("installed"):
            status, label = "unavailable", None
        elif obs.get("model_ids") is None:
            status, label = "unverifiable", None
        elif m.model_id in obs["model_ids"]:
            status, label = "available", obs["model_ids"][m.model_id]
        else:
            status, label = "unavailable", None
        efforts = obs.get("effort_choices")
        models.append(replace(m, availability_status=status, availability_source=src, discovered_label=label,
                              discovered_effort_values=tuple(efforts) if efforts is not None else None))
    out = ModelRegistry(providers=registry.providers, models=models, verified_at=registry.verified_at,
                        source=registry.source, quota_groups_enforced=registry.quota_groups_enforced)
    out.discovery = {p: {k: v for k, v in o.items() if k != "model_ids"} | {
        "model_count": len(o["model_ids"]) if isinstance(o.get("model_ids"), dict) else "cannot list"}
        for p, o in observed.items()}
    return out
