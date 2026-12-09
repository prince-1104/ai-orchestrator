"""Execution engine and adapter execute(): success, failures, timeouts, bounds."""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.errors import ConcurrencyLimitError
from orchestrator.execution import ExecutionLock, run_process
from orchestrator.providers import TaskRequest
from orchestrator.resolve import override_command
from tests.helpers import PYTHON, TempDirTestCase, pid_alive

PROMPT = "Read sample.txt and reply with the verification word."
NO_SETTINGS = mock.patch("orchestrator.providers.claude_code.claude_settings_conflicts", return_value=[])


class SuccessTests(TempDirTestCase):
    def test_success_each_external_provider(self):
        for provider in ("cursor", "antigravity"):
            with self.subTest(provider=provider):
                record = str(self.tmp / f"{provider}.rec")
                a = self.adapter(provider, record=record)
                r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
                self.assertEqual(r.status, "success", r.to_dict())
                self.assertEqual(r.response_text, "ORCH-TEST1234")
                self.assertEqual(r.error_category, "none")
                self.assertTrue(r.task_id.startswith("task-"))
                self.assertGreater(r.duration_s, 0)
                argv = json.loads(Path(record).read_text(encoding="utf-8"))["argv"]
                self.assertIn("--print", argv)
                self.assertIn("json", argv)
                if provider == "cursor":
                    self.assertEqual(argv[argv.index("--mode") + 1], "ask")
                    self.assertIn("--trust", argv)  # disposable workspace only
                else:
                    self.assertEqual(argv[argv.index("--mode") + 1], "plan")
                    self.assertEqual(argv[argv.index("--print") + 1], PROMPT)
                for forbidden in ("--force", "--yolo", "--dangerously-skip-permissions", "--api-key"):
                    self.assertNotIn(forbidden, argv)

    def test_tokens_reported_vs_unknown(self):
        r = self.adapter("antigravity").execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual((r.input_tokens, r.output_tokens), (120, 7))
        r = self.adapter("cursor").execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertIsNone(r.input_tokens)
        d = r.to_dict()
        self.assertEqual(d["input_tokens"], "unknown")
        self.assertEqual(d["actual_model"], "unknown")

    def test_cursor_no_trust_for_non_disposable_workspace(self):
        record = str(self.tmp / "c.rec")
        ws = self.workspace()
        (ws / ".orchestrator-disposable").unlink()
        self.adapter("cursor", record=record).execute(TaskRequest(prompt=PROMPT, workspace=str(ws)))
        argv = json.loads(Path(record).read_text(encoding="utf-8"))["argv"]
        self.assertNotIn("--trust", argv)

    def test_claude_headless_when_enabled_uses_stdin_and_plan(self):
        record = str(self.tmp / "claude.rec")
        with NO_SETTINGS:
            a = self.adapter("claude_code", record=record, provider_extra={"headless_execution_enabled": True})
            r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual(r.status, "success", r.to_dict())
        self.assertEqual(r.actual_model, "claude-sonnet-x")
        rec = json.loads(Path(record).read_text(encoding="utf-8"))
        self.assertEqual(rec["stdin"], PROMPT)
        self.assertNotIn(PROMPT, rec["argv"])
        self.assertEqual(rec["argv"][rec["argv"].index("--permission-mode") + 1], "plan")


