"""Phase 4B routing engine: mocked capabilities and quota, no CLI or model is ever invoked."""

from __future__ import annotations

import copy
import json
import random
import unittest
from unittest import mock

from orchestrator.errors import ConfigError
from orchestrator.routing import (APPROVAL_REQUIRED, DELEGATE, DIRECT_EXECUTION, INVALID_TASK, NO_ELIGIBLE_PROVIDER,
                                  Router, StaticQuotaSource, TaskSpec, TaskValidationError, UnknownQuotaSource,
                                  apply_discovery, apply_project_override, classify, explain)
from tests import routing_fixtures as fx

NO_PROCESSES = mock.patch("subprocess.Popen", side_effect=AssertionError("routing must not start processes"))


def rejected(decision, provider, model):
    for rc in decision.rejected_candidates:
        if rc["provider"] == provider and rc["model"] == model:
            return {r["code"] for r in rc["reasons"]}
    return None


class RoutingTestCase(unittest.TestCase):
    def setUp(self):
        p = NO_PROCESSES.start()
        self.addCleanup(NO_PROCESSES.stop)
        self.popen = p

    def route(self, models=None, quota=None, pol=None, harness_kw=None, **task_kw):
        return fx.router(models, quota, pol, harness_kw).route(fx.task(**task_kw))


class DelegationNecessityTests(RoutingTestCase):
    def test_trivial_task_recommends_direct_execution(self):
        for ttype in ("exploration", "shell_operation", "documentation", "backend"):
            with self.subTest(task_type=ttype):
                d = self.route(task_type=ttype, complexity="trivial", risk_level="low")
                self.assertEqual(d.decision_status, DIRECT_EXECUTION)
                self.assertEqual(d.execution_mode, "direct")
                self.assertIsNone(d.selected_provider)
                self.assertIsNone(d.selected_model)
                self.assertFalse(d.approval_required)
                self.assertEqual(d.quota_information, {})  # no provider was considered
                self.assertTrue(any("recommendation only" in r for r in d.selection_reasons))

    def test_simple_shell_and_exploration_stay_direct(self):
        for ttype in ("shell_operation", "exploration"):
            d = self.route(task_type=ttype, complexity="simple", risk_level="low")
            self.assertEqual(d.decision_status, DIRECT_EXECUTION)

    def test_trivial_but_sensitive_is_not_silently_direct(self):
        d = self.route(task_type="shell_operation", complexity="trivial", risk_level="low",
                       sensitive_operations=["destructive_operation"])
        self.assertNotEqual(d.decision_status, DIRECT_EXECUTION)
        self.assertTrue(d.approval_required)

    def test_trivial_edit_needs_approval(self):
        d = self.route(task_type="documentation", complexity="trivial", risk_level="low", execution_mode="edit")
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertEqual(d.execution_mode, "direct")


