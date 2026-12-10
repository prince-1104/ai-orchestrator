"""Phase 4F.5.2: automatic discovery and refresh, availability states, quota isolation.

Fake provider CLIs and a mocked clock; no inference against any real provider.
"""

from __future__ import annotations

import copy
import threading
import time

from orchestrator.errors import ErrorCategory
from orchestrator.failures import FailureKind
from orchestrator.intelligence import (AUTH_REQUIRED, AVAILABLE_UNMETERED, BILLING_BLOCKED, QUOTA_EXHAUSTED,
                                       RATE_LIMITED, UNSUPPORTED)
from orchestrator.providers.base import classify_failure, parse_retry_hint

from tests.mcp_fixtures import McpCase
from tests.p4c_fixtures import MODELS


class DynamicCase(McpCase):
    def setup_env(self, scenarios=None, *, session=None, **kw):
        self.usage_calls = 0
        self.listing = None                      # override for the cursor model listing
        self.mcp(scenarios, **kw)
        if session:
            self.grant(providers=session[0], max_attempts=session[1])

    def _factory(self, name):
        adapter = super()._factory(name)
        if name == "antigravity":
            real = adapter.get_usage

            def get_usage():
                self.usage_calls += 1
                time.sleep(0.2)                  # long enough for concurrent callers to overlap
                usage = real()                   # the fake reports weekly only; agy reports both windows
                if usage.get("groups"):
                    buckets = usage["groups"][0]["buckets"]
                    buckets.append({**buckets[0], "window": "5h"})
                return usage

            adapter.get_usage = get_usage
        if name == "cursor" and self.listing is not None:
            adapter.list_models = lambda: {"supported": True, "source": "test",
                                           "models": [{"id": i, "label": i} for i in self.listing]}
        return adapter

    def forget_cursor_quota(self):
        with self.rt.db.tx() as c:
            c.execute("DELETE FROM quota_snapshots WHERE quota_group LIKE 'cursor%'")
            c.execute("DELETE FROM quota_latch WHERE quota_group LIKE 'cursor%'")

    def coding(self, **kw):
        """Moderate task: standard-tier models (composer, gpt, claude) are in scope."""
        return self.mtask(task_type="backend", complexity="moderate", **kw)

    def confirm_overage(self):
        self.rt.quota.set_fact("overage_protection:cursor", "confirmed", "test")

    def rows(self):
        out = self.svc.list_models(include_ineligible=True)
        return {(m["provider"], m["model_id"]): m for m in out["models"]}, out

    @staticmethod
    def codes(out):
        return {(r["provider"], r["model"]): r["code"] for r in out["rejected_candidates"]}


class QuotaIsolationTests(DynamicCase):
    def test_auto_with_unverified_billing_mapping_stays_blocked(self):                       # B
        self.setup_env()
        out = self.svc.route_task(self.mtask(preferred_model="auto"))
        self.assertEqual(self.codes(out)[("cursor", "auto")], "auto_routing_ambiguous", out)
        self.assertEqual(self.rows()[0][("cursor", "auto")]["state"], BILLING_BLOCKED)

    def test_first_party_models_are_independent_of_other_models_exhaustion(self):            # C, M
        self.setup_env()
        for preferred, task in (("composer-2.5", self.coding), ("cursor-grok-4.6-medium", self.mtask)):
            out = self.svc.route_task(task(task_id=f"t-{preferred}", preferred_model=preferred))
            self.assertEqual(out["selected"]["model"], preferred, out)
        for named in ("gpt-5.3-codex", "claude-sonnet-5-5-medium"):
            out = self.svc.route_task(self.coding(task_id=f"t-{named}", preferred_model=named))
            self.assertNotEqual(out["selected"]["model"], named)
            # the premium model is already out on cost tier here; the standard one is out on quota alone
            expected = "quota_group_exhausted" if named == "gpt-5.3-codex" else "cost_tier_not_allowed"
            self.assertEqual(self.codes(out)[("cursor", named)], expected, out)
        self.assertEqual(self.rows()[0][("cursor", "gpt-5.3-codex")]["state"], QUOTA_EXHAUSTED)

    def test_unknown_quota_runs_bounded_only_with_overage_protection(self):                  # D, E
        self.setup_env(session=(("cursor",), 1))
        self.forget_cursor_quota()
        self.rt.quota.delete_fact("overage_protection:cursor")
        blocked = self.svc.delegate_task(self.coding(), "dry-000001")
        self.assertFalse(blocked["ok"])
        self.assertEqual(self.codes(blocked)[("cursor", "composer-2.5")],
                         "unknown_quota_requires_overage_confirmation", blocked)
        self.rt.quota.set_fact("overage_protection:cursor", "confirmed", "test")
        live = self.live(self.coding(task_id="t-2"))
        self.assertEqual((live["status"], live["attempt_count"]), ("SUCCESS", 1), live)
        row = self.rows()[0][("cursor", live["attempts"][0]["model"])]
        self.assertEqual(row["state"], AVAILABLE_UNMETERED)      # succeeded, balance still unmeasured
        self.assertIsNotNone(row["last_success_at"])

    def test_billing_cycle_renewal_does_not_invent_a_restored_balance(self):                 # L
        self.setup_env()
        self.clock.advance(20 * 86400)                           # past the 18th
        out = self.svc.route_task(self.coding(preferred_model="gpt-5.3-codex"))
        self.assertEqual(self.codes(out)[("cursor", "gpt-5.3-codex")], "quota_group_exhausted", out)
        group = self.rt.quota.evaluate_group("cursor_other_models")
        self.assertTrue(group.blocking and group.refresh_required, group.reasons)


