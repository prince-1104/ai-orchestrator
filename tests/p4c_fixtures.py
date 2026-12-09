"""Phase 4C test fixtures: fake provider CLIs, a mocked clock, a quota-group-aware registry.

Model ids that execute through the fake CLIs are real-looking ids the fakes list
(``composer-2.5``, ``cursor-grok-4.6-medium``, ``gpt-5.3-codex``, ``auto``, ``model-a-*``);
nothing here claims anything about the real providers' behaviour.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from orchestrator.clock import FakeClock
from orchestrator.config import load_config
from orchestrator.coordinator import Coordinator
from orchestrator.execution import run_process
from orchestrator.providers import get_adapter
from orchestrator.routing.context import build_router
from orchestrator.runtime import build_runtime

from tests.helpers import FAKE_CLI, TempDirTestCase

ROOT = Path(__file__).resolve().parent.parent
QUOTA_CONFIG = ROOT / "config" / "quota.json"
POLICIES = ROOT / "config" / "routing_policies.json"
START = "2026-12-09T16:30:00Z"
EVIDENCE = "test fixture evidence"

ALL_EFFORTS = {"low": "low", "medium": "medium", "high": "high", "maximum": "max"}
PROVIDERS = {
    "claude_code": {"routable": False, "not_routable_reason": "Claude headless execution is disabled",
                    "execution_modes": [], "effort_control": "flag", "effort_flag": "--effort",
                    "effort_values": ALL_EFFORTS, "quota_visibility": "none"},
    "cursor": {"routable": True, "execution_modes": ["analysis"], "effort_control": "none", "effort_values": {},
               "quota_visibility": "none"},
    "antigravity": {"routable": True, "execution_modes": ["analysis"], "effort_control": "flag",
                    "effort_flag": "--effort", "effort_values": ALL_EFFORTS, "quota_visibility": "live"},
}


def model(provider, model_id, tags, tier, groups, policy="shared_group", billing="first_party", enabled=True,
          eligibility="confirmed", modes=None, verified_modes=None):
    return {
        "provider": provider, "model_id": model_id, "display_name": model_id, "capability_tags": tags,
        "relative_cost_tier": tier,
        "supported_efforts": list(ALL_EFFORTS) if provider == "antigravity" else [],
        "enabled": enabled, "subscription_eligibility": eligibility,
        "eligibility_evidence": EVIDENCE if eligibility == "confirmed" else None,
        "availability": {"status": "available", "source": "mock", "checked": "2026-12-09"},
        "assessment": {"source": "test_fixture"},
        "quota_group_ids": groups, "quota_consumption_policy": policy, "billing_class": billing,
        "evidence_timestamp": "2026-12-09", "supported_routing_modes": modes or ["explicit"],
        "verified_first_party_modes": verified_modes or [], "actual_model_visibility": "unknown",
    }


BASIC = ["code_read", "code_write", "documentation", "test_design"]
STD = BASIC + ["frontend_ui", "reasoning_standard"]
STRONG = STD + ["reasoning_strong", "security_analysis"]

MODELS = [
    model("antigravity", "model-a-low", BASIC, "economy", ["antigravity_gemini"], billing="provider_subscription"),
    model("antigravity", "model-a-high", STD, "standard", ["antigravity_gemini"], billing="provider_subscription"),
    model("cursor", "composer-2.5", STD, "standard", ["cursor_first_party"]),
    model("cursor", "cursor-grok-4.6-medium", BASIC, "economy", ["cursor_first_party"]),
    model("cursor", "gpt-5.3-codex", STD, "standard", ["cursor_other_models"], billing="third_party"),
    model("cursor", "claude-sonnet-5-5-medium", STRONG, "premium", ["cursor_other_models"], billing="third_party"),
    model("cursor", "auto", BASIC, "economy", ["cursor_first_party", "cursor_other_models"],
          policy="depends_on_routing_mode", billing="routing_ambiguous", modes=["auto_unspecified"]),
]
CURSOR_IDS = ["composer-2.5", "cursor-grok-4.6-medium", "gpt-5.3-codex", "claude-sonnet-5-5-medium", "auto"]
FLAVORS = {"claude_code": "claude", "cursor": "cursorx", "antigravity": "agy"}


class P4CCase(TempDirTestCase):
    """Builds a runtime, router and coordinator wired to fake CLIs and a mocked clock."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock(START)
        self.exec_calls: list[tuple[str, list[str]]] = []

    # -- construction ------------------------------------------------------------------
    def build(self, scenarios: dict[str, str] | None = None, models=None, budgets: dict | None = None,
              circuit: dict | None = None, fallback: dict | None = None, records: dict | None = None):
        scenarios = scenarios or {}
        registry = {"schema_version": 1, "verified_at": "2026-12-09", "quota_groups_enforced": True,
                    "providers": copy.deepcopy(PROVIDERS), "models": copy.deepcopy(MODELS if models is None else models)}
        reg_path = self.tmp / "registry.json"
        reg_path.write_text(json.dumps(registry), encoding="utf-8")
        providers = {}
        verified = {"cursor": CURSOR_IDS, "antigravity": ["model-a-low", "model-a-high"], "claude_code": ["sonnet"]}
        for name, flavor in FLAVORS.items():
            providers[name] = {
                "command_override": ["{python}", FAKE_CLI, flavor, scenarios.get(name, "success"),
                                     (records or {}).get(name, "-")],
                "verified_models": verified[name], "timeout_seconds": 20, "discovery_timeout_seconds": 20}
        providers["cursor"]["bedrock_check_timeout_seconds"] = 3
        raw = {
            "logging": {"path": str(self.tmp / "logs" / "usage.jsonl")},
            "workspace": {"root": None},
            "state": {"dir": str(self.tmp / "runtime")},
            "routing": {"registry_path": str(reg_path), "policies_path": str(POLICIES)},
            "quota": {"config_path": str(QUOTA_CONFIG)},
            "providers": providers,
        }
        if budgets:
            raw["budgets"] = budgets
        if circuit:
            raw["circuit_breaker"] = circuit
        if fallback:
            raw["coordinator"] = {"fallback": fallback}
        path = self.tmp / "config.json"
        path.write_text(json.dumps(raw), encoding="utf-8")
        self.config = load_config(path)
        self.rt = build_runtime(self.config, clock=self.clock)
        self.router = build_router(self.config, runtime=self.rt)
        self.coord = Coordinator(self.config, self.rt, self.router, adapter_factory=self._factory)
        return self.coord

    def _factory(self, name):
        from orchestrator.coordinator import _CaptureLog

        def runner(command, args, **kw):
            if "--print" in args or "-p" in args:      # an inference invocation (discovery never uses --print)
                self.exec_calls.append((name, list(args)))
            return run_process(command, args, **kw)
        return get_adapter(name, self.config, runner=runner, log=_CaptureLog())

    def inference_calls(self, provider: str | None = None) -> int:
        return len([c for c in self.exec_calls if provider in (None, c[0])])

    # -- quota helpers -------------------------------------------------------------------
    def snap(self, group: str, window: str, remaining: float, *, source_kind="manual", reset_date=None,
             reset_at=None, observed_at=None, tz=None):
        return self.rt.quota.record_snapshot(
            quota_group=group, window_type=window, remaining_percentage=remaining, observed_at=observed_at,
            reset_date=reset_date, reset_at=reset_at, reset_timezone=tz, source="test", source_kind=source_kind,
            evidence_reference="test snapshot")

    def operator_snapshot(self):
        """The supplied December 9 Cursor dashboard snapshot (operator-provided, manual)."""
        self.snap("cursor_first_party", "monthly", 46, reset_date="2026-12-18", observed_at="2026-12-09T16:17:00Z")
        self.snap("cursor_other_models", "monthly", 0, reset_date="2026-12-18", observed_at="2026-12-09T16:17:00Z")
        self.snap("cursor_grok_bot", "weekly", 95, reset_date="2026-12-10", observed_at="2026-12-09T16:17:00Z")

    def antigravity(self, five_hour: float, weekly: float):
        self.snap("antigravity_gemini", "five_hour", five_hour, source_kind="live", reset_at="2026-12-09T18:44:42Z")
        self.snap("antigravity_gemini", "weekly", weekly, source_kind="live", reset_at="2026-12-16T13:44:42Z")

    # -- tasks -------------------------------------------------------------------------------
    def task(self, **kw):
        ws = kw.pop("workspace", None) or str(self.workspace())
        base = {"task_id": kw.pop("task_id", "t-1"), "objective": "Summarise the module layout",
                "task_type": "backend", "complexity": "moderate", "risk_level": "low", "workspace": ws}
        base.update(kw)
        return base

    def routine(self, **kw):
        """Cheap, low-risk task: economy policy."""
        return self.task(task_type="documentation", complexity="simple", risk_level="low", **kw)
