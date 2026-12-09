"""Coordinator: dry-run, bounded execution, analysis-only fallback, telemetry, task state, recovery."""

from __future__ import annotations

import json
import unittest

from orchestrator.coordinator import BLOCKED, FAILED, REQUIRES_REVIEW, SUCCESS
from orchestrator.providers import get_adapter
from orchestrator.usage import usage_summary

from tests.p4c_fixtures import P4CCase


class CoordinatorBase(P4CCase):
    def ready(self, scenarios=None, **kw):
        coord = self.build(scenarios, **kw)
        # cursor first-party 46%, Antigravity verified high; the task prefers cursor so fallback is observable
        self.operator_snapshot()
        self.antigravity(80, 80)
        return coord

    def attempts(self):
        with self.rt.db.read() as c:
            return [dict(r) for r in c.execute("SELECT * FROM attempts ORDER BY started_at, attempt_number")]


class DryRunTests(CoordinatorBase):
    def test_dry_run_never_invokes_inference_or_consumes_budget(self):
        coord = self.ready()
        out = coord.dry_run(self.task(preferred_provider="cursor"), refresh=False)
        self.assertTrue(out["dry_run"])
        self.assertFalse(out["inference_invoked"])
        self.assertEqual(self.inference_calls(), 0)
        with self.rt.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM task_states").fetchone()[0], 0)
        self.assertEqual(out["selected"], {"provider": "cursor", "model": "composer-2.5"})
        self.assertEqual(out["required_quota_groups"], ["cursor_first_party"])
        self.assertEqual(out["quota_evidence"]["assessment"]["effective_remaining_percentage"], 46.0)
        self.assertTrue(out["quota_evidence"]["snapshot_refs"])
        self.assertTrue(out["ordered_fallback_candidates"])
        self.assertTrue(any(r["model"] == "gpt-5.3-codex" for r in out["rejected_candidates"]))
        self.assertEqual(out["local_budgets"]["cursor"]["calls_last_hour"], 0)
        self.assertEqual(out["local_budgets"]["cursor"]["max_calls_per_hour"], 6)
        self.assertIn("cursor", out["billing_checks"])

    def test_dry_run_reports_blockers(self):
        coord = self.build()
        out = coord.dry_run(self.task(execution_mode="edit"), refresh=False)
        self.assertIn(out["decision_status"], ("BLOCKED", "APPROVAL_REQUIRED"))
        self.assertTrue(out["blockers"])
        out = coord.dry_run(self.task(), refresh=False)          # no quota evidence anywhere
        self.assertEqual(out["decision_status"], "NO_ELIGIBLE_PROVIDER")
        self.assertEqual(self.inference_calls(), 0)

    def test_discovery_and_usage_queries_do_not_count_as_inference_calls(self):
        coord = self.ready()
        coord.dry_run(self.task(), refresh=True)                  # runs `agy usage` (a read-only query)
        self.assertEqual(self.inference_calls(), 0)
        with self.rt.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)