class FailureAndSwitchingTests(DynamicCase):
    def test_exhaustion_latches_the_group_and_switches_to_another_authorized_provider(self):  # F, G
        self.setup_env({"cursor": "quota"}, session=(("cursor", "antigravity"), 2))
        live = self.live(self.mtask())
        self.assertEqual(live["status"], "SUCCESS", live)
        self.assertEqual([a["provider"] for a in live["attempts"]], ["cursor", "antigravity"])
        self.assertTrue(self.rt.quota.evaluate_group("cursor_first_party").blocking)
        self.assertFalse(self.rt.quota.evaluate_group("antigravity_gemini").blocking)
        rows = self.rows()[0]
        self.assertEqual({rows[("cursor", m)]["state"] for m in ("composer-2.5", "cursor-grok-4.6-medium")},
                         {QUOTA_EXHAUSTED})
        self.assertEqual(rows[("cursor", live["attempts"][0]["model"])]["last_rejection"], "QUOTA_EXHAUSTED")

    def test_one_attempt_session_never_makes_a_second_attempt(self):                          # N
        self.setup_env({"cursor": "quota"}, session=(("cursor", "antigravity"), 1))
        live = self.live(self.mtask())
        self.assertEqual((live["attempt_count"], self.inference_calls()), (1, 1), live)


