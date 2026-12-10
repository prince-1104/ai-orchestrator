"""Phase 4F.5.1: session-aware routing, dry-run/live consistency and rejection diagnostics.

Fake providers only. The base task reproduces the failed canary: a debugging analysis preferring
Antigravity, whose live quota snapshot is older than the 120s freshness limit by delegation time.
"""

from __future__ import annotations

import copy

from orchestrator.routing.engine import APPROVAL_REQUIRED, DELEGATE

from tests.mcp_fixtures import McpCase
from tests.p4c_fixtures import MODELS, STD, model


class SessionRoutingCase(McpCase):
    def setup_canary(self, session=("antigravity",), *, usage_works=True, max_attempts=1, task_ids=None, **kw):
        self.usage_works = usage_works
        self.mcp(**kw)
        if session:
            self.grant(providers=session, max_attempts=max_attempts, task_ids=task_ids)
        self.clock.advance(600)             # both live Antigravity windows are now stale

    def _factory(self, name):
        adapter = super()._factory(name)
        if name == "antigravity":
            real = adapter.get_usage

            def get_usage():
                if not self.usage_works:
                    return {"provider": name, "supported": True, "available": False, "error": "unavailable"}
                usage = real()              # the fake CLI reports weekly only; the real one reports both windows
                buckets = usage["groups"][0]["buckets"]
                buckets.append({**buckets[0], "window": "5h"})
                return usage

            adapter.get_usage = get_usage
        return adapter

    def canary(self, **kw):
        kw.setdefault("task_type", "debugging")
        kw.setdefault("complexity", "moderate")
        kw.setdefault("preferred_provider", "antigravity")
        kw.setdefault("preferred_model", "model-a-high")
        return self.mtask(**kw)

    def dry(self, task=None, request_id="dry-000001"):
        return self.svc.delegate_task(task or self.canary(), request_id)

    @staticmethod
    def codes(out):
        return {(r["provider"], r["model"]): r["code"] for r in out["rejected_candidates"]}


class SessionScopeTests(SessionRoutingCase):
    def test_antigravity_session_selects_antigravity_in_route_dry_run_and_live(self):
        self.setup_canary()
        task = self.canary()
        routed = self.svc.route_task(task)
        self.assertEqual((routed["decision_status"], routed["selected"]["provider"], routed["selected"]["model"]),
                         (DELEGATE, "antigravity", "model-a-high"), routed)
        self.assertEqual(routed["session_scope"], ["antigravity"])
        self.assertNotIn("cursor", [c["provider"] for c in routed["fallback_candidates"]])
        self.assertEqual(self.codes(routed)[("cursor", "composer-2.5")], "provider_not_authorized")

        dry = self.dry(task)
        self.assertTrue(dry["ok"], dry)
        self.assertEqual(dry["would_select"], {"provider": "antigravity", "model": "model-a-high"})
        self.assertEqual(self.inference_calls(), 0)

        live = self.svc.delegate_task(task, "req-000001", routed["routing_decision_id"], dry_run=False)
        self.assertEqual((live["status"], live["attempts"][0]["provider"], live["attempts"][0]["model"]),
                         ("SUCCESS", "antigravity", "model-a-high"), live)
        self.assertFalse(live["route_changed_since_decision"])
        self.assertEqual(self.inference_calls(), 1)

    def test_dry_run_alone_refreshes_stale_quota_inside_a_session(self):
        self.setup_canary()
        dry = self.dry()
        self.assertEqual((dry["decision_status"], dry["would_select"]["provider"]), (DELEGATE, "antigravity"), dry)

    def test_cursor_session_selects_cursor_despite_antigravity_preference(self):
        self.setup_canary(("cursor",))
        routed = self.svc.route_task(self.canary())
        self.assertEqual(routed["selected"]["provider"], "cursor", routed)
        self.assertEqual(self.codes(routed)[("antigravity", "model-a-high")], "provider_not_authorized")
        self.assertTrue(any("preferred_provider" in w for w in routed["warnings"]), routed["warnings"])
        self.assertEqual(self.dry()["would_select"]["provider"], "cursor")

    def test_outside_a_session_routing_stays_an_unconstrained_recommendation(self):
        self.setup_canary(None)
        routed = self.svc.route_task(self.canary())
        self.assertIsNone(routed["session_scope"])
        self.assertEqual(routed["selected"]["provider"], "cursor")      # cached evidence: antigravity is stale
        self.assertIn("antigravity", [c["provider"] for c in routed["fallback_candidates"]])
        self.assertNotIn("provider_not_authorized", self.codes(routed).values())