class SelectionTests(RoutingTestCase):
    def test_simple_task_avoids_premium_models(self):
        d = self.route(task_type="documentation", complexity="simple", risk_level="low")
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual(d.applicable_policy["name"], "economy")
        self.assertEqual(d.selected_model, "mock-ag-econ")
        self.assertIn("cost_tier_not_allowed", rejected(d, "antigravity", "mock-ag-strong"))
        self.assertIn("cost_tier_not_allowed", rejected(d, "antigravity", "mock-ag-std"))
        self.assertTrue(all(a["cost_tier"] == "economy" for a in d.alternative_candidates))

    def test_simple_task_premium_preference_is_not_honoured(self):
        d = self.route(task_type="documentation", complexity="simple", risk_level="low",
                       preferred_model="mock-ag-strong")
        self.assertEqual(d.selected_model, "mock-ag-econ")
        self.assertTrue(any("not honoured" in w for w in d.warnings))

    def test_complex_backend_selects_capable_coding_model(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="medium")
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual(d.applicable_policy["name"], "advanced_reasoning")
        self.assertEqual((d.selected_provider, d.selected_model), ("antigravity", "mock-ag-strong"))
        self.assertIn("code_write", d.effective_requirements["capabilities"])
        self.assertIn("reasoning_strong", d.effective_requirements["capabilities"])
        self.assertEqual(d.selected_effort["applied"], "high")
        self.assertEqual(d.selected_effort["provider_value"], "high")
        self.assertIn("missing_capabilities", rejected(d, "cursor", "mock-cu-coder"))

    def test_moderate_backend_uses_standard_tier_not_premium(self):
        d = self.route(task_type="backend", complexity="moderate", risk_level="low")
        self.assertEqual(d.applicable_policy["name"], "standard_implementation")
        self.assertEqual(d.selected_model, "mock-ag-std")
        self.assertIn("cost_tier_not_allowed", rejected(d, "antigravity", "mock-ag-strong"))
        # economy models lack reasoning_standard → rejected on capability, not cost
        self.assertIn("missing_capabilities", rejected(d, "antigravity", "mock-ag-econ"))

    def test_frontend_task_selects_eligible_model(self):
        d = self.route(task_type="frontend", complexity="moderate", risk_level="low")
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual(d.selected_model, "mock-ag-std")
        alts = [a["model"] for a in d.alternative_candidates]
        self.assertEqual(alts, ["mock-cu-coder"])
        self.assertIn("missing_capabilities", rejected(d, "cursor", "mock-cu-econ"))  # no frontend_ui

    def test_frontend_task_respects_provider_preference(self):
        d = self.route(task_type="frontend", complexity="moderate", risk_level="low", preferred_provider="cursor")
        self.assertEqual((d.selected_provider, d.selected_model), ("cursor", "mock-cu-coder"))
        self.assertIsNone(d.selected_effort["applied"])  # Cursor has no effort control: stated, not passed
        self.assertIn("will not be passed", d.selected_effort["note"])

    def test_architecture_requires_strong_reasoning(self):
        d = self.route(task_type="architecture", complexity="moderate", risk_level="medium")
        self.assertEqual(d.applicable_policy["name"], "advanced_reasoning")
        self.assertEqual(d.selected_model, "mock-ag-strong")
        weak = [m for m in fx.MODELS_RAW if m["model_id"] != "mock-ag-strong"]
        d = self.route(models=weak, task_type="architecture", complexity="moderate", risk_level="medium")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("missing_capabilities", rejected(d, "antigravity", "mock-ag-std"))

    def test_security_critical_rejects_weak_models(self):
        d = self.route(task_type="security_review", complexity="moderate", risk_level="high")
        self.assertEqual(d.applicable_policy["name"], "security_critical")
        self.assertEqual(d.selected_model, "mock-ag-strong")
        for prov, model in (("antigravity", "mock-ag-econ"), ("antigravity", "mock-ag-std"),
                            ("cursor", "mock-cu-econ"), ("cursor", "mock-cu-coder")):
            self.assertIn("missing_capabilities", rejected(d, prov, model), model)
        # Without the strong model, nothing weaker is substituted.
        weak = [m for m in fx.MODELS_RAW if m["model_id"] != "mock-ag-strong"]
        d = self.route(models=weak, task_type="security_review", complexity="moderate", risk_level="high")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIsNone(d.selected_model)

    def test_unavailable_model_is_rejected(self):
        d = self.route(task_type="frontend", complexity="simple", risk_level="medium")
        self.assertIn("model_unavailable", rejected(d, "cursor", "mock-cu-unavailable"))
        self.assertNotEqual(d.selected_model, "mock-cu-unavailable")

    def test_discovery_marks_unlisted_model_unavailable(self):
        pol = fx.policies()
        reg = fx.registry(pol=pol)
        observed = {"antigravity": {"installed": True, "source": "mock listing", "effort_choices": ["low", "high"],
                                    "model_ids": {"mock-ag-econ": "Econ", "mock-ag-std": "Std"}},
                    "cursor": {"installed": False, "model_ids": None, "effort_choices": None}}
        reg2 = apply_discovery(reg, observed)
        status = {m.key: m.availability_status for m in reg2.models}
        self.assertEqual(status["antigravity:mock-ag-strong"], "unavailable")
        self.assertEqual(status["antigravity:mock-ag-std"], "available")
        self.assertEqual(status["cursor:mock-cu-coder"], "unavailable")
        # configured fields untouched
        self.assertEqual(reg2.get("antigravity", "mock-ag-std").capability_tags,
                         reg.get("antigravity", "mock-ag-std").capability_tags)
        r = Router(reg2, pol, fx.harness(), quota_source=StaticQuotaSource({}))
        d = r.route(fx.task(task_type="backend", complexity="complex", risk_level="medium"))
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("model_unavailable", rejected(d, "antigravity", "mock-ag-strong"))
        # discovered effort values gate effort: 'medium' not accepted by the (mock) CLI
        d = r.route(fx.task(task_type="backend", complexity="moderate", risk_level="low"))
        self.assertIn("unsupported_effort", rejected(d, "antigravity", "mock-ag-std"))

    def test_unconfirmed_subscription_eligibility_is_rejected(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="medium")
        self.assertIn("subscription_eligibility_not_confirmed",
                      rejected(d, "cursor", "mock-cu-premium-unconfirmed"))
        for elig in ("unknown", "unconfirmed", "excluded"):
            models = [fx._model("cursor", "mock-only", ["code_read", "code_write", "reasoning_standard",
                                                        "reasoning_strong"], "economy", eligibility=elig)]
            d = self.route(models=models, task_type="backend", complexity="complex", risk_level="medium")
            self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER, elig)
            self.assertEqual(rejected(d, "cursor", "mock-only"), {"subscription_eligibility_not_confirmed"})
            self.assertTrue(any("mock-only" in s for s in d.blockers[0]["next_steps"]))

    def test_model_not_in_harness_verified_models_is_rejected(self):
        verified = {"claude_code": (), "cursor": (), "antigravity": ("mock-ag-econ",)}
        d = self.route(harness_kw={"verified": verified}, task_type="backend", complexity="complex",
                       risk_level="medium")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("not_harness_verified", rejected(d, "antigravity", "mock-ag-strong"))

    def test_disabled_provider_and_model_are_rejected(self):
        d = self.route(harness_kw={"enabled": {"claude_code": True, "cursor": False, "antigravity": True}},
                       task_type="frontend", complexity="moderate", risk_level="low", preferred_provider="cursor")
        self.assertIn("provider_disabled", rejected(d, "cursor", "mock-cu-coder"))
        self.assertEqual(d.selected_provider, "antigravity")
        models = copy.deepcopy(fx.MODELS_RAW)
        models[2]["enabled"] = False
        d = self.route(models=models, task_type="backend", complexity="complex", risk_level="medium")
        self.assertIn("model_disabled", rejected(d, "antigravity", "mock-ag-strong"))


