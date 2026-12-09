"""End-to-end CLI commands against the fake provider CLIs."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from unittest import mock

from orchestrator.cli import main
from tests.helpers import TempDirTestCase

NO_SETTINGS = mock.patch("orchestrator.providers.claude_code.claude_settings_conflicts", return_value=[])


class CliTests(TempDirTestCase):
    def cli(self, *args, scenario="success", provider="cursor"):
        cfg = self.make_config(provider, scenario)
        buf = io.StringIO()
        with NO_SETTINGS, redirect_stdout(buf), mock.patch.dict("os.environ", {}, clear=False):
            code = main(["--config", str(cfg.path), *args])
        return code, json.loads(buf.getvalue())

    def test_doctor(self):
        code, out = self.cli("doctor")
        self.assertIn("providers", out)
        self.assertEqual(set(out["providers"]), {"claude_code", "cursor", "antigravity"})
        for p in out["providers"].values():
            self.assertEqual(p["billing"]["verdict"], "subscription")
        self.assertIn(code, (0, 1))  # 1 if the real parent env carries billing variables

    def test_providers(self):
        code, out = self.cli("providers")
        self.assertEqual(code, 0)
        self.assertTrue(all(p["installed"] for p in out["providers"].values()))

    def test_models(self):
        code, out = self.cli("models")
        self.assertEqual(code, 0)
        self.assertEqual(out["models"]["cursor"]["configured_but_unavailable"], [])
        self.assertEqual(out["models"]["claude_code"]["configured_but_unavailable"], "cannot verify")

    def test_usage(self):
        code, out = self.cli("usage")
        self.assertEqual(code, 0)
        self.assertEqual(out["log"]["entries"], 0)
        self.assertEqual(out["live_quota"]["cursor"]["quota"], "unknown")
        self.assertTrue(out["live_quota"]["antigravity"]["available"])

    def test_smoke_dry_run_executes_nothing(self):
        code, out = self.cli("smoke-test", "--provider", "cursor")
        self.assertEqual(code, 0)
        self.assertTrue(out["dry_run"]["would_execute"])
        self.assertIn("<prompt>", out["dry_run"]["args"])
        self.assertEqual(self.read_log(), [])

    def test_smoke_dry_run_claude_blocked(self):
        code, out = self.cli("smoke-test", "--provider", "claude_code", provider="claude_code")
        self.assertFalse(out["dry_run"]["would_execute"])
        self.assertIn("disabled", out["dry_run"]["blocked_reason"])

    def test_smoke_live_then_repeat_refused(self):
        code, out = self.cli("smoke-test", "--provider", "antigravity", "--live", provider="antigravity")
        self.assertEqual(out["result"], "pass", out)
        self.assertTrue(out["verification"]["nonce_echoed"])
        self.assertTrue(out["verification"]["workspace_unmodified"])
        self.assertEqual(code, 0)
        code, out = self.cli("smoke-test", "--provider", "antigravity", "--live", provider="antigravity")
        self.assertEqual(out["result"], "refused")
        self.assertEqual(code, 1)

    def test_smoke_live_detects_workspace_modification(self):
        code, out = self.cli("smoke-test", "--provider", "cursor", "--live", scenario="write_file")
        self.assertEqual(out["result"], "partial")
        self.assertEqual(out["verification"]["workspace_changes"]["added"], ["injected.txt"])

    def test_bad_config_exit_code(self):
        p = self.tmp / "bad.json"
        p.write_text(json.dumps({"execution": {"max_concurrent_workers": 4}}), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--config", str(p), "doctor"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(buf.getvalue())["error"], "config_error")
