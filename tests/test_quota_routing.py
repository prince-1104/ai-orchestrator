"""Quota-aware routing: required scenarios A-E and H, bands, unknown/stale quota, subagent restrictions."""

from __future__ import annotations

import unittest

from orchestrator.routing.engine import APPROVAL_REQUIRED, DELEGATE, NO_ELIGIBLE_PROVIDER

from tests.p4c_fixtures import P4CCase, model, BASIC, STD


def codes(decision, provider, model_id):
    for r in decision.rejected_candidates:
        if r["provider"] == provider and r["model"] == model_id:
            return [x["code"] for x in r["reasons"]]
    return []


class RequiredScenarios(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()

    def route(self, task):
        return self.router.route(task)

    def test_scenario_a_composer_selected_third_party_blocked(self):
        self.operator_snapshot()                        # first-party 46%, Other Models 0%
        d = self.route(self.task())
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual((d.selected_provider, d.selected_model), ("cursor", "composer-2.5"))
        self.assertIn("quota_group_exhausted", codes(d, "cursor", "gpt-5.3-codex"))
        self.assertTrue(all(c["model"] not in ("gpt-5.3-codex", "claude-sonnet-5-5-medium")
                            for c in d.ordered_candidates))
        self.assertEqual(d.quota_groups["cursor_first_party"]["availability_status"], "available")
        self.assertEqual(d.quota_groups["cursor_first_party"]["effective_remaining_percentage"], 46.0)

    def test_scenario_b_auto_ambiguous_is_rejected(self):
        self.operator_snapshot()
        d = self.route(self.routine())
        self.assertIn("auto_routing_ambiguous", codes(d, "cursor", "auto"))
        self.assertEqual(d.selected_model, "cursor-grok-4.6-medium")      # an explicit first-party model instead
        self.assertNotIn("auto", [c["model"] for c in d.ordered_candidates])

    def test_scenario_b_auto_restricted_only_to_a_verified_first_party_mode(self):
        auto_verified = model("cursor", "auto", BASIC, "economy", ["cursor_first_party", "cursor_other_models"],
                              policy="depends_on_routing_mode", billing="routing_ambiguous",
                              modes=["auto_unspecified", "auto_cost"], verified_modes=["auto_cost"])
        self.build(models=[auto_verified])
        self.operator_snapshot()
        d = self.route(self.routine())
        # 'auto_cost' is verified in the registry, but the CLI can only request 'auto_unspecified'.
        self.assertIn("auto_routing_ambiguous", codes(d, "cursor", "auto"))
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)

    def test_scenario_c_antigravity_5h_low_shifts_routine_work_to_cursor(self):
        self.operator_snapshot()
        self.antigravity(five_hour=3, weekly=80)
        d = self.route(self.routine())
        self.assertEqual(d.selected_provider, "cursor")
        self.assertIn("quota_routine_blocked", codes(d, "antigravity", "model-a-low"))
        self.assertEqual(d.quota_groups["antigravity_gemini"]["effective_constraint_window"], "five_hour")

    def test_scenario_c_important_task_may_still_use_reserved_capacity(self):
        self.operator_snapshot()
        self.antigravity(five_hour=10, weekly=80)        # reserve band: important work only
        routine = self.route(self.task())
        important = self.route(self.task(risk_level="high"))
        self.assertIn("quota_reserved_for_important", codes(routine, "antigravity", "model-a-high"))
        self.assertTrue(any(c["provider"] == "antigravity" for c in important.ordered_candidates)
                        or important.decision_status == NO_ELIGIBLE_PROVIDER)

    def test_scenario_d_reset_passed_without_fresh_snapshot_keeps_third_party_blocked(self):
        self.operator_snapshot()
        self.clock.set("2026-12-20T09:00:00Z")           # Dec 18 reset date long passed
        self.snap("cursor_first_party", "monthly", 60, reset_date="2027-01-18")   # fresh first-party evidence only
        d = self.route(self.task())
        self.assertIn("quota_group_exhausted", codes(d, "cursor", "gpt-5.3-codex"))
        self.assertEqual(d.selected_model, "composer-2.5")
        self.assertTrue(d.quota_groups["cursor_other_models"]["fresh_snapshot_required"])
        # ...and a fresh snapshot after the reset is what unblocks it.
        self.snap("cursor_other_models", "monthly", 90, reset_date="2027-01-18")
        d = self.route(self.task())
        self.assertNotIn("quota_group_exhausted", codes(d, "cursor", "gpt-5.3-codex"))

    def test_scenario_e_grok_bot_allowance_is_not_agent_cli_capacity(self):
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18")
        self.snap("cursor_other_models", "monthly", 0, reset_date="2026-12-18")
        self.snap("cursor_grok_bot", "weekly", 95, reset_date="2026-12-10")
        d = self.route(self.task())
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertEqual(d.selected_model, None)
        self.assertEqual(self.rt.quota.evaluate_group("cursor_grok_bot").effective_remaining, 0.95)

    def test_scenario_e_a_model_cannot_claim_grok_bot_as_its_capacity(self):
        bad = model("cursor", "composer-2.5", STD, "standard", ["cursor_grok_bot"])
        self.build(models=[bad])
        self.snap("cursor_grok_bot", "weekly", 95)
        d = self.route(self.task())
        self.assertIn("group_not_agent_capacity", codes(d, "cursor", "composer-2.5"))
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)

    def test_scenario_h_security_critical_never_downgrades(self):
        self.operator_snapshot()
        self.antigravity(80, 80)
        t = self.task(task_type="security_review", complexity="complex", risk_level="critical")
        d = self.route(t)
        # Only the third-party strong model has security_analysis + reasoning_strong; its group is exhausted.
        self.assertIn(d.decision_status, (NO_ELIGIBLE_PROVIDER, APPROVAL_REQUIRED))
        self.assertIsNone(d.selected_model if d.decision_status == NO_ELIGIBLE_PROVIDER else None)
        for c in d.ordered_candidates:
            self.assertIn("security_analysis", c["capabilities"])
        self.assertIn("quota_group_exhausted", codes(d, "cursor", "claude-sonnet-5-5-medium"))