class QuotaTests(RoutingTestCase):
    def test_unknown_quota_is_represented_as_unknown(self):
        d = self.route(task_type="frontend", complexity="moderate", risk_level="low", preferred_provider="cursor")
        q = d.quota_information["cursor"]
        self.assertEqual(q["status"], "unknown")
        self.assertEqual(q["remaining"], "unknown")
        self.assertNotIn("min_remaining_fraction", q)
        self.assertEqual(d.decision_status, DELEGATE)  # unknown quota does not block, it is reported
        self.assertTrue(any("cursor is unknown" in w for w in d.warnings))
        r = Router(fx.registry(), fx.policies(), fx.harness(), quota_source=UnknownQuotaSource())
        d = r.route(fx.task())
        self.assertTrue(all(q["status"] == "unknown" for q in d.quota_information.values()))
        self.assertIn("--live-quota", d.quota_information["antigravity"]["reason"])

    def test_bucket_without_numeric_fraction_stays_unknown(self):
        quota = {"antigravity": {"status": "known", "buckets": [{"id": "w", "remaining_fraction": "unknown"}]}}
        d = self.route(quota=quota)
        self.assertEqual(d.quota_information["antigravity"]["status"], "unknown")

    def test_known_quota_is_reported(self):
        d = self.route(quota=fx.ag_quota(0.8))
        q = d.quota_information["antigravity"]
        self.assertEqual(q["status"], "known")
        self.assertEqual(q["min_remaining_fraction"], 0.8)
        self.assertEqual(q["next_reset"], "2026-12-10T00:00:00Z")

    def test_low_quota_low_risk_selects_next_candidate_with_reason(self):
        d = self.route(quota=fx.ag_quota(0.05), task_type="frontend", complexity="moderate", risk_level="low")
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertEqual(d.selected_model, "mock-cu-coder")
        self.assertIn("quota_below_threshold", rejected(d, "antigravity", "mock-ag-std"))
        self.assertTrue(any("skipped because known quota" in r for r in d.selection_reasons))

    def test_high_risk_never_silently_downgrades_for_quota(self):
        models = fx.MODELS_RAW + [fx._model("cursor", "mock-cu-strong", ["code_read", "code_write",
                                                                         "reasoning_standard", "reasoning_strong"],
                                            "premium")]
        d = self.route(models=models, quota=fx.ag_quota(0.02), task_type="backend", complexity="complex",
                       risk_level="high")
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertTrue(d.approval_required)
        self.assertTrue(any("forbids silent quota-driven substitution" in r for r in d.approval_reasons))

    def test_exhausted_quota_without_alternative_is_blocked(self):
        d = self.route(quota=fx.ag_quota(0.0), task_type="backend", complexity="complex", risk_level="medium")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIn("wait for the quota reset shown in quota_information", d.blockers[0]["next_steps"])


