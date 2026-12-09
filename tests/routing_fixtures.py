"""Mocked registry, policies, harness view and quota data for routing tests.

Nothing here touches a real CLI: models, capabilities and quotas are invented test
fixtures (ids prefixed ``mock-``), not claims about real models.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from orchestrator.routing import HarnessView, Router, StaticQuotaSource, parse_policies, parse_registry

FAKES = Path(__file__).resolve().parent / "fakes"
POLICIES_RAW = json.loads((FAKES / "routing_policies.json").read_text(encoding="utf-8"))
ALL_EFFORTS = ["low", "medium", "high", "maximum"]


def _model(provider, model_id, tags, tier, eligibility="confirmed", enabled=True, availability="available",
           efforts=None):
    return {
        "provider": provider, "model_id": model_id, "display_name": model_id,
        "capability_tags": tags, "relative_cost_tier": tier,
        "supported_efforts": (efforts if efforts is not None else (ALL_EFFORTS if provider == "antigravity" else [])),
        "enabled": enabled, "subscription_eligibility": eligibility,
        "eligibility_evidence": "mock evidence" if eligibility == "confirmed" else None,
        "availability": {"status": availability, "source": "mock", "checked": "2026-12-09"},
        "assessment": {"source": "test_fixture"},
    }


PROVIDERS_RAW = {
    "claude_code": {"routable": False, "not_routable_reason": "Claude headless execution is disabled",
                    "execution_modes": [], "effort_control": "flag", "effort_flag": "--effort",
                    "effort_values": {"low": "low", "medium": "medium", "high": "high", "maximum": "max"},
                    "quota_visibility": "none"},
    "cursor": {"routable": True, "execution_modes": ["analysis"], "effort_control": "none", "effort_values": {},
               "quota_visibility": "none"},
    "antigravity": {"routable": True, "execution_modes": ["analysis"], "effort_control": "flag",
                    "effort_flag": "--effort",
                    "effort_values": {"low": "low", "medium": "medium", "high": "high", "maximum": "max"},
                    "quota_visibility": "live"},
}

MODELS_RAW = [
    _model("antigravity", "mock-ag-econ", ["code_read", "code_write", "documentation", "test_design"], "economy"),
    _model("antigravity", "mock-ag-std", ["code_read", "code_write", "documentation", "frontend_ui", "test_design",
                                          "reasoning_standard"], "standard"),
    _model("antigravity", "mock-ag-strong", ["code_read", "code_write", "documentation", "frontend_ui",
                                             "test_design", "reasoning_standard", "reasoning_strong",
                                             "security_analysis"], "premium"),
    _model("cursor", "mock-cu-econ", ["code_read", "code_write", "documentation"], "economy"),
    _model("cursor", "mock-cu-coder", ["code_read", "code_write", "frontend_ui", "test_design",
                                       "reasoning_standard"], "standard"),
    _model("cursor", "mock-cu-premium-unconfirmed", ["code_read", "code_write", "frontend_ui", "test_design",
                                                     "reasoning_standard", "reasoning_strong",
                                                     "security_analysis"], "premium", eligibility="unconfirmed"),
    _model("cursor", "mock-cu-unavailable", ["code_read", "code_write", "frontend_ui", "test_design",
                                             "reasoning_standard"], "economy", availability="unavailable"),
]


def registry_raw(models=None, providers=None):
    return {"schema_version": 1, "verified_at": "2026-12-09",
            "providers": copy.deepcopy(providers or PROVIDERS_RAW),
            "models": copy.deepcopy(MODELS_RAW if models is None else models)}


def policies(raw=None):
    return parse_policies(copy.deepcopy(raw or POLICIES_RAW), source="fixture")


def registry(models=None, providers=None, pol=None):
    pol = pol or policies()
    return parse_registry(registry_raw(models, providers), pol.capability_vocabulary, pol.cost_tiers,
                          source="fixture")


def harness(models=None, **kw):
    models = MODELS_RAW if models is None else models
    verified = {"claude_code": (), "cursor": (), "antigravity": ()}
    for m in models:
        verified[m["provider"]] += (m["model_id"],)
    return HarnessView(allowed_execution_modes=kw.get("modes", ("analysis",)),
                       provider_enabled=kw.get("enabled", {"claude_code": True, "cursor": True, "antigravity": True}),
                       verified_models=kw.get("verified", verified),
                       claude_headless_enabled=kw.get("claude_headless", False))


def router(models=None, quota=None, pol=None, harness_kw=None, providers=None):
    pol = pol or policies()
    return Router(registry(models, providers, pol), pol, harness(models, **(harness_kw or {})),
                  quota_source=StaticQuotaSource(quota or {}, source="mock quota"))


def task(**overrides):
    base = {"task_id": "t-1", "objective": "do the thing", "task_type": "backend", "complexity": "moderate",
            "risk_level": "medium", "workspace": "C:/work/project"}
    base.update(overrides)
    return base


def ag_quota(fraction, reset="2026-12-10T00:00:00Z"):
    return {"antigravity": {"status": "known", "source": "mock quota",
                            "buckets": [{"id": "weekly", "window": "7d", "remaining_fraction": fraction,
                                         "reset_time": reset}]}}
