"""Persistent circuit breakers, local budgets, atomic reservations, concurrency and crash recovery."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

from orchestrator.budget import BudgetDenied, BudgetManager, BudgetSettings
from orchestrator.circuit import (CLOSED, GROUP, HALF_OPEN, MODEL, OPEN, PROVIDER, CircuitSettings, CircuitStore,
                                  ProbeUnavailable)
from orchestrator.failures import FailureKind
from orchestrator.state import StateDB

from tests.p4c_fixtures import P4CCase

ROOT = Path(__file__).resolve().parent.parent


class CircuitTests(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.c = self.rt.circuits

    def transient(self, n=1):
        for _ in range(n):
            self.c.record_failure(FailureKind.TRANSIENT_NETWORK_FAILURE, "cursor", "composer-2.5",
                                  ["cursor_first_party"], "ECONNRESET")

    def state(self, scope, sid):
        return next((r for r in self.c.status() if (r["scope_type"], r["scope_id"]) == (scope, sid)), None)

    def test_three_transient_failures_open_then_cooldown_half_open_then_close(self):
        self.transient(2)
        self.assertEqual(self.c.check("cursor", "composer-2.5", []), [])     # still CLOSED
        self.transient(1)
        self.assertEqual(self.state(PROVIDER, "cursor")["state"], OPEN)
        self.assertTrue(self.c.check("cursor", "composer-2.5", []))
        self.clock.advance(seconds=299)
        self.assertTrue(self.c.check("cursor", "composer-2.5", []))          # five-minute cooldown not over
        self.clock.advance(seconds=2)
        self.assertEqual(self.c.check("cursor", "composer-2.5", []), [])     # HALF_OPEN, probe slot free
        self.assertEqual(self.state(PROVIDER, "cursor")["state"], HALF_OPEN)
        held = self.c.acquire_probes("cursor", "composer-2.5", [], "probe-1")
        self.assertEqual(held, ["provider:cursor"])
        with self.assertRaises(ProbeUnavailable):                            # exactly one half-open probe
            self.c.acquire_probes("cursor", "composer-2.5", [], "probe-2")
        self.c.record_success("cursor", "composer-2.5", [])
        self.assertEqual(self.state(PROVIDER, "cursor")["state"], CLOSED)

    def test_failed_half_open_probe_reopens(self):
        self.transient(3)
        self.clock.advance(seconds=301)
        self.c.acquire_probes("cursor", None, [], "p")
        self.transient(1)
        self.assertEqual(self.state(PROVIDER, "cursor")["state"], OPEN)

    def test_failures_must_be_consecutive_and_inside_observation_window(self):
        self.transient(2)
        self.c.record_success("cursor", "composer-2.5", [])
        self.transient(2)
        self.assertEqual(self.c.check("cursor", None, []), [])
        self.clock.advance(seconds=901)                                      # observation window is 900s
        self.transient(1)
        self.assertEqual(self.c.check("cursor", None, []), [])

    def test_state_is_persistent_across_instances(self):
        self.transient(3)
        again = CircuitStore(StateDB(self.config.state_dir / "state.db"), self.clock)
        self.assertTrue(again.check("cursor", None, []))
        self.clock.advance(seconds=301)
        self.assertEqual(again.check("cursor", None, []), [])

    def test_quota_exhaustion_blocks_only_the_identified_group(self):
        self.c.record_failure(FailureKind.QUOTA_EXHAUSTED, "cursor", "gpt-5.3-codex", ["cursor_other_models"],
                              identified_groups=["cursor_other_models"])
        self.assertTrue(self.c.check("cursor", "gpt-5.3-codex", ["cursor_other_models"]))
        self.assertEqual(self.c.check("cursor", "composer-2.5", ["cursor_first_party"]), [])
        self.assertEqual(self.state(PROVIDER, "cursor"), None)               # provider stays closed

    def test_group_exhaustion_does_not_expire_with_cooldown(self):
        self.c.record_failure(FailureKind.QUOTA_EXHAUSTED, "cursor", "gpt-5.3-codex", ["cursor_other_models"],
                              identified_groups=["cursor_other_models"])
        self.clock.advance(days=3)
        self.assertTrue(self.c.check("cursor", "gpt-5.3-codex", ["cursor_other_models"]))
        self.assertTrue(self.rt.quota.evaluate_group("cursor_other_models").blocking)
        # only reliable new evidence releases it
        self.snap("cursor_other_models", "monthly", 70)
        self.assertEqual(self.c.check("cursor", "gpt-5.3-codex", ["cursor_other_models"]), [])

    def test_ambiguous_quota_scope_blocks_every_potentially_affected_group(self):
        self.c.record_failure(FailureKind.QUOTA_EXHAUSTED, "cursor", "auto",
                              ["cursor_first_party", "cursor_other_models"])
        for g in ("cursor_first_party", "cursor_other_models"):
            self.assertTrue(self.rt.quota.evaluate_group(g).blocking)
            self.assertTrue(self.rt.quota.evaluate_group(g).latch["scope_ambiguous"])
        self.assertEqual(self.c.check("cursor", "composer-2.5", []), [])     # model with no listed groups unaffected

    def test_auth_and_billing_failures_block_provider_until_reverified(self):
        for kind, blocker in ((FailureKind.AUTHENTICATION_FAILURE, "auth"), (FailureKind.BILLING_AMBIGUITY, "billing")):
            self.c.record_failure(kind, "cursor", "composer-2.5", [])
            self.assertEqual(self.state(PROVIDER, "cursor")["blocker"], blocker)
            self.clock.advance(days=1)
            self.assertTrue(self.c.check("cursor", None, []))                # cooldown never lifts it
            res = self.c.reset(PROVIDER, "cursor")
            self.assertFalse(res["reset"])
            self.assertTrue(self.c.check("cursor", None, []))
            self.assertTrue(self.c.reset(PROVIDER, "cursor", reverified=True)["reset"])
            self.assertEqual(self.c.check("cursor", None, []), [])

    def test_invalid_model_disables_only_that_model(self):
        self.c.record_failure(FailureKind.INVALID_MODEL, "cursor", "gpt-5.3-codex", ["cursor_other_models"])
        self.assertTrue(self.c.check("cursor", "gpt-5.3-codex", []))
        self.assertEqual(self.c.check("cursor", "composer-2.5", []), [])
        self.assertEqual(self.state(MODEL, "cursor:gpt-5.3-codex")["state"], OPEN)

    def test_permission_denied_and_ambiguous_do_not_change_breakers(self):
        for kind in (FailureKind.PERMISSION_DENIED, FailureKind.AMBIGUOUS_EXECUTION, FailureKind.WORKSPACE_MODIFIED):
            self.c.record_failure(kind, "cursor", "composer-2.5", [])
        self.assertEqual(self.c.status(), [])

    def test_manual_reset_cannot_override_exhausted_quota(self):
        self.operator_snapshot()
        self.c.record_failure(FailureKind.QUOTA_EXHAUSTED, "cursor", "gpt-5.3-codex", ["cursor_other_models"],
                              identified_groups=["cursor_other_models"])
        res = self.c.reset(GROUP, "cursor_other_models")
        self.assertFalse(res["reset"])
        self.assertEqual(res["retained"], "exhausted quota group")
        self.assertTrue(self.rt.quota.evaluate_group("cursor_other_models").blocking)

    def test_manual_reset_of_transient_breaker_does_not_touch_eligibility_or_quota(self):
        self.operator_snapshot()
        self.transient(3)
        self.assertTrue(self.c.reset(PROVIDER, "cursor")["reset"])
        self.assertTrue(self.rt.quota.evaluate_group("cursor_other_models").blocking)
        d = self.router.route(self.task(preferred_model="gpt-5.3-codex"))
        self.assertNotEqual(d.selected_model, "gpt-5.3-codex")

    def test_breaker_state_feeds_router(self):
        self.operator_snapshot()
        self.transient(3)
        d = self.router.route(self.task())
        self.assertNotEqual(d.selected_provider, "cursor")
        self.assertTrue(any("provider_state_blocked" in [x["code"] for x in r["reasons"]]
                            for r in d.rejected_candidates if r["provider"] == "cursor"))

    def test_injectable_clock_is_used(self):
        s = CircuitSettings(failure_threshold=1, transient_cooldown_s=10)
        c = CircuitStore(StateDB(self.tmp / "x.db"), self.clock, s)
        c.record_failure(FailureKind.TRANSIENT_NETWORK_FAILURE, "cursor", None, [])
        self.assertTrue(c.check("cursor", None, []))
        self.clock.advance(seconds=11)
        self.assertEqual(c.check("cursor", None, []), [])


class BudgetTests(P4CCase):
    def setUp(self):
        super().setUp()
        self.db = StateDB(self.tmp / "b.db")

    def mgr(self, **kw):
        return BudgetManager(self.db, self.clock, BudgetSettings(**kw))

    def test_defaults_match_the_specified_safety_budgets(self):
        s = BudgetSettings()
        self.assertEqual((s.max_concurrent_workers, s.max_attempts_per_task, s.max_calls_per_provider_per_hour,
                          s.max_calls_per_provider_per_day, s.max_attempt_seconds, s.max_task_seconds),
                         (1, 2, 6, 20, 300, 600))

    def test_hourly_and_daily_limits(self):
        m = self.mgr(max_calls_per_provider_per_hour=3, max_calls_per_provider_per_day=4)
        for i in range(3):
            r = m.reserve(f"t{i}", f"a{i}", "cursor")
            m.finish(r.attempt_id, 1.0)
        with self.assertRaises(BudgetDenied) as cm:
            m.reserve("t9", "a9", "cursor")
        self.assertEqual(cm.exception.code, "hourly_calls")
        m.reserve("t9", "a9", "antigravity")                          # budgets are per provider
        self.clock.advance(minutes=61)
        m.finish("a9", 1)
        r = m.reserve("t10", "a10", "cursor")
        m.finish(r.attempt_id, 1)
        with self.assertRaises(BudgetDenied) as cm:
            m.reserve("t11", "a11", "cursor")
        self.assertEqual(cm.exception.code, "daily_calls")
        self.clock.advance(hours=24)
        m.reserve("t12", "a12", "cursor")

    def test_concurrency_limit_one_worker(self):
        m = self.mgr()
        m.reserve("t1", "a1", "cursor")
        with self.assertRaises(BudgetDenied) as cm:
            m.reserve("t2", "a2", "antigravity")
        self.assertEqual(cm.exception.code, "concurrency")

    def test_task_attempt_and_duration_limits(self):
        m = self.mgr(max_attempt_seconds=300, max_task_seconds=400)
        r = m.reserve("t", "a1", "cursor")
        self.assertEqual(r.max_seconds, 300)
        m.finish("a1", 250)
        r = m.reserve("t", "a2", "antigravity")
        self.assertEqual(r.max_seconds, 150)                           # aggregate duration is capped
        m.finish("a2", 100)
        with self.assertRaises(BudgetDenied) as cm:
            m.reserve("t", "a3", "cursor")
        self.assertIn(cm.exception.code, ("task_attempts", "task_duration"))

    def test_unknown_quota_requests_use_a_stricter_budget(self):
        m = self.mgr(unknown_quota_calls_per_hour=1, unknown_quota_calls_per_day=5)
        r = m.reserve("t1", "a1", "cursor", unknown_quota=True)
        m.finish(r.attempt_id, 1)
        with self.assertRaises(BudgetDenied) as cm:
            m.reserve("t2", "a2", "cursor", unknown_quota=True)
        self.assertEqual(cm.exception.code, "unknown_quota_hourly")
        m.reserve("t2", "a2", "cursor")                                # known-quota call is not affected

    def test_released_reservation_does_not_count_but_finished_does(self):
        m = self.mgr(max_calls_per_provider_per_hour=1, max_calls_per_provider_per_day=1)
        m.reserve("t1", "a1", "cursor")
        m.release("a1")                                                # provider never started
        r = m.reserve("t2", "a2", "cursor")
        m.finish(r.attempt_id, 2)
        with self.assertRaises(BudgetDenied):
            m.reserve("t3", "a3", "cursor")

    def test_preview_is_read_only_and_discovery_never_counts(self):
        m = self.mgr()
        for _ in range(3):
            v = m.preview("cursor", "t1")
        self.assertEqual((v["calls_last_hour"], v["running_workers"]), (0, 0))
        self.assertEqual(self.db.connect().execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)

    def test_crash_recovery_expires_stale_reservation_but_keeps_counting_it(self):
        m = self.mgr(max_calls_per_provider_per_hour=1, max_calls_per_provider_per_day=2,
                     stale_reservation_grace_seconds=10)
        m.reserve("t1", "a1", "cursor", pid=None)
        m.mark_running("a1")
        self.clock.advance(seconds=311)                                # max_seconds 300 + grace 10 exceeded
        with self.assertRaises(BudgetDenied) as cm:                    # concurrency freed, but it still counts
            m.reserve("t2", "a2", "cursor")
        self.assertEqual(cm.exception.code, "hourly_calls")
        self.assertEqual([r["attempt_id"] for r in m.recover()], ["a1"])
        m.reserve("t2", "a2", "antigravity")

    def test_dead_process_reservation_is_detected_immediately(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        m = BudgetManager(self.db, self.clock, BudgetSettings(), host="h")
        m.reserve("t1", "a1", "cursor", pid=dead.pid)
        m.mark_running("a1")
        m.pid_alive = lambda pid: False
        m.recover()
        m.reserve("t2", "a2", "antigravity")                           # no longer blocked by concurrency

    def test_concurrent_processes_cannot_exceed_the_hourly_budget(self):
        path = str(self.tmp / "race.db")
        StateDB(path)
        code = (
            "import sys\n"
            "from orchestrator.budget import BudgetManager, BudgetSettings, BudgetDenied\n"
            "from orchestrator.state import StateDB\n"
            "m = BudgetManager(StateDB(sys.argv[1]), settings=BudgetSettings(max_concurrent_workers=50,"
            "max_calls_per_provider_per_hour=3, max_calls_per_provider_per_day=20))\n"
            "try:\n    m.reserve('task-'+sys.argv[2], 'att-'+sys.argv[2], 'cursor'); print('OK')\n"
            "except BudgetDenied as e:\n    print('DENIED', e.code)\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, path, str(i)], cwd=str(ROOT),
                                  stdout=subprocess.PIPE, text=True) for i in range(8)]
        outs = [p.communicate(timeout=120)[0].strip() for p in procs]
        self.assertEqual(outs.count("OK"), 3, outs)
        self.assertEqual(sum(o.startswith("DENIED hourly_calls") for o in outs), 5, outs)

    def test_concurrent_threads_single_worker(self):
        import threading

        m = self.mgr()
        results = []

        def go(i):
            try:
                m.reserve(f"t{i}", f"a{i}", "cursor")
                results.append("ok")
            except BudgetDenied as e:
                results.append(e.code)
        ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(results.count("ok"), 1)


if __name__ == "__main__":
    unittest.main()