class EffortTests(RoutingTestCase):
    def test_unsupported_effort_is_rejected_explicitly(self):
        models = [fx._model("antigravity", "mock-ag-limited", ["code_read", "code_write", "documentation"],
                            "economy", efforts=["low", "medium"])]
        d = self.route(models=models, task_type="documentation", complexity="simple", risk_level="low",
                       recommended_effort="maximum")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertEqual(rejected(d, "antigravity", "mock-ag-limited"), {"unsupported_effort"})

    def test_effort_maps_to_provider_value(self):
        d = self.route(task_type="documentation", complexity="simple", risk_level="low", recommended_effort="maximum")
        self.assertEqual(d.selected_effort, {"requested": "maximum", "applied": "maximum", "provider_value": "max",
                                             "flag": "--effort", "verified": "registry snapshot"})

    def test_no_effort_control_is_stated_not_silently_passed(self):
        d = self.route(task_type="documentation", complexity="simple", risk_level="low", preferred_provider="cursor",
                       recommended_effort="high")
        self.assertEqual(d.selected_provider, "cursor")
        self.assertIsNone(d.selected_effort["applied"])
        self.assertIsNone(d.selected_effort["provider_value"])
        self.assertTrue(any("no effort control" in r for r in d.selection_reasons))

    def test_policy_can_require_effort_control(self):
        raw = copy.deepcopy(fx.POLICIES_RAW)
        raw["policies"]["standard_implementation"]["require_effort_control"] = True
        d = self.route(pol=fx.policies(raw), task_type="frontend", complexity="moderate", risk_level="low",
                       preferred_provider="cursor")
        self.assertIn("effort_control_required", rejected(d, "cursor", "mock-cu-coder"))
        self.assertEqual(d.selected_provider, "antigravity")

    def test_invalid_effort_value_is_invalid_task(self):
        d = self.route(recommended_effort="xhigh")
        self.assertEqual(d.decision_status, INVALID_TASK)
        self.assertTrue(any("recommended_effort" in e for e in d.validation_errors))


