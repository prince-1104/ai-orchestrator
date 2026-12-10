"""Phase 4F.5.3: the worker's answer reaches the MCP caller, and a missing answer is never a success.
Fake providers only; no quota used."""

from __future__ import annotations

import json
import unittest

from orchestrator.providers import TaskRequest

from tests.helpers import TempDirTestCase
from tests.mcp_fixtures import McpCase

PROVIDERS = ("cursor", "antigravity")
MISSING = ("empty_answer", "blank_answer", "no_answer_field", "null_answer")


class ParserTests(TempDirTestCase):
    def run_one(self, provider, scenario, mode="analysis"):
        adapter = self.adapter(provider, scenario)
        return adapter.execute(TaskRequest(prompt="Reply.", workspace=str(self.workspace()), mode=mode))

    def test_missing_answers_are_classified(self):
        for provider in PROVIDERS:
            for scenario in MISSING:
                with self.subTest(provider=provider, scenario=scenario):
                    r = self.run_one(provider, scenario)
                    self.assertEqual((r.status, r.error_category, r.exit_code), ("error", "missing_output", 0))
                    self.assertIsNone(r.response_text)

    def test_wrong_type_is_malformed(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                self.assertEqual(self.run_one(provider, "wrong_type_answer").error_category, "malformed_output")

    def test_non_success_status_is_not_success(self):
        r = self.run_one("antigravity", "canceled")
        self.assertEqual(r.status, "error")
        self.assertIsNone(r.response_text)

    def test_final_envelope_after_events_is_read_and_a_trailing_event_fails_closed(self):
        self.assertEqual(self.run_one("antigravity", "events_then_envelope").response_text, "FINAL-ANSWER")
        r = self.run_one("antigravity", "envelope_then_event")
        self.assertEqual((r.status, r.error_category), ("error", "malformed_output"))

    def test_diagnostic_is_redacted_and_never_logged(self):
        r = self.run_one("antigravity", "empty_answer")
        self.assertIn("read_file was denied", r.diagnostic)
        self.assertNotIn("sk-ant", r.diagnostic)
        self.assertNotIn("diagnostic", r.to_dict())


class DeliveryTests(McpCase):
    def run_live(self, provider, scenario="success", providers=None):
        self.mcp({provider: scenario}, session={"providers": list(providers or [provider])})
        self.job = self.mtask(preferred_provider=provider)
        self.decision = self.route(self.job)
        return self.svc.delegate_task(self.job, "req-000001", self.decision, dry_run=False)

    def persisted(self) -> bytes:
        """Everything the harness wrote under its state and log directories."""
        roots = (self.config.state_dir, self.config.log_path.parent)
        return b"".join(p.read_bytes() for root in roots for p in root.rglob("*") if p.is_file())

    def test_valid_answer_reaches_the_caller(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                out = self.run_live(provider, "events_then_envelope")
                self.assertTrue(out["ok"], out)
                self.assertEqual(out["worker_output"]["content"], "FINAL-ANSWER")
                self.assertEqual(out["worker_output"]["trust"], "untrusted_worker_output")
                self.assertFalse(out["worker_output"]["truncated"])
                self.assertEqual(out["attempts"][0]["provider"], provider)
                self.assertTrue(out["attempts"][0]["model"])
                self.assertFalse(out["attempts"][0]["output_truncated"])
                self.assertNotIn("provider_notice", out)
                self.tearDown(), self.setUp()          # fresh state per provider

    def test_immediate_delivery_without_persistence(self):
        out = self.run_live("antigravity", "events_then_envelope")
        self.assertIn("FINAL-ANSWER", out["worker_output"]["content"])
        status = self.svc.get_task_status("t-1")
        self.assertFalse(status["delegation"]["response_retained"])
        self.assertNotIn("FINAL-ANSWER", json.dumps(status))
        self.assertNotIn(b"FINAL-ANSWER", self.persisted())

    def test_missing_answer_fails_and_is_never_replayed(self):
        for provider in PROVIDERS:
            with self.subTest(provider=provider):
                out = self.run_live(provider, "empty_answer", providers=PROVIDERS)
                self.assertFalse(out["ok"])
                self.assertEqual((out["status"], out["failure_kind"]), ("FAILED", "MISSING_OUTPUT"))
                self.assertIsNone(out["worker_output"])
                self.assertEqual((out["attempt_count"], out["fallback_used"]), (1, False))
                self.assertIn("not replayed", out["stop_reason"])
                self.assertIn("read_file was denied", out["provider_notice"]["content"])
                self.assertNotIn("sk-ant", json.dumps(out))
                self.assertNotIn(b"read_file was denied", self.persisted())
                again = self.svc.delegate_task(self.job, "req-000001", self.decision, dry_run=False)
                self.assertTrue(again["idempotent_replay"])
                self.assertFalse(again["ok"])
                other = self.svc.delegate_task(self.job, "req-000002", self.decision, dry_run=False)
                self.assertEqual(other["error"]["code"], "task_already_delegated")
                self.assertEqual(self.inference_calls(), 1)
                self.tearDown(), self.setUp()          # fresh state per provider

    def test_duplicate_of_a_successful_request_runs_inference_once(self):
        self.run_live("antigravity")
        again = self.svc.delegate_task(self.job, "req-000001", self.decision, dry_run=False)
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(self.inference_calls(), 1)

    def test_malformed_output(self):
        out = self.run_live("antigravity", "malformed")
        self.assertFalse(out["ok"])
        self.assertEqual(out["failure_kind"], "AMBIGUOUS_EXECUTION")
        self.assertIsNone(out["worker_output"])

    def test_long_answer_is_truncated_explicitly(self):
        wo = self.run_live("antigravity", "long_text")["worker_output"]
        limit = self.settings.limit("max_result_chars")
        self.assertEqual((wo["truncated"], len(wo["content"]), wo["total_chars"]), (True, limit, 20000))

    def test_oversized_process_output_is_flagged(self):
        out = self.run_live("antigravity", "big_output")
        self.assertFalse(out["ok"])
        self.assertTrue(out["attempts"][0]["output_truncated"])

    def test_credentials_are_redacted(self):
        out = self.run_live("antigravity", "leak")
        self.assertTrue(out["worker_output"]["content"])
        self.assertNotIn("sk-ant", json.dumps(out))
        self.assertNotIn("person@example.com", json.dumps(out))

    def test_token_and_latency_accounting(self):
        for scenario in ("success", "empty_answer"):
            with self.subTest(scenario=scenario):
                out = self.run_live("antigravity", scenario)
                a = out["attempts"][0]
                self.assertEqual((a["input_tokens"], a["output_tokens"]), (120, 7))
                self.assertGreater(a["duration_s"], 0)
                u = self.svc.get_usage_summary("antigravity")["calls_per_provider"]["antigravity"]
                self.assertEqual((u["input_tokens_reported"], u["output_tokens_reported"]), (120, 7))
                self.assertAlmostEqual(u["average_duration_s"], a["duration_s"], places=2)
                self.tearDown(), self.setUp()          # fresh state per scenario


class PromptTests(unittest.TestCase):
    """Live canary 4f5: agy read the files, tried `pytest`, was soft-denied, and ended the turn with an empty
    answer. Worker prompts must say commands are unavailable and ask for a final answer."""

    def test_analysis_prompt_forbids_commands_and_requires_an_answer(self):
        from orchestrator.coordinator import Coordinator
        from orchestrator.routing.schema import TaskSpec
        p = Coordinator.default_prompt(TaskSpec("t1", "Find the bug.", "debugging", "simple", "low", "C:/w",
                                                relevant_files=("a.py",)))
        self.assertIn("shell commands (including running tests) are not available", p)
        self.assertIn("finish with your complete answer", p)

    def test_write_envelope_forbids_commands(self):
        from orchestrator.engineering.service import build_envelope
        from orchestrator.engineering.tasks import Subtask
        env = build_envelope(Subtask("p", "s1", "Fix it.", "backend", "simple", "low", allowed_paths=("src/",)),
                             ("secrets/",), 4000)
        self.assertIn("Do not run shell commands or tests", env)


if __name__ == "__main__":
    unittest.main()
