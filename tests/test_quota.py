"""Quota snapshots, freshness, windows, shared groups, calendar resets and the exhaustion latch."""

from __future__ import annotations

import json
import unittest
from datetime import date, datetime, timezone

from orchestrator.errors import ConfigError
from orchestrator.quota.config import parse_quota_config
from orchestrator.quota.manager import (BAND_BLOCK_ROUTINE, BAND_BLOCKED, BAND_ECONOMICAL, BAND_NORMAL, BAND_RESERVE,
                                        BAND_SHIFT, band_for)
from orchestrator.quota.reset import (PASSED, PENDING, POSSIBLE, monthly_reset_date_after, reset_bounds,
                                      reset_state)

from tests.p4c_fixtures import QUOTA_CONFIG, P4CCase


class ResetScheduleTests(unittest.TestCase):
    def test_calendar_based_monthly_reset_not_30_days(self):
        self.assertEqual(monthly_reset_date_after(18, date(2026, 12, 9)), date(2026, 12, 18))
        self.assertEqual(monthly_reset_date_after(18, date(2026, 12, 18)), date(2027, 1, 18))  # strictly after
        self.assertEqual(monthly_reset_date_after(18, date(2026, 12, 19)), date(2027, 1, 18))
        # 30 days after Dec 18 would be Jan 17: the calendar day is what counts.
        self.assertNotEqual(monthly_reset_date_after(18, date(2026, 12, 18)), date(2027, 1, 17))
        self.assertEqual(monthly_reset_date_after(31, date(2027, 1, 31)), date(2027, 2, 28))  # short month clamps

    def test_unknown_timezone_bounds_never_invent_a_timestamp(self):
        lo, hi = reset_bounds(None, date(2026, 12, 18), None)
        self.assertEqual(lo, datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc))   # 00:00 at UTC+14
        self.assertEqual(hi, datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))   # 24:00 at UTC-12
        now = lambda h: datetime(2026, 12, 17, h, 0, tzinfo=timezone.utc)  # noqa: E731
        self.assertEqual(reset_state(now(9), (lo, hi)), PENDING)
        self.assertEqual(reset_state(now(11), (lo, hi)), POSSIBLE)
        self.assertEqual(reset_state(datetime(2026, 12, 19, 13, tzinfo=timezone.utc), (lo, hi)), PASSED)

    def test_verified_timezone_narrows_bounds(self):
        lo, hi = reset_bounds(None, date(2026, 12, 18), "+05:30")
        self.assertEqual(lo, hi)
        self.assertEqual(lo, datetime(2026, 12, 17, 18, 30, tzinfo=timezone.utc))


class BandTests(unittest.TestCase):
    def test_thresholds(self):
        th = parse_quota_config(json.loads(QUOTA_CONFIG.read_text(encoding="utf-8"))).thresholds
        cases = [(1.0, BAND_NORMAL), (0.71, BAND_NORMAL), (0.70, BAND_ECONOMICAL), (0.46, BAND_ECONOMICAL),
                 (0.40, BAND_SHIFT), (0.21, BAND_SHIFT), (0.20, BAND_RESERVE), (0.06, BAND_RESERVE),
                 (0.05, BAND_BLOCK_ROUTINE), (0.01, BAND_BLOCK_ROUTINE), (0.0, BAND_BLOCKED), (None, None)]
        for value, band in cases:
            with self.subTest(value=value):
                self.assertEqual(band_for(value, th), band)


