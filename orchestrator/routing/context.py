"""Builds a Router from the Phase 4A configuration.

By default nothing is executed: the registry snapshot supplies availability and
every quota is ``unknown``. ``discover=True`` refreshes availability from the CLIs'
listing commands and ``live_quota=True`` reads ``agy usage --json``; neither invokes
a model or consumes model quota.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT, Config
from ..errors import ConfigError
from ..logstore import UsageLog
from .engine import HarnessView, Router
from .policy import RoutingPolicies, load_policies, load_project_override
from .quota import LiveAdapterQuotaSource, QuotaSource, UnknownQuotaSource
from .registry import ModelRegistry, apply_discovery, load_registry


def _path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_routing(config: Config, project_override: str | None = None) -> tuple[RoutingPolicies, ModelRegistry]:
    rc = config.raw.get("routing", {})
    policies = load_policies(_path(rc["policies_path"]))
    if project_override:
        policies = load_project_override(policies, project_override)
    registry = load_registry(_path(rc["registry_path"]), policies.capability_vocabulary, policies.cost_tiers)
    return policies, registry


def discover_live(config: Config, registry: ModelRegistry, adapters: dict[str, Any] | None = None) -> dict[str, Any]:
    """Collect listing/effort facts from installed CLIs (no model invocation)."""
    from ..providers import get_adapter

    observed: dict[str, dict[str, Any]] = {}
    for name in sorted({m.provider for m in registry.models}):
        adapter = (adapters or {}).get(name) or get_adapter(name, config)
        disc = adapter.discover()
        if not disc.get("installed"):
            observed[name] = {"installed": False, "model_ids": None, "effort_choices": None, "source": "discover"}
            continue
        listing = adapter.list_models()
        ids = ({m["id"]: m.get("label") for m in listing.get("models", [])}
               if listing.get("supported") else None)
        prov = registry.providers[name]
        effort_choices = None
        if prov.effort_control == "flag":
            effort_choices = adapter.choices(prov.effort_flag) if adapter.has_flag(prov.effort_flag) else []
        observed[name] = {"installed": True, "model_ids": ids, "effort_choices": effort_choices,
                          "source": listing.get("source", "listing")}
    return observed


def build_router(config: Config, project_override: str | None = None, discover: bool = False,
                 live_quota: bool = False, quota_source: QuotaSource | None = None,
                 runtime: Any | None = None) -> Router:
    """``runtime`` (a :class:`orchestrator.runtime.Runtime`) activates quota-group, circuit-breaker
    and calendar-reset awareness. It is only consulted when the registry declares
    ``quota_groups_enforced``; legacy registries keep the Phase 4B behaviour exactly."""
    policies, registry = load_routing(config, project_override)
    adapters: dict[str, Any] = {}
    if discover or live_quota:
        from ..providers import get_adapter

        adapters = {n: get_adapter(n, config) for n in sorted(registry.providers)}
    if discover:
        registry = apply_discovery(registry, discover_live(config, registry, adapters))
    log_summary = UsageLog(config.log_path).summary()
    if quota_source is None:
        quota_source = (LiveAdapterQuotaSource(adapters, log_summary)
                        if live_quota else UnknownQuotaSource(log_summary))
    gate = state_gate = None
    if runtime is not None and registry.quota_groups_enforced:
        from ..circuit import CircuitGate
        from .quota_gate import QuotaGate

        if live_quota:
            for provider in sorted(registry.providers):
                runtime.quota.refresh_live(provider)
        from ..intelligence import bind_routing_modes, withdraw_removed

        registry = withdraw_removed(registry, runtime.quota)    # cached listing; can only withdraw models
        registry = bind_routing_modes(registry, runtime.quota)  # needs fresh, verified plan evidence
        gate, state_gate = QuotaGate(runtime.quota), CircuitGate(runtime.circuits, registry)
    return Router(registry, policies, HarnessView.from_config(config), quota_source=quota_source,
                  state_gate=state_gate, quota_gate=gate)


def cross_check(config: Config, policies: RoutingPolicies, registry: ModelRegistry) -> dict[str, list[str]]:
    """Consistency between the registry, policies and the Phase 4A harness config."""
    errors: list[str] = []
    warnings: list[str] = []
    if registry.quota_groups_enforced:
        from ..quota.config import load_quota_config

        try:
            qc = load_quota_config(config.quota_config_path)
        except ConfigError as exc:
            errors.append(f"quota config: {exc}")
            qc = None
        if qc is not None:
            for m in registry.models:
                for gid in m.quota_group_ids:
                    g = qc.groups.get(gid)
                    if g is None:
                        errors.append(f"{m.key} references unknown quota group {gid!r}")
                    elif not g.agent_capacity:
                        errors.append(f"{m.key} lists quota group {gid} which is {g.kind}, not agent capacity")
                    elif g.provider != m.provider:
                        errors.append(f"{m.key} lists quota group {gid} owned by provider {g.provider}")
                if m.enabled and not m.quota_group_ids:
                    warnings.append(f"{m.key} declares no quota groups; its quota is unknown (bounded execution "
                                    "needs confirmed overage protection)")
                if m.quota_consumption_policy == "depends_on_routing_mode" and m.verified_first_party_modes:
                    warnings.append(f"{m.key} lists verified first-party modes, but the coordinator can only "
                                    "request 'auto_unspecified'")
    harness = HarnessView.from_config(config)
    keys = {m.key for m in registry.models}
    for m in registry.models:
        if m.enabled and m.model_id not in harness.verified_models.get(m.provider, ()):
            errors.append(f"{m.key} is enabled in the registry but not in providers.{m.provider}.verified_models")
        if m.enabled and m.subscription_eligibility != "confirmed":
            warnings.append(f"{m.key} is enabled but subscription eligibility is '{m.subscription_eligibility}'; "
                            "the router will reject it until confirmed with evidence")
        if m.enabled and m.availability_status != "available":
            warnings.append(f"{m.key} is enabled but availability is '{m.availability_status}'")
        if m.enabled and not harness.provider_enabled.get(m.provider, False):
            warnings.append(f"{m.key} is enabled but provider {m.provider} is disabled in the harness config")
    for name, pol in policies.policies.items():
        for k in pol.allowed_models or ():
            if k not in keys:
                errors.append(f"policy {name} allows unknown model {k}")
    for k in list(policies.allowed_models or ()) + list(policies.disabled_models):
        if k not in keys:
            warnings.append(f"project override references unknown model {k}")
    if harness.claude_headless_enabled:
        warnings.append("providers.claude_code.headless_execution_enabled is true in the harness config; "
                        "the router still never routes to Claude headless in Phase 4B")
    # Every policy should be satisfiable by at least one enabled, confirmed model, or say why not.
    for name, pol in policies.policies.items():
        tiers = set(pol.allowed_cost_tiers)
        ok = [m.key for m in registry.models if m.enabled and m.subscription_eligibility == "confirmed"
              and m.relative_cost_tier in tiers and set(pol.min_capabilities) <= set(m.capability_tags)
              and registry.providers[m.provider].routable]
        if not ok:
            warnings.append(f"policy {name}: no enabled, confirmed model meets its minimum capabilities "
                            f"{list(pol.min_capabilities)}; tasks under it will return NO_ELIGIBLE_PROVIDER")
    if not any(m.enabled for m in registry.models):
        warnings.append("no models are enabled; every delegation will return NO_ELIGIBLE_PROVIDER")
    return {"errors": errors, "warnings": warnings}


def validate_routing_config(config: Config, project_override: str | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {"orchestrator_config": {"status": "ok", "path": str(config.path) if config.path else None}}
    try:
        policies = load_policies(_path(config.raw["routing"]["policies_path"]))
        report["routing_policies"] = {"status": "ok", "path": policies.source,
                                      "policies": list(policies.policies)}
    except ConfigError as exc:
        report["routing_policies"] = {"status": "error", "error": str(exc)}
        report["valid"] = False
        return report
    if project_override:
        try:
            policies = load_project_override(policies, project_override)
            report["project_override"] = {"status": "ok", "path": project_override,
                                          "changes": policies.override_changes}
        except ConfigError as exc:
            report["project_override"] = {"status": "error", "path": project_override, "error": str(exc)}
            report["valid"] = False
            return report
    else:
        report["project_override"] = {"status": "none"}
    try:
        registry = load_registry(_path(config.raw["routing"]["registry_path"]), policies.capability_vocabulary,
                                 policies.cost_tiers)
        report["model_registry"] = {
            "status": "ok", "path": registry.source, "models": len(registry.models),
            "enabled": [m.key for m in registry.models if m.enabled],
            "enabled_and_confirmed": [m.key for m in registry.models
                                      if m.enabled and m.subscription_eligibility == "confirmed"],
        }
    except ConfigError as exc:
        report["model_registry"] = {"status": "error", "error": str(exc)}
        report["valid"] = False
        return report
    report["cross_checks"] = cross_check(config, policies, registry)
    report["valid"] = not report["cross_checks"]["errors"]
    return report