class FailureTests(TempDirTestCase):
    def run_scenario(self, provider, scenario, **req):
        a = self.adapter(provider, scenario)
        return a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace()), **req))

    def test_invalid_model_not_in_config(self):
        r = self.run_scenario("cursor", "success", model="gpt-imaginary-9")
        self.assertEqual((r.status, r.error_category), ("refused", "invalid_model"))

    def test_invalid_model_configured_but_not_offered(self):
        a = self.adapter("cursor", provider_extra={"verified_models": ["auto", "ghost-model"]})
        r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace()), model="ghost-model"))
        self.assertEqual(r.error_category, "invalid_model")

    def test_invalid_model_reported_by_provider(self):
        r = self.run_scenario("cursor", "invalid_model")
        self.assertEqual((r.status, r.error_category), ("error", "invalid_model"))

    def test_auth_failure_at_execution(self):
        r = self.run_scenario("antigravity", "success")
        self.assertEqual(r.status, "success")
        # cursor: status says unauthenticated -> refused before execution
        r = self.run_scenario("cursor", "auth_fail")
        self.assertEqual((r.status, r.error_category), ("refused", "auth_failure"))

    def test_auth_failure_from_provider_output(self):
        a = self.adapter("cursor", "auth_fail")
        a._health = {"billing": {"verdict": "subscription"}}  # simulate expiry between check and run
        r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual((r.status, r.error_category), ("error", "auth_failure"))

    def test_quota_exhaustion_from_provider_output(self):
        r = self.run_scenario("cursor", "quota")
        self.assertEqual((r.status, r.error_category), ("error", "quota_exhausted"))

    def test_quota_exhaustion_preflight(self):
        r = self.run_scenario("antigravity", "quota")
        self.assertEqual((r.status, r.error_category), ("refused", "quota_exhausted"))

    def test_quota_in_json_status(self):
        r = self.run_scenario("antigravity", "status_error")
        self.assertEqual((r.status, r.error_category), ("error", "quota_exhausted"))

    def test_malformed_output(self):
        for provider in ("cursor", "antigravity"):
            with self.subTest(provider=provider):
                r = self.run_scenario(provider, "malformed")
                self.assertEqual((r.status, r.error_category), ("error", "malformed_output"))
                self.assertIsNone(r.response_text)

    def test_oversized_output_is_bounded(self):
        a = self.adapter("cursor", "big_output")
        a.config.execution["max_output_bytes"] = 100_000
        r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertTrue(r.output_truncated)
        self.assertGreater(r.output_bytes, 5_000_000)
        self.assertEqual(r.error_category, "malformed_output")

    def test_workspace_modification_is_visible(self):
        from orchestrator.workspace import DisposableWorkspace

        a = self.adapter("cursor", "write_file")
        with DisposableWorkspace(self.tmp / "dws") as ws:
            a.execute(TaskRequest(prompt=PROMPT, workspace=str(ws.path)))
            self.assertEqual(ws.changes()["added"], ["injected.txt"])


class TimeoutTests(TempDirTestCase):
    def test_timeout_kills_process_tree(self):
        record = str(self.tmp / "t.rec")
        a = self.adapter("cursor", "timeout", record=record)
        start = time.monotonic()
        r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace()), timeout_seconds=4))
        elapsed = time.monotonic() - start
        self.assertEqual((r.status, r.error_category), ("timeout", "timeout"))
        self.assertLess(elapsed, 60)
        pids = json.loads(Path(record + ".pids").read_text(encoding="utf-8"))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(pid_alive(p) for p in pids):
            time.sleep(0.2)
        for pid in pids:
            self.assertFalse(pid_alive(pid), f"pid {pid} survived timeout cleanup")

    def test_run_process_launch_error(self):
        cmd = override_command([str(self.tmp / "nope.exe")])
        r = run_process(cmd, [], cwd=None, env={}, timeout=5)
        self.assertIsNotNone(r.launch_error)
        self.assertFalse(r.ok)


class ConcurrencyTests(TempDirTestCase):
    def test_second_lock_is_refused(self):
        path = self.tmp / "lock"
        with ExecutionLock(path):
            with self.assertRaises(ConcurrencyLimitError):
                with ExecutionLock(path):
                    pass
        with ExecutionLock(path):  # released afterwards
            pass

    def test_execute_refuses_while_locked(self):
        a = self.adapter("cursor")
        with ExecutionLock(a.config.log_path.parent / ".execution.lock"):
            r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual((r.status, r.error_category), ("refused", "concurrency_limit"))

    def test_python_child_runs_with_bounded_stderr(self):
        cmd = override_command([PYTHON, "-c", "import sys; sys.stderr.write('e'*500000); print('ok')"])
        r = run_process(cmd, [], cwd=None, env={"SYSTEMROOT": "C:\\Windows"}, timeout=30, max_output_bytes=1000)
        self.assertEqual(r.exit_code, 0)
        self.assertTrue(r.stderr_truncated)
        self.assertLessEqual(len(r.stderr), 1000)


if __name__ == "__main__":
    unittest.main()