class QuotaManagerTests(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.q = self.rt.quota

    def test_independent_cursor_pools(self):
        self.operator_snapshot()
        first, other, bot = (self.q.evaluate_group(g) for g in ("cursor_first_party", "cursor_other_models",
                                                                "cursor_grok_bot"))
        self.assertEqual((first.availability_status, first.effective_remaining), ("available", 0.46))
        self.assertTrue(other.blocking)
        self.assertEqual(other.availability_status, "exhausted")
        self.assertFalse(first.blocking)           # Other Models exhaustion does not disable first-party
        self.assertEqual(bot.effective_remaining, 0.95)
        self.assertFalse(bot.agent_capacity)

    def test_effective_remaining_is_most_restrictive_fresh_window(self):
        self.antigravity(five_hour=8, weekly=80)
        st = self.q.evaluate_group("antigravity_gemini")
        self.assertAlmostEqual(st.effective_remaining, 0.08)
        self.assertEqual(st.effective_window, "five_hour")
        self.assertEqual(st.band, BAND_RESERVE)

    def test_windows_tracked_independently(self):
        self.antigravity(five_hour=90, weekly=15)
        st = self.q.evaluate_group("antigravity_gemini")
        self.assertEqual(st.effective_window, "weekly")
        self.assertAlmostEqual(st.effective_remaining, 0.15)
        self.assertEqual({w.window_type: w.remaining_percentage for w in st.windows},
                         {"five_hour": 90, "weekly": 15})

    def test_snapshot_normalisation_and_validation(self):
        sid = self.snap("cursor_first_party", "monthly", 46)
        row = self.q.history(limit=1)[0]
        self.assertEqual(row["id"], sid)
        self.assertEqual(row["used_percentage"], 54)
        self.assertEqual(row["source_kind"], "manual")
        with self.assertRaises(ConfigError):                    # inconsistent
            self.q.record_snapshot(quota_group="cursor_first_party", window_type="monthly", used_percentage=10,
                                   remaining_percentage=50, source="t", source_kind="manual")
        with self.assertRaises(ConfigError):                    # nothing inferred
            self.q.record_snapshot(quota_group="cursor_first_party", window_type="monthly", source="t",
                                   source_kind="manual")
        with self.assertRaises(ConfigError):                    # wrong window for the group
            self.snap("cursor_first_party", "weekly", 50)
        with self.assertRaises(ConfigError):                    # future observation
            self.snap("cursor_first_party", "monthly", 50, observed_at="2026-12-10T00:00:00Z")
        with self.assertRaises(ConfigError):                    # unverifiable timezone is refused, not guessed
            self.snap("cursor_first_party", "monthly", 50, tz="Not/AZone")
        with self.assertRaises(ConfigError):
            self.q.record_snapshot(quota_group="cursor_first_party", window_type="monthly",
                                   remaining_percentage=50, observed_at="2026-12-09T10:00:00",
                                   source="t", source_kind="manual")   # no UTC offset

    def test_fresh_stale_and_unknown(self):
        self.assertEqual(self.q.evaluate_group("cursor_first_party").availability_status, "unknown")
        self.snap("cursor_first_party", "monthly", 46)
        self.assertEqual(self.q.evaluate_group("cursor_first_party").freshness_status, "fresh")
        self.clock.advance(hours=24, seconds=5)                      # manual Cursor freshness is 24h
        st = self.q.evaluate_group("cursor_first_party")
        self.assertEqual((st.freshness_status, st.availability_status), ("stale", "stale"))
        self.assertIsNone(st.effective_remaining)                    # stale is NOT treated as 46% or unlimited
        self.assertFalse(st.blocking)

    def test_configurable_freshness_per_source(self):
        self.antigravity(50, 50)
        self.clock.advance(seconds=121)                              # live cache window is 120s
        self.assertEqual(self.q.evaluate_group("antigravity_gemini").freshness_status, "stale")
        self.snap("claude_pro", "session", 40)
        self.clock.advance(minutes=61)                               # manual Claude freshness is 60 min
        self.assertEqual(self.q.evaluate_group("claude_pro").windows[0].freshness_status, "stale")

    def test_unknown_reset_time_and_timezone_only_dates_stored(self):
        self.operator_snapshot()
        row = [r for r in self.q.history(quota_group="cursor_other_models")][0]
        self.assertEqual(row["reset_date"], "2026-12-18")
        self.assertIsNone(row["reset_at"])                          # no fabricated UTC timestamp
        self.assertIsNone(row["reset_timezone"])

    def test_derived_reset_date_from_calendar_schedule(self):
        self.snap("cursor_first_party", "monthly", 46)               # no reset_date supplied
        w = self.q.evaluate_group("cursor_first_party").windows[0]
        self.assertEqual(w.reset_date, "2026-12-18")
        self.assertEqual(w.reset_date_source, "derived from calendar schedule")

    def test_reset_never_restores_quota_exhaustion_persists(self):
        self.operator_snapshot()
        self.clock.set("2026-12-20T00:00:00Z")                       # reset date passed, no new snapshot
        st = self.q.evaluate_group("cursor_other_models")
        self.assertTrue(st.blocking)
        self.assertTrue(st.refresh_required)
        self.assertEqual(st.windows[0].reset_status, PASSED)
        self.assertTrue(any("fresh snapshot" in r for r in st.reasons))

    def test_non_exhausted_snapshot_becomes_unusable_after_reset(self):
        self.snap("cursor_first_party", "monthly", 46, reset_date="2026-12-18")
        self.clock.set("2026-12-18T12:00:00Z")                       # inside the unknown-timezone window
        st = self.q.evaluate_group("cursor_first_party")
        self.assertEqual(st.availability_status, "stale")
        self.assertIsNone(st.effective_remaining)
        self.assertTrue(st.refresh_required)

    def test_exhaustion_latch_released_only_by_fresh_snapshot_after_it(self):
        self.operator_snapshot()
        self.clock.set("2026-12-19T00:00:00Z")
        # An older observation cannot release the latch.
        self.snap("cursor_other_models", "monthly", 80, observed_at="2026-12-09T16:00:00Z")
        self.assertTrue(self.q.evaluate_group("cursor_other_models").blocking)
        self.snap("cursor_other_models", "monthly", 80)               # fresh, after the reset
        st = self.q.evaluate_group("cursor_other_models")
        self.assertFalse(st.blocking)
        self.assertAlmostEqual(st.effective_remaining, 0.8)

    def test_clear_does_not_release_exhaustion(self):
        self.operator_snapshot()
        res = self.q.clear("cursor_other_models")
        self.assertIn("cursor_other_models/monthly", res["exhaustion_latches_retained"])
        st = self.q.evaluate_group("cursor_other_models")
        self.assertTrue(st.blocking)                                 # cleared values are unknown, latch stays
        self.assertEqual(self.q.evaluate_group("cursor_first_party").availability_status, "available")

    def test_clear_makes_non_exhausted_values_unknown_and_keeps_history(self):
        self.snap("cursor_first_party", "monthly", 46)
        self.q.clear("cursor_first_party", "monthly")
        self.assertEqual(self.q.evaluate_group("cursor_first_party").availability_status, "unknown")
        kinds = [r["record_kind"] for r in self.q.history(quota_group="cursor_first_party")]
        self.assertEqual(kinds, ["cleared", "snapshot"])

    def test_history_filters(self):
        self.operator_snapshot()
        self.assertEqual(len(self.q.history(quota_group="cursor_grok_bot")), 1)
        self.assertEqual(len(self.q.history(provider="cursor")), 3)
        self.assertEqual(len(self.q.history(provider="antigravity")), 0)

    def test_live_refresh_records_shared_windows_and_honours_cache(self):
        calls = []
        usage = {"supported": True, "available": True, "groups": [{"name": "Gemini Models", "buckets": [
            {"id": "w", "window": "weekly", "remaining_fraction": 0.8, "reset_time": "2026-12-16T13:44:42Z"},
            {"id": "h", "window": "5h", "remaining_fraction": 0.08, "reset_time": "2026-12-09T18:44:42Z"}]}]}
        self.q.fetchers["antigravity"] = lambda: calls.append(1) or usage
        r = self.q.refresh_live("antigravity")
        self.assertTrue(r["refreshed"])
        self.assertEqual({x["window"] for x in r["recorded"]}, {"weekly", "five_hour"})
        st = self.q.evaluate_group("antigravity_gemini")
        self.assertEqual((st.effective_window, round(st.effective_remaining, 2)), ("five_hour", 0.08))
        self.assertEqual(st.windows[0].source_kind, "live")
        self.assertFalse(self.q.refresh_live("antigravity")["refreshed"])       # within 120s: cached
        self.assertEqual(len(calls), 1)
        self.clock.advance(seconds=130)
        self.assertTrue(self.q.refresh_live("antigravity")["refreshed"])
        self.assertEqual(len(calls), 2)

    def test_failed_live_refresh_degrades_to_stale_not_unlimited(self):
        self.antigravity(50, 50)
        self.q.fetchers["antigravity"] = lambda: {"supported": True, "available": False, "error": "boom"}
        self.clock.advance(seconds=200)
        r = self.q.refresh_live("antigravity")
        self.assertFalse(r["refreshed"])
        st = self.q.evaluate_group("antigravity_gemini")
        self.assertEqual(st.availability_status, "stale")
        self.assertIsNone(st.effective_remaining)

    def test_live_refresh_unsupported_for_cursor_and_claude(self):
        for p in ("cursor", "claude_code"):
            self.assertFalse(self.q.refresh_live(p)["supported"])

    def test_effort_variants_share_one_group_allowance(self):
        by_model = {m.model_id: m.quota_group_ids for m in self.router.registry.models if m.provider == "antigravity"}
        self.assertEqual(set(map(tuple, by_model.values())), {("antigravity_gemini",)})

    def test_overage_confirmation_and_trial_tracking(self):
        self.assertFalse(self.q.overage_confirmed("cursor"))
        self.q.set_fact("overage_protection:cursor", "confirmed", "operator: dashboard checked")
        self.assertTrue(self.q.overage_confirmed("cursor"))
        self.q.set_fact("trial_expiry:antigravity", "2026-12-20", "operator")
        t = self.q.trial_status("antigravity")
        self.assertEqual((t["expired"], t["days_remaining"]), (False, 11))
        self.clock.set("2026-12-20T01:00:00Z")
        self.assertTrue(self.q.trial_status("antigravity")["expired"])

    def test_quota_config_validation(self):
        raw = json.loads(QUOTA_CONFIG.read_text(encoding="utf-8"))
        bad = json.loads(json.dumps(raw))
        bad["unknown_quota"]["require_overage_protection_confirmation"] = False
        with self.assertRaises(ConfigError):
            parse_quota_config(bad)
        bad = json.loads(json.dumps(raw))
        bad["thresholds"]["shift_above"] = 0.8
        with self.assertRaises(ConfigError):
            parse_quota_config(bad)
        bad = json.loads(json.dumps(raw))
        bad["groups"]["cursor_first_party"]["reset"] = {"type": "monthly_day", "day": 40}
        with self.assertRaises(ConfigError):
            parse_quota_config(bad)

    def test_no_snapshot_values_in_version_controlled_config(self):
        text = QUOTA_CONFIG.read_text(encoding="utf-8")
        for forbidden in ("used_percentage", "remaining_percentage", "2026-12-10", '"46"', "54"):
            self.assertNotIn(forbidden, text.replace("0.70", "").replace("0.40", ""))


if __name__ == "__main__":
    unittest.main()