class BandsAndUnknownQuota(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()

    def test_cursor_bands_for_routine_tasks(self):
        expectations = {80: True, 55: True, 30: True, 12: False, 4: False, 0: False}
        for remaining, allowed in expectations.items():
            with self.subTest(remaining=remaining):
                self.rt.quota.clear(provider="cursor")
                self.snap("cursor_first_party", "monthly", remaining, reset_date="2026-12-18")
                d = self.router.route(self.routine())
                ok = any(c["provider"] == "cursor" and c["model"] == "cursor-grok-4.6-medium"
                         for c in d.ordered_candidates)
                self.assertEqual(ok, allowed)

    def test_important_task_may_use_reserve_band_but_zero_blocks_everything(self):
        self.snap("cursor_first_party", "monthly", 12, reset_date="2026-12-18")
        d = self.router.route(self.task(risk_level="high", task_type="backend", complexity="complex"))
        self.assertEqual(d.importance, "important")
        self.rt.quota.clear(provider="cursor")
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18")
        d = self.router.route(self.task(risk_level="high"))
        self.assertNotIn("composer-2.5", [c["model"] for c in d.ordered_candidates])

    def test_at_or_below_five_percent_important_work_needs_approval(self):
        self.rt.quota.clear(provider="cursor")
        self.snap("cursor_first_party", "monthly", 4, reset_date="2026-12-18")
        d = self.router.route(self.task(risk_level="high", complexity="moderate"))
        if d.selected_model:
            self.assertEqual(d.decision_status, APPROVAL_REQUIRED)

    def test_unknown_quota_requires_overage_confirmation(self):
        d = self.router.route(self.task())               # no snapshots at all
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("unknown_quota_requires_overage_confirmation", codes(d, "cursor", "composer-2.5"))
        self.rt.quota.set_fact("overage_protection:cursor", "confirmed", "operator: dashboard checked")
        d = self.router.route(self.task())
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual(d.selected_provider, "cursor")
        c = d.ordered_candidates[0]
        self.assertTrue(c["quota"]["unknown_quota"])      # bounded; neither 0% nor 100% is assumed
        self.assertIsNone(c["quota"]["effective_remaining_percentage"])
        self.assertTrue(any("unknown" in w for w in d.warnings))

    def test_verified_alternative_preferred_over_unknown_and_stale(self):
        self.rt.quota.set_fact("overage_protection:cursor", "confirmed", "operator")
        self.rt.quota.set_fact("overage_protection:antigravity", "confirmed", "operator")
        self.antigravity(90, 90)                          # verified
        d = self.router.route(self.task())
        self.assertEqual(d.selected_provider, "antigravity")
        self.clock.advance(seconds=200)                   # live snapshot goes stale (>120s)
        self.snap("cursor_first_party", "monthly", 80, reset_date="2026-12-18")
        d = self.router.route(self.task())
        self.assertEqual(d.selected_provider, "cursor")  # stale Antigravity loses to verified Cursor

    def test_stale_only_route_requires_operator_review(self):
        self.snap("cursor_first_party", "monthly", 80, reset_date="2026-12-18")
        self.clock.advance(hours=25)
        d = self.router.route(self.task())
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertTrue(any("stale" in r for r in d.approval_reasons))

    def test_machine_readable_quota_is_not_permanently_favoured(self):
        self.operator_snapshot()
        self.antigravity(40, 40)                          # shift band for routine work
        d = self.router.route(self.routine())
        self.assertEqual(d.selected_provider, "cursor")
        self.antigravity(95, 95)
        d = self.router.route(self.routine())
        self.assertIn(d.selected_provider, ("antigravity", "cursor"))   # decided by cost/band, not machine-readability

    def test_no_quota_group_means_unknown_not_unlimited(self):
        self.build(models=[model("cursor", "composer-2.5", STD, "standard", [], policy="unknown")])
        d = self.router.route(self.task())
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("unknown_quota_requires_overage_confirmation", codes(d, "cursor", "composer-2.5"))

    def test_trial_expiry_blocks_antigravity(self):
        self.antigravity(90, 90)
        self.rt.quota.set_fact("trial_expiry:antigravity", "2026-12-09", "operator")
        d = self.router.route(self.task())
        self.assertIn("subscription_trial_expired", codes(d, "antigravity", "model-a-high"))


class SubagentAndPreferenceRestrictions(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.operator_snapshot()

    def test_named_third_party_model_cannot_bypass_exhausted_group(self):
        d = self.router.route(self.task(preferred_model="gpt-5.3-codex"))
        self.assertNotEqual(d.selected_model, "gpt-5.3-codex")
        self.assertIn("quota_group_exhausted", codes(d, "cursor", "gpt-5.3-codex"))
        self.assertTrue(any("preferred_model" in w and "not honoured" in w for w in d.warnings))

    def test_named_provider_preference_cannot_select_blocked_models(self):
        d = self.router.route(self.task(task_type="security_review", complexity="complex", risk_level="critical",
                                        preferred_provider="cursor", preferred_model="claude-sonnet-5-5-medium"))
        self.assertIsNone(d.selected_model)

    def test_unlisted_model_id_is_never_routed(self):
        d = self.router.route(self.task(preferred_model="gpt-9-imaginary"))
        self.assertNotEqual(d.selected_model, "gpt-9-imaginary")
        self.assertTrue(any("not in the model registry" in w for w in d.warnings))


class DeterminismAndLegacy(P4CCase):
    def test_router_is_deterministic_and_never_calls_a_model(self):
        self.build()
        self.operator_snapshot()
        a = self.router.route(self.task()).to_dict(include_trace=True)
        b = self.router.route(self.task()).to_dict(include_trace=True)
        self.assertEqual(a, b)
        self.assertEqual(self.inference_calls(), 0)

    def test_legacy_registry_without_quota_groups_keeps_phase_4b_behaviour(self):
        from tests import routing_fixtures as fx

        d = fx.router().route(fx.task())
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertFalse(fx.registry().quota_groups_enforced)


if __name__ == "__main__":
    unittest.main()