class SafetyTests(RoutingTestCase):
    def test_preference_cannot_bypass_safety(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="medium",
                       preferred_model="mock-cu-premium-unconfirmed")
        self.assertEqual(d.selected_model, "mock-ag-strong")
        self.assertTrue(any("not honoured" in w and "subscription eligibility" in w for w in d.warnings))
        d = self.route(task_type="backend", complexity="moderate", risk_level="low",
                       preferred_model="mock-cu-unavailable", preferred_provider="cursor")
        self.assertNotEqual(d.selected_model, "mock-cu-unavailable")
        d = self.route(task_type="security_review", complexity="moderate", risk_level="high",
                       preferred_model="mock-cu-coder")
        self.assertEqual(d.selected_model, "mock-ag-strong")
        d = self.route(preferred_provider="claude_code")
        self.assertNotEqual(d.selected_provider, "claude_code")
        self.assertTrue(any("claude_code" in w for w in d.warnings))

    def test_preference_cannot_bypass_approval(self):
        d = self.route(task_type="backend", complexity="moderate", risk_level="critical",
                       preferred_model="mock-ag-strong")
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)

    def test_claude_headless_remains_disabled(self):
        models = fx.MODELS_RAW + [fx._model("claude_code", "mock-claude", ["code_read", "code_write",
                                  "reasoning_standard", "reasoning_strong", "security_analysis", "frontend_ui",
                                  "documentation", "test_design"], "economy", efforts=["low"])]
        d = self.route(models=models, harness_kw={"claude_headless": True}, task_type="backend",
                       complexity="complex", risk_level="medium", preferred_provider="claude_code")
        self.assertNotEqual(d.selected_provider, "claude_code")
        codes = rejected(d, "claude_code", "mock-claude")
        self.assertIn("claude_headless_disabled", codes)
        self.assertIn("provider_not_routable", codes)
        # And the registry cannot declare Claude routable.
        providers = copy.deepcopy(fx.PROVIDERS_RAW)
        providers["claude_code"]["routable"] = True
        with self.assertRaises(ConfigError):
            fx.registry(providers=providers)
        # The real Phase 4A adapter setting is untouched.
        from orchestrator.config import load_config
        self.assertFalse(load_config().providers["claude_code"].get("headless_execution_enabled"))

    def test_claude_reported_as_unroutable_provider(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="medium")
        claude = [rc for rc in d.rejected_candidates if rc["provider"] == "claude_code"]
        self.assertEqual(len(claude), 1)
        self.assertIsNone(claude[0]["model"])

    def test_approval_required_for_sensitive_operations(self):
        for op in ("production_infrastructure", "destructive_operation", "database_migration",
                   "security_sensitive_change", "credential_handling"):
            with self.subTest(op=op):
                d = self.route(task_type="backend", complexity="moderate", risk_level="medium",
                               sensitive_operations=[op])
                self.assertTrue(d.approval_required)
                self.assertIn(d.decision_status, (APPROVAL_REQUIRED, NO_ELIGIBLE_PROVIDER))
                self.assertTrue(any(op in r for r in d.approval_reasons))

    def test_critical_risk_requires_approval(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="critical")
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertEqual(d.applicable_policy["name"], "security_critical")
        self.assertEqual(d.selected_model, "mock-ag-strong")  # candidate shown, but not executable unapproved

    def test_edit_mode_is_never_auto_routable(self):
        d = self.route(task_type="refactoring", complexity="moderate", risk_level="low", execution_mode="edit")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertTrue(d.approval_required)
        self.assertIn("execution_mode_not_allowed", rejected(d, "antigravity", "mock-ag-std"))

    def test_no_eligible_model_returns_structured_blocker(self):
        d = self.route(models=[], task_type="backend", complexity="moderate", risk_level="low")
        self.assertEqual(d.decision_status, NO_ELIGIBLE_PROVIDER)
        self.assertIsNone(d.selected_provider)
        out = d.to_dict()
        self.assertFalse(out["executed"])
        blocker = out["blockers"][0]
        self.assertEqual(blocker["code"], "no_eligible_provider")
        self.assertEqual(blocker["fallback"], "none: automatic fallback is disabled")
        for key in ("detail", "rejection_counts", "next_steps"):
            self.assertIn(key, blocker)
        self.assertEqual(out["applicable_policy"]["name"], "standard_implementation")

    def test_routing_is_deterministic(self):
        t = fx.task(task_type="frontend", complexity="moderate", risk_level="low",
                    required_capabilities=["test_design", "code_read"], relevant_files=["b.py", "a.py"])
        baseline = json.dumps(fx.router(quota=fx.ag_quota(0.5)).route(t).to_dict(include_trace=True),
                              sort_keys=True)
        rng = random.Random(1234)
        for _ in range(25):
            models = copy.deepcopy(fx.MODELS_RAW)
            rng.shuffle(models)
            t2 = copy.deepcopy(t)
            rng.shuffle(t2["required_capabilities"])
            out = json.dumps(fx.router(models=models, quota=fx.ag_quota(0.5)).route(t2).to_dict(include_trace=True),
                             sort_keys=True)
            self.assertEqual(out, baseline)

    def test_keyword_classification_is_not_authoritative_for_risky_tasks(self):
        d = self.route(task_type="backend", complexity="moderate", risk_level="medium",
                       classification_source="keyword_suggestion")
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertTrue(any("keyword classification" in r for r in d.approval_reasons))
        d = self.route(task_type="documentation", complexity="simple", risk_level="low",
                       classification_source="keyword_suggestion")
        self.assertEqual(d.decision_status, DELEGATE)
        self.assertTrue(any("low confidence" in w for w in d.warnings))

    def test_router_never_spawns_processes(self):
        for kw in ({}, {"complexity": "trivial"}, {"task_type": "security_review"}, {"execution_mode": "edit"}):
            self.route(**kw)
        self.popen.assert_not_called()

    def test_explain_lists_rejections(self):
        d = self.route(task_type="backend", complexity="complex", risk_level="medium")
        text = "\n".join(explain(d))
        self.assertIn("Selected: antigravity:mock-ag-strong", text)
        self.assertIn("subscription_eligibility_not_confirmed", text)


