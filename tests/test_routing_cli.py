"""Phase 4B CLI commands: classify, route, explain-route, routing-policy, validate-config."""

from __future__ import annotations

import copy
import io
import json
from contextlib import redirect_stdout
from unittest import mock

from orchestrator.cli import main
from orchestrator.providers.base import ProviderAdapter
from tests import routing_fixtures as fx
from tests.helpers import TempDirTestCase

NO_EXECUTE = mock.patch.object(ProviderAdapter, "execute", side_effect=AssertionError("routing must not execute"))
NO_PROCESSES = mock.patch("subprocess.Popen", side_effect=AssertionError("routing must not start processes"))

# Ids match what the fake CLIs list (tests/fakes/fake_cli.py) so --discover can be exercised.
CLI_MODELS = [
    fx._model("antigravity", "model-a-low", ["code_read", "code_write", "documentation", "test_design"], "economy"),
    fx._model("antigravity", "model-a-high", ["code_read", "code_write", "documentation", "test_design",
                                              "reasoning_standard", "reasoning_strong"], "premium"),
    fx._model("cursor", "auto", ["code_read", "code_write", "documentation"], "economy"),
    fx._model("cursor", "composer-2.5", ["code_read", "code_write", "frontend_ui", "reasoning_standard"], "standard",
              eligibility="unconfirmed"),
]


class RoutingCliTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        NO_EXECUTE.start()
        self.addCleanup(NO_EXECUTE.stop)
        self.make_config("cursor")
        cfg_path = self.tmp / "config.json"
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        (self.tmp / "registry.json").write_text(json.dumps(fx.registry_raw(CLI_MODELS)), encoding="utf-8")
        (self.tmp / "policies.json").write_text(json.dumps(fx.POLICIES_RAW), encoding="utf-8")
        raw["routing"] = {"registry_path": str(self.tmp / "registry.json"),
                          "policies_path": str(self.tmp / "policies.json")}
        raw["providers"]["antigravity"]["verified_models"] = ["model-a-low", "model-a-high"]
        raw["providers"]["cursor"]["verified_models"] = ["auto", "composer-2.5"]
        cfg_path.write_text(json.dumps(raw), encoding="utf-8")
        self.cfg = str(cfg_path)

    def cli(self, *args, stdin=None, raw=False):
        buf = io.StringIO()
        patches = [redirect_stdout(buf)]
        if stdin is not None:
            patches.append(mock.patch("sys.stdin", io.StringIO(stdin)))
        with patches[0]:
            if stdin is not None:
                with patches[1]:
                    code = main(["--config", self.cfg, *args])
            else:
                code = main(["--config", self.cfg, *args])
        return code, (buf.getvalue() if raw else json.loads(buf.getvalue()))

    def write(self, name, data):
        p = self.tmp / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def test_route_inline_executes_nothing(self):
        with NO_PROCESSES:
            code, out = self.cli("route", "--objective", "Write docs for utils", "--type", "documentation",
                                 "--complexity", "simple", "--risk", "low", "--workspace", str(self.tmp))
        self.assertEqual(code, 0)
        self.assertEqual(out["decision_status"], "DELEGATE")
        self.assertEqual((out["selected_provider"], out["selected_model"]), ("antigravity", "model-a-low"))
        self.assertFalse(out["executed"])
        self.assertNotIn("trace", out)
        self.assertTrue(out["task_id"].startswith("task-"))
        self.assertEqual(self.read_log(), [])  # nothing executed, nothing logged

    def test_route_task_file_and_stdin(self):
        task = fx.task(workspace=str(self.tmp), task_type="backend", complexity="complex", risk_level="medium")
        with NO_PROCESSES:
            code, out = self.cli("route", "--task", self.write("task.json", task), "--trace")
            self.assertEqual(code, 0)
            self.assertEqual(out["selected_model"], "model-a-high")
            self.assertIn("trace", out)
            code2, out2 = self.cli("route", "--task", "-", "--trace", stdin=json.dumps(task))
        self.assertEqual(out, out2)

    def test_route_exit_codes(self):
        with NO_PROCESSES:
            code, out = self.cli("route", "--objective", "audit", "--type", "security_review", "--complexity",
                                 "moderate", "--risk", "high", "--workspace", str(self.tmp))
            self.assertEqual((code, out["decision_status"]), (1, "NO_ELIGIBLE_PROVIDER"))
            code, out = self.cli("route", "--objective", "migrate", "--type", "backend", "--complexity", "complex",
                                 "--risk", "medium", "--sensitive", "database_migration", "--workspace", str(self.tmp))
            self.assertEqual((code, out["decision_status"]), (1, "APPROVAL_REQUIRED"))
            code, out = self.cli("route", "--objective", "read a.py", "--type", "exploration", "--complexity",
                                 "trivial", "--risk", "low", "--workspace", str(self.tmp))
            self.assertEqual((code, out["decision_status"]), (0, "DIRECT_EXECUTION"))
            code, out = self.cli("route", "--objective", "x", "--complexity", "simple", "--risk", "low")
            self.assertEqual((code, out["decision_status"]), (2, "INVALID_TASK"))
            bad = self.tmp / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            code, out = self.cli("route", "--task", str(bad))
            self.assertEqual((code, out["decision_status"]), (2, "INVALID_TASK"))

    def test_explain_route_json_and_text(self):
        args = ("--objective", "Implement retries", "--type", "backend", "--complexity", "complex", "--risk",
                "medium", "--workspace", str(self.tmp))
        with NO_PROCESSES:
            code, out = self.cli("explain-route", *args)
            self.assertEqual(code, 0)
            self.assertIn("trace", out["decision"])
            self.assertTrue(any(line.startswith("Selected: antigravity:model-a-high") for line in out["explanation"]))
            code, text = self.cli("explain-route", "--text", *args, raw=True)
        self.assertIn("Policy: advanced_reasoning", text)
        self.assertIn("subscription_eligibility_not_confirmed", text)

    def test_classify(self):
        with NO_PROCESSES:
            code, out = self.cli("classify", "Fix the crash in the payments API handler")
        self.assertEqual(code, 0)
        self.assertFalse(out["authoritative"])
        self.assertEqual(out["draft_task"]["classification_source"], "keyword_suggestion")

    def test_routing_policy(self):
        with NO_PROCESSES:
            code, out = self.cli("routing-policy")
            self.assertEqual(code, 0)
            self.assertEqual(out["routing_policies"]["evaluation_order"][-1], "economy")
            self.assertFalse(out["routing_policies"]["global_restrictions"]["automatic_fallback"])
            self.assertEqual(len(out["model_registry"]), len(CLI_MODELS))
            code, out = self.cli("routing-policy", "--policy", "security_critical", "--full")
            self.assertEqual(out["routing_policies"]["policy"]["name"], "security_critical")
            self.assertIn("configured", out["model_registry"]["models"][0])
            self.assertIn("discovered", out["model_registry"]["models"][0])
            code, out = self.cli("routing-policy", "--policy", "nope")
        self.assertEqual(code, 2)

    def test_validate_config_and_project_override(self):
        with NO_PROCESSES:
            code, out = self.cli("validate-config")
            self.assertEqual(code, 0)
            self.assertTrue(out["valid"])
            self.assertTrue(any("composer-2.5" in w for w in out["cross_checks"]["warnings"]))
            good = self.write("good.json", {"provider_preferences": ["cursor", "antigravity"],
                                            "policies": {"economy": {"requires_approval": True}}})
            code, out = self.cli("validate-config", "--project-config", good)
            self.assertEqual(code, 0)
            self.assertTrue(out["project_override"]["changes"])
            weak = self.write("weak.json", {"global_restrictions": {"subscription_only": False}})
            code, out = self.cli("validate-config", "--project-config", weak)
            self.assertEqual(code, 2)
            self.assertEqual(out["project_override"]["status"], "error")
            code, out = self.cli("route", "--project-config", weak, "--objective", "x", "--type", "backend",
                                 "--complexity", "moderate", "--risk", "low", "--workspace", str(self.tmp))
            self.assertEqual((code, out["error"]), (2, "config_error"))
            code, out = self.cli("route", "--project-config", good, "--objective", "x", "--type", "documentation",
                                 "--complexity", "simple", "--risk", "low", "--workspace", str(self.tmp))
        self.assertEqual(out["decision_status"], "APPROVAL_REQUIRED")
        self.assertEqual(out["selected_provider"], "cursor")
        self.assertEqual(out["applicable_policy"]["project_override"], good)

    def test_validate_config_reports_registry_harness_mismatch(self):
        raw = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        raw["providers"]["antigravity"]["verified_models"] = ["model-a-low"]
        (self.tmp / "config.json").write_text(json.dumps(raw), encoding="utf-8")
        code, out = self.cli("validate-config")
        self.assertEqual(code, 2)
        self.assertTrue(any("model-a-high" in e for e in out["cross_checks"]["errors"]))

    def test_discover_and_live_quota_use_listing_commands_only(self):
        models = copy.deepcopy(CLI_MODELS) + [
            fx._model("antigravity", "model-not-listed", ["code_read", "code_write", "documentation",
                                                          "test_design"], "economy")]
        (self.tmp / "registry.json").write_text(json.dumps(fx.registry_raw(models)), encoding="utf-8")
        raw = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        raw["providers"]["antigravity"]["verified_models"].append("model-not-listed")
        (self.tmp / "config.json").write_text(json.dumps(raw), encoding="utf-8")
        code, out = self.cli("route", "--discover", "--live-quota", "--objective", "docs", "--type",
                             "documentation", "--complexity", "simple", "--risk", "low", "--workspace", str(self.tmp))
        self.assertEqual(code, 0)
        self.assertEqual(out["selected_model"], "model-a-low")
        self.assertEqual(out["selected_effort"]["verified"], "live --help")
        reasons = {rc["model"]: [r["code"] for r in rc["reasons"]] for rc in out["rejected_candidates"]}
        self.assertIn("model_unavailable", reasons["model-not-listed"])
        q = out["quota_information"]
        self.assertEqual(q["antigravity"]["status"], "known")
        self.assertEqual(q["antigravity"]["min_remaining_fraction"], 0.75)
        self.assertEqual(q["cursor"]["status"], "unknown")
        self.assertEqual(q["claude_code"]["status"], "unknown")
        self.assertEqual(self.read_log(), [])

    def test_live_quota_below_threshold_with_fake_quota_scenario(self):
        self.make_config("antigravity", scenario="quota")
        raw = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        raw["routing"] = {"registry_path": str(self.tmp / "registry.json"),
                          "policies_path": str(self.tmp / "policies.json")}
        raw["providers"]["antigravity"]["verified_models"] = ["model-a-low", "model-a-high"]
        raw["providers"]["cursor"]["verified_models"] = ["auto", "composer-2.5"]
        (self.tmp / "config.json").write_text(json.dumps(raw), encoding="utf-8")
        code, out = self.cli("route", "--live-quota", "--objective", "docs", "--type", "documentation",
                             "--complexity", "simple", "--risk", "low", "--workspace", str(self.tmp))
        self.assertEqual(out["quota_information"]["antigravity"]["exhausted"], True)
        self.assertEqual((out["selected_provider"], out["selected_model"]), ("cursor", "auto"))

    def test_shipped_config_is_valid(self):
        buf = io.StringIO()
        with NO_PROCESSES, redirect_stdout(buf), mock.patch.dict("os.environ", {"ORCHESTRATOR_CONFIG": ""}):
            code = main(["validate-config"])
        out = json.loads(buf.getvalue())
        self.assertEqual(code, 0, out)
        self.assertEqual(out["cross_checks"]["errors"], [])
        self.assertIn("antigravity:gemini-4-hydrogen-medium", out["model_registry"]["enabled_and_confirmed"])