class RefreshAndDiscoveryTests(DynamicCase):
    def test_stale_antigravity_quota_is_refreshed_before_routing_without_a_session(self):     # H
        self.setup_env()
        self.clock.advance(600)
        out = self.svc.route_task(self.mtask(preferred_provider="antigravity"))
        self.assertEqual(out["selected"]["provider"], "antigravity", out)
        self.assertEqual((self.usage_calls, self.inference_calls()), (1, 0))

    def test_concurrent_routing_shares_one_quota_refresh(self):                               # I
        self.setup_env()
        self.clock.advance(600)
        results = []
        threads = [threading.Thread(target=lambda i=i: results.append(self.svc.route_task(
            self.mtask(task_id=f"t-{i}", preferred_provider="antigravity")))) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual((len(results), self.usage_calls), (4, 1), results)
        self.assertEqual({r["selected"]["provider"] for r in results}, {"antigravity"})

    def test_discovery_withdraws_removed_models_and_restores_relisted_ones(self):             # J
        self.setup_env()
        self.listing = ["composer-2.5", "cursor-grok-4.6-medium"]
        self.svc.route_task(self.coding())
        self.listing = ["cursor-grok-4.6-medium", "brand-new-model"]
        self.clock.advance(3601)                                 # catalog cache expired
        self.operator_snapshot()
        out = self.svc.route_task(self.coding(preferred_model="composer-2.5"))
        self.assertEqual(self.codes(out)[("cursor", "composer-2.5")], "model_unavailable", out)
        self.assertEqual(self.rows()[0][("cursor", "composer-2.5")]["state"], UNSUPPORTED)
        self.listing = ["composer-2.5", "cursor-grok-4.6-medium"]
        self.clock.advance(3601)
        self.operator_snapshot()
        out = self.svc.route_task(self.coding(preferred_model="composer-2.5"))
        self.assertEqual(out["selected"]["model"], "composer-2.5", out)

    def test_newly_discovered_model_stays_restricted(self):                                   # K
        self.setup_env()
        out = self.svc.route_task(self.mtask(preferred_model="grok-4.7-low-fast"))
        self.assertNotEqual(out["selected"]["model"], "grok-4.7-low-fast")
        self.assertTrue(any("not in the model registry" in w for w in out["warnings"]), out["warnings"])
        rows, listing = self.rows()
        self.assertNotIn(("cursor", "grok-4.7-low-fast"), rows)
        self.assertGreaterEqual(listing["discovered_but_restricted"]["cursor"], 1)


def models_with_plan_routing():
    models = copy.deepcopy(MODELS)
    auto = next(m for m in models if m["model_id"] == "auto")
    auto["plan_routing"] = {"plans": ["pro"], "quota_group_ids": ["cursor_first_party"],
                            "billing_class": "first_party", "evidence": "test fixture"}
    return models


class CursorAutoTests(DynamicCase):
    def auto(self, **kw):
        return self.svc.route_task(self.mtask(preferred_model="auto", **kw))

    def test_verified_plan_binds_auto_to_the_first_party_pool_only(self):                     # A
        self.setup_env(models=models_with_plan_routing(), session=(("cursor",), 1))
        self.confirm_overage()
        out = self.auto()                                    # other-models pool is exhausted
        self.assertEqual((out["selected"]["model"], out["quota_groups"]), ("auto", ["cursor_first_party"]), out)
        live = self.live(self.mtask(task_id="t-2", preferred_model="auto"))
        self.assertEqual((live["status"], live["attempts"][0]["model"]), ("SUCCESS", "auto"), live)

    def test_auto_is_not_unlimited(self):
        self.setup_env(models=models_with_plan_routing())
        self.confirm_overage()
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18")
        self.assertEqual(self.codes(self.auto())[("cursor", "auto")], "quota_group_exhausted")

    def test_auto_needs_overage_protection_even_with_known_quota(self):
        self.setup_env(models=models_with_plan_routing())
        self.rt.quota.delete_fact("overage_protection:cursor")
        self.assertEqual(self.codes(self.auto())[("cursor", "auto")], "routing_mode_requires_overage_confirmation")

    def test_unlisted_plan_keeps_auto_blocked(self):
        models = models_with_plan_routing()
        next(m for m in models if m["model_id"] == "auto")["plan_routing"]["plans"] = ["ultra"]
        self.setup_env(models=models)
        self.assertEqual(self.codes(self.auto())[("cursor", "auto")], "auto_routing_ambiguous")


class StaleQuotaTests(DynamicCase):
    def test_aged_positive_reading_is_unknown_and_bounded_to_two_calls_an_hour(self):
        self.setup_env()
        self.confirm_overage()
        self.clock.advance(2 * 86400)
        self.grant(providers=("cursor",), max_attempts=3)
        routed = self.svc.route_task(self.mtask())
        self.assertEqual((routed["selected"]["provider"], routed["approval_required"]), ("cursor", False), routed)
        results = [self.live(self.mtask(task_id=f"t-{i}"), f"req-00000{i}") for i in range(3)]
        self.assertEqual([r["status"] for r in results[:2]], ["SUCCESS", "SUCCESS"], results)
        self.assertNotEqual(results[2].get("status"), "SUCCESS", results[2])
        self.assertEqual(self.inference_calls(), 2)

    def test_aged_low_reading_still_needs_approval(self):
        self.setup_env()
        self.snap("cursor_first_party", "monthly", 15, reset_date="2026-12-18")
        self.clock.advance(2 * 86400)
        out = self.svc.route_task(self.mtask())
        self.assertTrue(out["selected"]["provider"] != "cursor" or out["approval_required"], out)

    def test_aged_reading_without_overage_protection_does_not_become_bounded_unknown(self):
        self.setup_env()
        self.rt.quota.delete_fact("overage_protection:cursor")
        self.clock.advance(2 * 86400)
        out = self.svc.route_task(self.mtask())
        self.assertTrue(out["selected"]["provider"] != "cursor" or out["approval_required"], out)


class RateLimitTests(DynamicCase):
    def test_classification_separates_throttles_from_spent_allowances(self):
        for text, want in (
                ("HTTP 429 Too Many Requests", ErrorCategory.RATE_LIMITED),
                ("RESOURCE_EXHAUSTED: rate limit, retry later", ErrorCategory.RATE_LIMITED),
                ("You have exceeded your usage limit (HTTP 429)", ErrorCategory.QUOTA),
                ("429: quota exhausted", ErrorCategory.QUOTA),
                ("Not logged in. Please run `agent login`", ErrorCategory.AUTH),
                ("connect ECONNRESET (network error)", ErrorCategory.TRANSIENT_NETWORK)):
            self.assertEqual(classify_failure(text), want, text)
        self.assertEqual(parse_retry_hint("Try again in 2 minutes")[0], 120)
        self.assertEqual(parse_retry_hint("Retry-After: 30")[0], 30)
        self.assertEqual(parse_retry_hint("resets at 2026-12-09T17:00:00Z")[1], "2026-12-09T17:00:00Z")
        self.assertEqual(parse_retry_hint("try later"), (None, None))

    def test_rate_limit_cools_down_switches_and_recovers_without_latching_quota(self):
        self.setup_env({"cursor": "rate_limit"}, session=(("cursor", "antigravity"), 2))
        live = self.live(self.mtask())
        self.assertEqual([a["provider"] for a in live["attempts"]], ["cursor", "antigravity"], live)
        self.assertFalse(self.rt.quota.evaluate_group("cursor_first_party").blocking)
        self.assertEqual(self.rows()[0][("cursor", live["attempts"][0]["model"])]["state"], RATE_LIMITED)
        self.assertEqual(self.svc.route_task(self.mtask(task_id="t-2"))["selected"]["provider"], "antigravity")
        self.clock.advance(121)
        self.assertEqual(self.svc.route_task(self.mtask(task_id="t-3"))["selected"]["provider"], "cursor")

    def test_cooldown_is_bounded_and_never_lifts_quota_exhaustion(self):
        self.setup_env()
        self.rt.circuits.record_failure(FailureKind.RATE_LIMITED, "cursor", "composer-2.5", retry_after_s=10 ** 6)
        self.clock.advance(3601)
        self.assertEqual(self.rt.circuits.check("cursor", "composer-2.5"), [])
        self.assertTrue(self.rt.quota.evaluate_group("cursor_other_models").blocking)


class AuthRecoveryTests(DynamicCase):
    def fail(self, kind):
        self.rt.circuits.record_failure(kind, "cursor", "composer-2.5", ["cursor_first_party"])

    def test_verified_login_reopens_the_provider_but_not_exhausted_quota(self):
        self.setup_env()
        self.fail(FailureKind.AUTHENTICATION_FAILURE)
        self.assertNotEqual(self.svc.route_task(self.mtask())["selected"]["provider"], "cursor")
        self.assertEqual(self.rows()[0][("cursor", "composer-2.5")]["state"], AUTH_REQUIRED)
        self.clock.advance(901)                              # next login check is due
        out = self.svc.route_task(self.mtask(task_id="t-2", preferred_model="gpt-5.3-codex",
                                             task_type="backend", complexity="moderate"))
        self.assertEqual(self.rt.circuits.check("cursor", "composer-2.5"), [])
        self.assertEqual(self.codes(out)[("cursor", "gpt-5.3-codex")], "quota_group_exhausted", out)

    def test_failed_verification_keeps_the_provider_closed(self):
        self.setup_env({"cursor": "auth_fail"})
        self.fail(FailureKind.AUTHENTICATION_FAILURE)
        self.clock.advance(901)
        self.svc.route_task(self.mtask())
        self.assertEqual([b["blocker"] for b in self.rt.circuits.check("cursor", "composer-2.5")], ["auth"])

    def test_login_recovery_never_clears_a_billing_block(self):
        self.setup_env()
        self.fail(FailureKind.BILLING_AMBIGUITY)
        self.fail(FailureKind.AUTHENTICATION_FAILURE)
        self.clock.advance(901)
        self.svc.route_task(self.mtask())
        self.assertEqual([b["blocker"] for b in self.rt.circuits.check("cursor", "composer-2.5")], ["billing"])