class TaskSchemaTests(unittest.TestCase):
    def test_valid_task_normalises_sets(self):
        spec = TaskSpec.from_dict(fx.task(required_capabilities=["code_write", "code_read", "code_write"]),
                                  capability_vocabulary=["code_read", "code_write"])
        self.assertEqual(spec.required_capabilities, ("code_read", "code_write"))
        self.assertEqual(spec.execution_mode, "analysis")

    def test_invalid_fields_rejected(self):
        cases = [
            {"task_type": "hacking"}, {"complexity": "huge"}, {"risk_level": "none"},
            {"surprise": 1}, {"task_id": "../etc"}, {"objective": ""}, {"objective": "x" * 5000},
            {"execution_mode": "auto"}, {"sensitive_operations": ["rm"]}, {"relevant_files": "a.py"},
            {"relevant_files": ["../../outside.py"]}, {"relevant_files": ["D:/elsewhere/x.py"]},
            {"preferred_provider": "openai"}, {"required_capabilities": ["telepathy"]},
        ]
        for case in cases:
            with self.subTest(case=list(case)):
                with self.assertRaises(TaskValidationError):
                    TaskSpec.from_dict(fx.task(**case), capability_vocabulary=["code_read"],
                                       provider_names=["claude_code", "cursor", "antigravity"])
        with self.assertRaises(TaskValidationError) as ctx:
            TaskSpec.from_dict({"objective": "x"})
        self.assertTrue(any("task_type is required" in e for e in ctx.exception.errors))

    def test_relevant_files_inside_workspace_accepted(self):
        spec = TaskSpec.from_dict(fx.task(relevant_files=["src/a.py", "C:/work/project/b.py", "src/../c.py"]))
        self.assertEqual(len(spec.relevant_files), 3)

    def test_router_returns_invalid_task_not_exception(self):
        d = fx.router().route({"task_id": "bad-1", "objective": "x"})
        self.assertEqual(d.decision_status, INVALID_TASK)
        self.assertEqual(d.task_id, "bad-1")
        self.assertEqual(d.blockers[0]["code"], "invalid_task")
        d = fx.router().route("not a dict")
        self.assertEqual(d.decision_status, INVALID_TASK)