class ExecutionTests(CoordinatorBase):
    def test_successful_execution_records_one_attempt_and_task_state(self):
        coord = self.ready()
        ws = str(self.workspace())
        out = coord.execute(self.task(workspace=ws, preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], SUCCESS)
        self.assertEqual(out["attempt_count"], 1)
        self.assertFalse(out["fallback_used"])
        self.assertIn("ORCH-TEST1234", out["response"])
        a = self.attempts()[0]
        self.assertEqual((a["provider"], a["requested_model"], a["status"], a["final"]),
                         ("cursor", "composer-2.5", "success", 1))
        self.assertEqual(a["quota_groups"], "cursor_first_party")
        self.assertTrue(a["quota_snapshot_refs"])
        self.assertEqual(self.inference_calls(), 1)
        st = self.rt.tasks.get("t-1")
        self.assertEqual((st["final_status"], st["current_stage"]), ("SUCCESS", "completed"))
        self.assertIn("quota_checked", st["completed_stages"])
        self.assertEqual(len(st["attempts"]), 1)

    def test_telemetry_is_accurate_and_never_fabricated(self):
        coord = self.ready()
        coord.execute(self.task(preferred_provider="antigravity", task_id="tel-1"), refresh=False)
        rows = [r for r in self.read_log() if r.get("kind") == "attempt"]
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["logical_task_id"], r["provider"], r["attempt_number"], r["status"]),
                         ("tel-1", "antigravity", 1, "success"))
        self.assertEqual((r["input_tokens"], r["output_tokens"]), (120, 7))      # as reported by the fake agy
        self.assertEqual(r["actual_model"], "unknown")                             # not reported -> never invented
        self.assertEqual(r["quota_groups"], ["antigravity_gemini"])
        self.assertTrue(r["requested_effort"])
        self.assertNotEqual(r["attempt_id"], r["logical_task_id"])
        text = json.dumps(r)
        self.assertNotIn("Summarise the module layout", text)                      # no prompt text in logs
        # cursor fake reports no tokens: they stay "unknown", never zero or estimated
        coord.execute(self.task(preferred_provider="cursor", task_id="tel-2"), refresh=False)
        r2 = [x for x in self.read_log() if x.get("logical_task_id") == "tel-2"][0]
        self.assertEqual((r2["input_tokens"], r2["output_tokens"]), ("unknown", "unknown"))

    def test_task_state_holds_no_prompt_credentials_or_output(self):
        coord = self.ready()
        key = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE1234567890"
        t = self.task(objective=f"Check config using {key}", acceptance_criteria=[f"token {key} not leaked"],
                      preferred_provider="cursor")
        coord.execute(t, refresh=False)
        raw = json.dumps(self.rt.tasks.get("t-1"))
        self.assertNotIn("FAKEFAKE", raw)
        self.assertNotIn("ORCH-TEST1234", raw)                                     # provider output not stored
        self.assertTrue(self.rt.tasks.get("t-1")["handoff"]["resumable"] is False)
        self.assertFalse(self.rt.tasks.get("t-1")["handoff"]["automatic_orchestrator_transfer"])

    def test_scenario_f_recoverable_failure_tries_one_alternative(self):
        coord = self.ready({"cursor": "transient"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], SUCCESS)
        self.assertEqual(out["attempt_count"], 2)
        self.assertTrue(out["fallback_used"])
        first, second = out["attempts"]
        self.assertEqual((first["provider"], first["failure_kind"]), ("cursor", "TRANSIENT_NETWORK_FAILURE"))
        self.assertEqual(second["provider"], "antigravity")
        self.assertIn("TRANSIENT_NETWORK_FAILURE", second["fallback_reason"])
        rows = self.attempts()
        self.assertEqual([r["attempt_number"] for r in rows], [1, 2])
        self.assertEqual(self.inference_calls("cursor"), 1)
        self.assertEqual(self.inference_calls("antigravity"), 1)

    def test_attempt_limit_two_total_provider_attempts(self):
        coord = self.ready({"cursor": "transient", "antigravity": "transient"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], FAILED)
        self.assertEqual(out["attempt_count"], 2)
        self.assertEqual(self.inference_calls(), 2)
        self.assertIn("limit", out["stop_reason"])

    def test_scenario_g_modified_workspace_stops_without_fallback(self):
        coord = self.ready({"cursor": "write_file"})
        ws = self.workspace()
        out = coord.execute(self.task(workspace=str(ws), preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], REQUIRES_REVIEW)
        self.assertEqual(out["attempt_count"], 1)
        self.assertEqual(out["failure_kind"], "WORKSPACE_MODIFIED")
        self.assertEqual(self.inference_calls("antigravity"), 0)
        self.assertTrue((ws / "injected.txt").exists())                           # nothing was cleaned up or replayed
        st = self.rt.tasks.get("t-1")
        self.assertEqual(st["final_status"], "REQUIRES_REVIEW")
        self.assertFalse(st["handoff"]["resumable"])

    def test_scenario_g_ambiguous_execution_is_never_replayed(self):
        coord = self.ready({"cursor": "malformed"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], REQUIRES_REVIEW)
        self.assertEqual(out["failure_kind"], "AMBIGUOUS_EXECUTION")
        self.assertEqual(self.inference_calls(), 1)

    def test_permission_denied_stops_without_fallback(self):
        coord = self.ready({"cursor": "permission"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual(out["final_status"], FAILED)
        self.assertEqual(out["failure_kind"], "PERMISSION_DENIED")
        self.assertEqual(self.inference_calls(), 1)

    def test_auth_failure_blocks_provider_and_is_not_auto_fallback(self):
        coord = self.ready({"cursor": "auth_fail"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        # billing verification fails at planning for an unauthenticated provider: it is skipped, not replayed
        self.assertEqual(self.inference_calls("cursor"), 0)
        self.assertIn(out["final_status"], (SUCCESS, FAILED, BLOCKED, "NO_ELIGIBLE_PROVIDER"))
        self.assertTrue(any(r["provider"] == "cursor" for r in out["rejected_candidates"]))

    def test_billing_ambiguity_fails_closed_without_fallback(self):
        coord = self.ready({"cursor": "free_tier"})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual(self.inference_calls("cursor"), 0)
        self.assertTrue(any(r["provider"] == "cursor" and r["reasons"][0]["code"] == "billing_not_verified"
                            for r in out["rejected_candidates"]))

    def test_other_models_failure_does_not_disable_first_party_models(self):
        # (the fake cursor fails EVERY model with quota, so fallback is disabled to attempt only the named one)
        coord = self.build({"cursor": "quota"}, fallback={
            "enabled": False, "execution_modes": ["analysis"], "recoverable_failures": ["QUOTA_EXHAUSTED"],
            "require_unchanged_workspace": True})
        self.snap("cursor_first_party", "monthly", 60, reset_date="2026-12-18")
        self.snap("cursor_other_models", "monthly", 50, reset_date="2026-12-18")
        out = coord.execute(self.task(preferred_model="gpt-5.3-codex", task_id="q-1"), refresh=False)
        self.assertEqual(out["attempts"][0]["requested_model"], "gpt-5.3-codex")
        self.assertEqual(out["attempts"][0]["failure_kind"], "QUOTA_EXHAUSTED")
        self.assertTrue(self.rt.quota.evaluate_group("cursor_other_models").blocking)
        self.assertFalse(self.rt.quota.evaluate_group("cursor_first_party").blocking)
        blocks = {b["scope"] for b in self.rt.circuits.check("cursor", "composer-2.5", ["cursor_first_party"])}
        self.assertEqual(blocks, set())                                            # Composer still routable
        d = self.router.route(self.task(task_id="q-2"))
        self.assertTrue(any(c["model"] == "composer-2.5" for c in d.ordered_candidates))
        self.assertTrue(all(c["model"] != "gpt-5.3-codex" for c in d.ordered_candidates))

    def test_exhausted_group_is_not_retried_on_fallback(self):
        coord = self.build({"cursor": "quota"})
        self.snap("cursor_first_party", "monthly", 60, reset_date="2026-12-18")
        self.antigravity(80, 80)
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)   # composer fails: quota
        self.assertEqual(out["attempts"][0]["failure_kind"], "QUOTA_EXHAUSTED")
        # grok shares cursor_first_party with composer: it must NOT be tried; antigravity is
        self.assertEqual([a["provider"] for a in out["attempts"]], ["cursor", "antigravity"])
        self.assertEqual(out["final_status"], SUCCESS)

    def test_fallback_disabled_by_config_after_first_failure(self):
        coord = self.ready({"cursor": "transient"}, fallback={
            "enabled": False, "execution_modes": ["analysis"], "recoverable_failures": ["TRANSIENT_NETWORK_FAILURE"],
            "require_unchanged_workspace": True})
        out = coord.execute(self.task(preferred_provider="cursor"), refresh=False)
        self.assertEqual((out["final_status"], out["attempt_count"]), (FAILED, 1))

    def test_edit_mode_is_never_executed(self):
        coord = self.ready()
        out = coord.execute(self.task(execution_mode="edit"), approved=True, refresh=False)
        self.assertEqual(out["final_status"], BLOCKED)
        self.assertEqual(self.inference_calls(), 0)

    def test_approval_required_tasks_do_not_run_without_approval(self):
        coord = self.ready()
        out = coord.execute(self.task(risk_level="critical", task_type="architecture", complexity="complex"),
                            refresh=False)
        self.assertIn(out["final_status"], ("APPROVAL_REQUIRED", "NO_ELIGIBLE_PROVIDER"))
        self.assertEqual(self.inference_calls(), 0)

    def test_scenario_h_no_eligible_model_for_security_critical_task(self):
        coord = self.ready()
        out = coord.execute(self.task(task_type="security_review", complexity="complex", risk_level="critical"),
                            refresh=False)
        self.assertIn(out["final_status"], ("NO_ELIGIBLE_PROVIDER", "APPROVAL_REQUIRED"))
        self.assertEqual(self.inference_calls(), 0)

    def test_local_budget_blocks_execution_before_any_provider_call(self):
        coord = self.ready(budgets={"max_calls_per_provider_per_hour": 1, "max_calls_per_provider_per_day": 1})
        coord.execute(self.task(preferred_provider="cursor", task_id="b1"), refresh=False)
        self.assertEqual(self.inference_calls("cursor"), 1)
        out = coord.execute(self.task(preferred_provider="cursor", task_id="b2"), refresh=False)
        self.assertEqual(self.inference_calls("cursor"), 1)                        # budget stopped it
        self.assertTrue(out["final_status"] in (SUCCESS, BLOCKED, "NO_ELIGIBLE_PROVIDER"))

    def test_claude_headless_execution_remains_disabled(self):
        coord = self.ready()
        res = get_adapter("claude_code", self.config).execute(
            __import__("orchestrator.providers", fromlist=["TaskRequest"]).TaskRequest(
                prompt="hello", workspace=str(self.workspace())))
        self.assertEqual(res.status, "refused")
        self.assertEqual(res.error_category, "disabled")
        for task in (self.task(), self.task(preferred_provider="claude_code")):
            plan = coord.plan(task, refresh=False)
            self.assertTrue(all(c.provider != "claude_code" for c in plan.candidates))
        self.assertEqual(self.inference_calls("claude_code"), 0)


class RecoveryAndSummaryTests(CoordinatorBase):
    def test_crash_recovery_flags_interrupted_task_and_never_replays(self):
        coord = self.ready()
        self.rt.tasks.create("crashed-1", "analyse", [], "C:/ws")
        self.rt.tasks.advance("crashed-1", "executing")
        self.rt.budgets.reserve("crashed-1", "crashed-1-a1", "cursor", pid=None)
        self.rt.budgets.mark_running("crashed-1-a1")
        self.clock.advance(seconds=600)
        self.assertEqual(self.rt.tasks.interrupted(), ["crashed-1"])
        coord.execute(self.task(task_id="after-crash", preferred_provider="cursor"), refresh=False)
        st = self.rt.tasks.get("crashed-1")
        self.assertEqual((st["final_status"], st["current_stage"]), ("INTERRUPTED", "requires_review"))
        self.assertFalse(st["handoff"]["resumable"])
        self.assertEqual(self.inference_calls(), 1)                                # only the new task ran

    def test_usage_summary_reflects_attempts_budgets_and_blocks(self):
        coord = self.ready({"cursor": "transient"})
        coord.execute(self.task(preferred_provider="cursor"), refresh=False)       # cursor fail + antigravity ok
        s = usage_summary(self.rt)
        self.assertEqual(s["attempts_recorded"], 2)
        self.assertEqual(s["logical_tasks"], 1)
        self.assertEqual(s["fallback"]["frequency"], 1.0)
        self.assertEqual(s["calls_per_provider"]["cursor"]["failed"], 1)
        self.assertEqual(s["calls_per_provider"]["antigravity"]["successful"], 1)
        self.assertEqual(s["calls_per_provider"]["antigravity"]["input_tokens_reported"], 120)
        self.assertEqual(s["calls_per_provider"]["cursor"]["attempts_with_reported_tokens"], 0)
        self.assertEqual(s["local_budget_utilization"]["cursor"]["calls_last_hour"], 1)
        names = {q["quota_group"]: q for q in s["remaining_verified_quotas"]}
        self.assertEqual(names["cursor_first_party"]["remaining_percentage"], 46.0)
        self.assertEqual(names["cursor_grok_bot"]["capacity_use"], "monitoring only")
        self.assertTrue(any(g["quota_group"] == "cursor_other_models" for g in s["blocked"]["quota_groups"]))


if __name__ == "__main__":
    unittest.main()
