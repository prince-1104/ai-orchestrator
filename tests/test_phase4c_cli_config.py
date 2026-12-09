"""Phase 4C CLI commands and configuration safety."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from orchestrator.cli import main
from orchestrator.config import load_config
from orchestrator.errors import ConfigError
from orchestrator.routing.policy import apply_project_override, load_policies

from tests.p4c_fixtures import P4CCase, ROOT


class CliCase(P4CCase):
    def setUp(self):
        super().setUp()
        self.build()
        self.cfg = str(self.tmp / "config.json")

    def cli(self, *args, text=False):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--config", self.cfg, *args])
        out = buf.getvalue()
        return code, (out if text else json.loads(out))


class QuotaCliTests(CliCase):
    def test_import_status_history_clear_flow(self):
        code, out = self.cli("quota", "import", "--file", str(ROOT / "examples" / "cursor_snapshot_2026-12-09.json"))
        self.assertEqual((code, out["imported"]), (0, 3))
        self.assertIn("operator-provided", out["source_kind"])
        code, out = self.cli("quota", "status", "--provider", "cursor", "--no-refresh")
        g = out["quota_groups"]["cursor_other_models"]
        self.assertTrue(g["blocking"])                                 # known exhaustion is preserved even when stale
        first = out["quota_groups"]["cursor_first_party"]
        self.assertEqual(first["windows"][0]["source_kind"], "manual")
        self.assertEqual(first["windows"][0]["remaining_percentage"], 46.0)
        # fresh within 24h of 2026-12-09 21:47 IST, stale afterwards (never "unlimited" either way)
        self.assertIn(first["availability_status"], ("available", "stale"))
        self.assertEqual(first["effective_remaining_percentage"] is None, first["availability_status"] == "stale")
        self.assertIn("monitoring only", out["quota_groups"]["cursor_grok_bot"]["capacity_use"])
        code, out = self.cli("quota", "history", "--group", "cursor_other_models")
        self.assertEqual(len(out["history"]), 1)
        code, out = self.cli("quota", "clear", "--group", "cursor_other_models")
        self.assertEqual(out["exhaustion_latches_retained"], ["cursor_other_models/monthly"])
        code, out = self.cli("quota", "clear")
        self.assertEqual(code, 2)                                      # nothing is cleared implicitly

    def test_set_with_window_selection_and_validation(self):
        code, out = self.cli("quota", "set", "--group", "antigravity_gemini", "--window", "five_hour",
                             "--remaining", "8", "--evidence", "manual test")
        self.assertEqual(code, 0)
        code, out = self.cli("quota", "set", "--group", "cursor_first_party", "--window", "monthly")
        self.assertEqual(code, 2)                                      # --used or --remaining required
        code, out = self.cli("quota", "set", "--group", "nope", "--window", "monthly", "--used", "5")
        self.assertEqual(code, 2)
        code, out = self.cli("quota", "set", "--group", "cursor_first_party", "--window", "monthly",
                             "--used", "54", "--reset-date", "2026-12-18")
        self.assertEqual(out["state"]["windows"][0]["reset_at"], None)

    def test_status_text_format(self):
        self.cli("quota", "set", "--group", "cursor_first_party", "--window", "monthly", "--used", "54",
                 "--reset-date", "2026-12-18")
        code, out = self.cli("quota", "status", "--no-refresh", "--format", "text", text=True)
        self.assertIn("cursor_first_party (Cursor Models)", out)
        self.assertIn("monthly: used 54.0%", out)

    def test_confirm_overage_and_trial(self):
        code, out = self.cli("quota", "confirm-overage", "--provider", "cursor")
        self.assertEqual(code, 2)                                      # evidence required
        code, out = self.cli("quota", "confirm-overage", "--provider", "cursor", "--evidence", "checked dashboard")
        self.assertTrue(out["overage_protection_confirmed"])
        code, out = self.cli("quota", "trial", "--provider", "antigravity", "--expiry", "2027-01-01")
        self.assertTrue(out["trial"]["recorded"])


class OtherCliTests(CliCase):
    def test_execute_defaults_to_dry_run_and_supports_text(self):
        self.operator_snapshot()
        args = ["execute", "--task-id", "cli-1", "--objective", "Summarise", "--type", "backend",
                "--complexity", "moderate", "--risk", "low", "--workspace", str(self.workspace()), "--no-refresh"]
        code, out = self.cli(*args)
        self.assertTrue(out["dry_run"])
        self.assertFalse(out["inference_invoked"])
        self.assertEqual(out["selected"]["model"], "composer-2.5")
        code, text = self.cli(*args, "--dry-run", "--format", "text", text=True)
        self.assertIn("DRY RUN cli-1", text)
        code, out = self.cli(*args, "--live", "--dry-run")
        self.assertEqual(code, 2)

    def test_route_commands_remain_recommendation_only(self):
        self.operator_snapshot()
        code, out = self.cli("route", "--task-id", "r1", "--objective", "x", "--type", "backend",
                             "--complexity", "moderate", "--risk", "low", "--workspace", str(self.workspace()))
        self.assertFalse(out["executed"])
        self.assertEqual(self.inference_calls(), 0)
        with self.rt.db.read() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 0)

    def test_circuit_status_and_reset(self):
        from orchestrator.failures import FailureKind

        self.rt.circuits.record_failure(FailureKind.AUTHENTICATION_FAILURE, "cursor", "composer-2.5", [])
        code, out = self.cli("circuit", "status")
        self.assertEqual(out["circuits"][0]["blocker"], "auth")
        code, out = self.cli("circuit", "reset", "--scope", "provider", "--id", "cursor")
        self.assertEqual((code, out["reset"]), (1, False))             # cannot be reset without re-verification
        code, out = self.cli("circuit", "reset", "--scope", "provider", "--id", "cursor", "--reverify")
        self.assertEqual((code, out["reset"]), (0, True))              # fake cursor verifies as a Pro subscription

    def test_circuit_reset_cannot_release_exhausted_group(self):
        self.operator_snapshot()
        from orchestrator.failures import FailureKind

        self.rt.circuits.record_failure(FailureKind.QUOTA_EXHAUSTED, "cursor", "gpt-5.3-codex",
                                        ["cursor_other_models"], identified_groups=["cursor_other_models"])
        code, out = self.cli("circuit", "reset", "--scope", "group", "--id", "cursor_other_models")
        self.assertEqual((code, out["reset"], out["retained"]), (1, False, "exhausted quota group"))

    def test_health_status_and_usage_summary(self):
        code, out = self.cli("health", "status", "--provider", "claude_code")
        self.assertEqual(out["health"]["claude_code"]["headless_execution"], "disabled by policy")
        code, out = self.cli("usage", "summary", "--no-live")
        self.assertIn("calls_per_provider", out)
        code, text = self.cli("usage", "summary", "--format", "text", text=True)
        self.assertIn("attempts recorded: 0", text)
        code, out = self.cli("usage", "--no-live")                       # existing behaviour preserved
        self.assertIn("log", out)

    def test_task_state_command(self):
        self.rt.tasks.create("ts-1", "analyse", ["done when X"], "C:/ws")
        code, out = self.cli("task-state", "--task-id", "ts-1")
        self.assertEqual(out["task_state"]["acceptance_criteria"], ["done when X"])
        self.assertFalse(out["task_state"]["handoff"]["automatic_orchestrator_transfer"])


class ConfigSafetyTests(unittest.TestCase):
    def cfg(self, tmp, patch):
        p = Path(tmp) / "c.json"
        p.write_text(json.dumps(patch), encoding="utf-8")
        return load_config(p)

    def test_fallback_policy_cannot_be_widened(self):
        import tempfile

        bad = [
            {"coordinator": {"fallback": {"execution_modes": ["analysis", "edit"]}}},
            {"coordinator": {"fallback": {"recoverable_failures": ["BILLING_AMBIGUITY"]}}},
            {"coordinator": {"fallback": {"recoverable_failures": ["AMBIGUOUS_EXECUTION"]}}},
            {"coordinator": {"fallback": {"recoverable_failures": ["PERMISSION_DENIED"]}}},
            {"coordinator": {"fallback": {"require_unchanged_workspace": False}}},
            {"budgets": {"max_attempts_per_task": 9}},
            {"budgets": {"max_attempt_seconds": 900, "max_task_seconds": 600}},
            {"circuit_breaker": {"half_open_probes": 2}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for patch in bad:
                with self.subTest(patch=patch), self.assertRaises(ConfigError):
                    self.cfg(tmp, patch)
            good = self.cfg(tmp, {})
            self.assertEqual(good.raw["budgets"]["max_calls_per_provider_per_hour"], 6)
            self.assertEqual(good.raw["coordinator"]["fallback"]["execution_modes"], ["analysis"])

    def test_project_config_cannot_weaken_global_safety(self):
        base = load_policies(ROOT / "config" / "routing_policies.json")
        for key in ("fallback", "coordinator", "budgets", "circuit_breaker", "quota_groups", "automatic_fallback"):
            with self.subTest(key=key), self.assertRaises(ConfigError):
                apply_project_override(base, {key: {"enabled": True}})
        self.assertFalse(base.raw["global_restrictions"]["automatic_fallback"])   # router itself never falls back

    def test_shipped_configs_validate(self):
        for name in ("orchestrator.json", "orchestrator.example.json"):
            cfg = load_config(ROOT / "config" / name)
            self.assertFalse(cfg.providers["claude_code"].get("headless_execution_enabled"))
        from orchestrator.routing.context import validate_routing_config

        report = validate_routing_config(load_config(ROOT / "config" / "orchestrator.json"))
        self.assertTrue(report["valid"], report["cross_checks"])
        self.assertEqual(report["cross_checks"]["errors"], [])

    def test_shipped_registry_cursor_eligibility(self):
        reg = json.loads((ROOT / "config" / "model_registry.json").read_text(encoding="utf-8"))
        by = {m["model_id"]: m for m in reg["models"] if m["provider"] == "cursor"}
        self.assertEqual(by["composer-2.5"]["quota_group_ids"], ["cursor_first_party"])
        self.assertEqual(by["composer-2.5"]["billing_class"], "first_party")
        self.assertEqual(by["auto"]["quota_consumption_policy"], "depends_on_routing_mode")
        self.assertEqual(by["auto"]["verified_first_party_modes"], [])
        self.assertEqual(by["gpt-5.3-codex"]["quota_group_ids"], ["cursor_other_models"])
        # Not every model in the CLI list is eligible: Composer Fast and unlisted ids stay out.
        self.assertEqual(by["composer-2.5-fast"]["subscription_eligibility"], "unconfirmed")
        self.assertFalse(by["composer-2.5-fast"]["enabled"])
        for m in reg["models"]:
            self.assertNotIn("cursor_grok_bot", m.get("quota_group_ids", []))
        ag = [m for m in reg["models"] if m["provider"] == "antigravity"]
        self.assertTrue(all(m["quota_group_ids"] == ["antigravity_gemini"] for m in ag))

    def test_runtime_state_is_not_version_controlled(self):
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("runtime/", gi)


if __name__ == "__main__":
    unittest.main()