class PolicyConfigTests(unittest.TestCase):
    def test_fixed_guarantees_cannot_change(self):
        for key, bad in (("subscription_only", False), ("require_confirmed_subscription_eligibility", False),
                         ("automatic_fallback", True), ("autonomous_file_modification", True),
                         ("claude_headless_routing", True)):
            raw = copy.deepcopy(fx.POLICIES_RAW)
            raw["global_restrictions"][key] = bad
            with self.subTest(key=key), self.assertRaises(ConfigError):
                fx.policies(raw)

    def test_policy_structure_validated(self):
        raw = copy.deepcopy(fx.POLICIES_RAW)
        raw["policies"]["economy"]["match_any"] = [{"complexity": ["simple"]}]
        with self.assertRaisesRegex(ConfigError, "catch-all"):
            fx.policies(raw)
        raw = copy.deepcopy(fx.POLICIES_RAW)
        raw["policies"]["economy"]["min_capabilities"] = ["mind_reading"]
        with self.assertRaises(ConfigError):
            fx.policies(raw)
        raw = copy.deepcopy(fx.POLICIES_RAW)
        raw["approval"]["execution_modes"] = []
        with self.assertRaises(ConfigError):
            fx.policies(raw)
        raw = copy.deepcopy(fx.POLICIES_RAW)
        raw["quota"]["unknown_quota"] = "assume_available"
        with self.assertRaises(ConfigError):
            fx.policies(raw)

    def test_registry_validation(self):
        bad = copy.deepcopy(fx.MODELS_RAW)
        bad[0]["eligibility_evidence"] = None
        with self.assertRaisesRegex(ConfigError, "requires eligibility_evidence"):
            fx.registry(models=bad)
        bad = copy.deepcopy(fx.MODELS_RAW)
        bad[0]["capability_tags"] = ["genius"]
        with self.assertRaises(ConfigError):
            fx.registry(models=bad)
        bad = copy.deepcopy(fx.MODELS_RAW)
        bad[3]["supported_efforts"] = ["high"]  # cursor has no effort control
        with self.assertRaises(ConfigError):
            fx.registry(models=bad)
        bad = copy.deepcopy(fx.MODELS_RAW) + [copy.deepcopy(fx.MODELS_RAW[0])]
        with self.assertRaisesRegex(ConfigError, "duplicated"):
            fx.registry(models=bad)
        providers = copy.deepcopy(fx.PROVIDERS_RAW)
        providers["cursor"]["execution_modes"] = ["analysis", "edit"]
        with self.assertRaises(ConfigError):
            fx.registry(providers=providers)

    def test_project_override_tightens(self):
        base = fx.policies()
        out = apply_project_override(base, {
            "provider_preferences": ["cursor", "antigravity"],
            "disabled_models": ["antigravity:mock-ag-econ"],
            "quota": {"min_remaining_fraction": 0.3},
            "policies": {"standard_implementation": {"allowed_cost_tiers": ["standard"],
                                                     "min_capabilities": ["test_design"],
                                                     "requires_approval": True}},
        }, source="project.json")
        self.assertEqual(out.quota["min_remaining_fraction"], 0.3)
        pol = out.policies["standard_implementation"]
        self.assertEqual(pol.allowed_cost_tiers, ("standard",))
        self.assertIn("test_design", pol.min_capabilities)
        self.assertIn("reasoning_standard", pol.min_capabilities)
        self.assertTrue(pol.requires_approval)
        self.assertEqual(base.policies["standard_implementation"].allowed_cost_tiers, ("economy", "standard"))
        r = Router(fx.registry(pol=out), out, fx.harness(), quota_source=StaticQuotaSource({}))
        d = r.route(fx.task(task_type="frontend", complexity="moderate", risk_level="low"))
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)
        self.assertEqual(d.selected_model, "mock-cu-coder")  # project prefers cursor
        d = r.route(fx.task(task_type="documentation", complexity="simple", risk_level="low"))
        self.assertIn("model_disabled_by_project", rejected(d, "antigravity", "mock-ag-econ"))

    def test_project_override_cannot_weaken(self):
        base = fx.policies()
        weakening = [
            {"global_restrictions": {"subscription_only": False}},
            {"subscription_only": False},
            {"models": []},
            {"subscription_eligibility": {"cursor:x": "confirmed"}},
            {"approval": {"risk_levels": []}},
            {"direct_execution": {"complexities": ["complex"]}},
            {"evaluation_order": ["economy"]},
            {"cost_tiers": ["economy"]},
            {"quota": {"min_remaining_fraction": 0.0}},
            {"policies": {"economy": {"allowed_cost_tiers": ["economy", "premium"]}}},
            {"policies": {"security_critical": {"no_quota_downgrade": False}}},
            {"policies": {"advanced_reasoning": {"match_any": [{}]}}},
            {"policies": {"advanced_reasoning": {"default_effort": "low"}}},
            {"policies": {"new_policy": {}}},
            {"enable_models": ["cursor:composer-2.5"]},
        ]
        for override in weakening:
            with self.subTest(override=override), self.assertRaises(ConfigError):
                apply_project_override(base, override)


class ClassifierTests(unittest.TestCase):
    def test_suggestions_are_low_confidence_and_non_authoritative(self):
        out = classify("Fix the failing unit test in the payments service")
        self.assertFalse(out["authoritative"])
        self.assertIn(out["confidence"], ("low", "none"))
        self.assertEqual(out["draft_task"]["classification_source"], "keyword_suggestion")

    def test_risky_keywords_raise_risk(self):
        out = classify("Drop table users in production and rotate the api key")
        s = out["suggestion"]
        self.assertEqual(s["risk_level"], "critical")
        self.assertIn("destructive_operation", s["sensitive_operations"])
        self.assertIn("production_infrastructure", s["sensitive_operations"])
        self.assertTrue(out["requires_orchestrator_confirmation"])
        d = fx.router().route(out["draft_task"] | {"workspace": "C:/work/project"})
        self.assertEqual(d.decision_status, APPROVAL_REQUIRED)

    def test_trivial_suggestion_routes_direct(self):
        out = classify("read README.md")
        self.assertEqual(out["suggestion"]["complexity"], "trivial")
        d = fx.router().route(out["draft_task"])
        self.assertEqual(d.decision_status, DIRECT_EXECUTION)

    def test_classifier_is_deterministic(self):
        text = "Refactor the React component layout and add tests"
        self.assertEqual(classify(text), classify(text))

    def test_unknown_text_defaults_conservatively(self):
        out = classify("zzqx frobnicate")
        self.assertEqual(out["confidence"], "none")
        self.assertEqual(out["suggestion"]["complexity"], "moderate")
        self.assertTrue(out["requires_orchestrator_confirmation"])