class PreferenceAndBudgetTests(SessionRoutingCase):
    @staticmethod
    def two_antigravity_models():
        models = copy.deepcopy(MODELS)
        models[0] = model("antigravity", "model-a-low", STD, "standard", ["antigravity_gemini"],
                          billing="provider_subscription")
        return models

    def test_eligible_model_preference_is_honoured_over_the_default_order(self):
        self.setup_canary(models=self.two_antigravity_models())
        default = self.svc.route_task(self.canary(preferred_model=None))["selected"]["model"]
        self.assertEqual(default, "model-a-high")
        self.assertEqual(self.svc.route_task(self.canary(preferred_model="model-a-low"))["selected"]["model"],
                         "model-a-low")

    def test_ineligible_preference_cannot_bypass_policy_or_authorization(self):
        self.setup_canary()
        for preferred in ("model-a-low", "composer-2.5"):     # lacks reasoning / unauthorized provider
            out = self.svc.route_task(self.canary(preferred_model=preferred, task_id=f"t-{preferred}"))
            self.assertEqual(out["selected"]["model"], "model-a-high", out)
            self.assertTrue(any("preferred_model" in w for w in out["warnings"]), out["warnings"])

    def test_one_attempt_session_still_uses_an_authorized_candidate_ranked_as_fallback(self):
        self.setup_canary(None)
        task = self.canary(preferred_provider=None, preferred_model=None)
        before = self.svc.route_task(task)                       # recommendation: antigravity is only a fallback
        self.assertEqual(before["selected"]["provider"], "cursor")
        self.grant(providers=("antigravity",), max_attempts=1)
        live = self.svc.delegate_task(task, "req-000001", before["routing_decision_id"], dry_run=False)
        self.assertEqual((live["status"], live["attempt_count"], live["attempts"][0]["provider"]),
                         ("SUCCESS", 1, "antigravity"), live)
        self.assertTrue(live["route_changed_since_decision"])

    def test_one_attempt_budget_with_multiple_models_makes_exactly_one_call(self):
        self.setup_canary(models=self.two_antigravity_models(), scenarios={"antigravity": "invalid_model"})
        live = self.live(self.canary())
        self.assertEqual((live["attempt_count"], self.inference_calls()), (1, 1), live)
        again = self.dry(self.canary(task_id="t-2"), "dry-000002")
        self.assertEqual(again["live_authorization"], {"authorized": False, "reason": "session_attempts_exhausted"})


class DiagnosticsTests(SessionRoutingCase):
    def test_stale_quota_is_reported_per_candidate_and_blocks_live_the_same_way(self):
        self.setup_canary(usage_works=False)
        task = self.canary()
        dry = self.dry(task)
        self.assertEqual(dry["decision_status"], APPROVAL_REQUIRED, dry)
        self.assertEqual(self.codes(dry)[("antigravity", "model-a-high")], "quota_evidence_stale")
        self.assertEqual(self.codes(dry)[("cursor", "composer-2.5")], "provider_not_authorized")
        self.assertEqual(dry["rejected_total"], len(dry["rejected_candidates"]))
        self.assertEqual(dry["rejected_total"], len(MODELS) + 1)   # every model, plus the unroutable claude_code

        routed = self.svc.route_task(task)
        self.assertEqual(routed["decision_status"], APPROVAL_REQUIRED, routed)
        live = self.svc.delegate_task(task, "req-000001", routed["routing_decision_id"], dry_run=False)
        self.assertEqual(live["error"]["code"], "routing_decision_not_delegable", live)
        self.assertEqual(self.inference_calls(), 0)

    def test_quota_going_stale_after_routing_is_caught_before_execution(self):
        self.setup_canary()
        task = self.canary()
        decision = self.route(task)
        self.usage_works = False
        self.clock.advance(300)
        live = self.svc.delegate_task(task, "req-000001", decision, dry_run=False)
        self.assertEqual((live["status"], live["attempt_count"]), (APPROVAL_REQUIRED, 0), live)
        self.assertEqual(self.codes(live)[("antigravity", "model-a-high")], "quota_evidence_stale")
        self.assertEqual(self.inference_calls(), 0)

    def test_coordinator_level_rejections_are_not_collapsed_into_a_generic_blocker(self):
        self.setup_canary(budgets={"max_calls_per_provider_per_hour": 1})
        self.rt.budgets.reserve("other", "other-a1", "antigravity")
        self.rt.budgets.finish("other-a1", 1.0)
        dry = self.dry()
        self.assertEqual(self.codes(dry)[("antigravity", "model-a-high")], "local_budget_hourly_calls", dry)
        self.assertIn("antigravity/model-a-high: local_budget_hourly_calls", dry["blockers"][0]["detail"])

    def test_unconfirmed_overage_with_unknown_quota_is_rejected(self):
        self.setup_canary(usage_works=False)
        with self.rt.db.tx() as c:
            c.execute("DELETE FROM quota_snapshots WHERE quota_group='antigravity_gemini'")
        self.rt.quota.delete_fact("overage_protection:antigravity")
        dry = self.dry()
        self.assertFalse(dry["ok"])
        self.assertEqual(self.codes(dry)[("antigravity", "model-a-high")],
                         "unknown_quota_requires_overage_confirmation", dry)

    def test_expired_session_is_refused_with_its_reason(self):
        self.setup_canary()
        task = self.canary()
        decision = self.route(task)
        self.clock.advance(31 * 60)
        self.assertEqual(self.dry(task)["live_authorization"], {"authorized": False, "reason": "session_expired"})
        live = self.svc.delegate_task(task, "req-000001", decision, dry_run=False)
        self.assertEqual(live["error"]["code"], "session_expired", live)
        self.assertEqual(self.inference_calls(), 0)

    def test_task_outside_session_scope_is_refused_with_its_reason(self):
        self.setup_canary(task_ids=["some-other-task"])
        self.assertEqual(self.dry()["live_authorization"],
                         {"authorized": False, "reason": "task_not_in_session_scope"})
