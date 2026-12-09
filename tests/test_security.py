"""Credential redaction, billing protection, unsafe-argument rejection, config policy."""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.billing import assess_claude_auth, build_child_env, claude_settings_conflicts, env_conflicts
from orchestrator.config import load_config
from orchestrator.errors import ConfigError, UnsafeArgumentError
from orchestrator.execution import validate_args, validate_prompt
from orchestrator.providers import TaskRequest
from orchestrator.redaction import redact, redact_obj
from tests.fakes.fake_cli import FAKE_KEY
from tests.helpers import TempDirTestCase

PROMPT = "Read sample.txt and reply with the verification word."
NO_SETTINGS = mock.patch("orchestrator.providers.claude_code.claude_settings_conflicts", return_value=[])


class RedactionTests(unittest.TestCase):
    def test_patterns(self):
        samples = {
            "anthropic": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123",
            "openai": "sk-proj-abcdefghijklmnopqrstuvwx",
            "google": "AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "bearer": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456",
            "kv": 'api_key="s3cr3tvalue99"',
            "email": "contact someone.name@example.org now",
        }
        for name, text in samples.items():
            with self.subTest(name=name):
                out = redact(text)
                self.assertNotEqual(out, text)
                for secret in ("abcdefghijklmnopqrstuvwxyz", "AIzaSy", "dozjgNry", "s3cr3tvalue99", "someone.name"):
                    self.assertNotIn(secret, out)

    def test_env_values_redacted_even_without_pattern(self):
        env = {"MY_SERVICE_TOKEN": "plainlookingvalue123"}
        self.assertEqual(redact("value plainlookingvalue123 here", environ=env), "value [REDACTED] here")

    def test_redact_obj_drops_secret_keys(self):
        out = redact_obj({"apiKey": "anything-at-all", "input_tokens": 5, "nested": [{"token": "abcd1234"}]})
        self.assertEqual(out["apiKey"], "[REDACTED]")
        self.assertEqual(out["input_tokens"], 5)
        self.assertEqual(out["nested"][0]["token"], "[REDACTED]")


class BillingProtectionTests(TempDirTestCase):
    PARENT = {
        "PATH": "C:\\bin", "SYSTEMROOT": "C:\\Windows", "USERPROFILE": "C:\\Users\\x",
        "ANTHROPIC_API_KEY": FAKE_KEY, "ANTHROPIC_BASE_URL": "https://gateway.example",
        "CURSOR_API_KEY": "key_abcdefghijklmnopqrstuvwxyz", "GEMINI_API_KEY": "AIzaFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE12",
        "GOOGLE_GENAI_USE_VERTEXAI": "true", "CLAUDE_CODE_USE_BEDROCK": "1", "OPENAI_API_KEY": "sk-xxxxxxxxxxxxxxxxxxxxxxxx",
        "RANDOM_SERVICE_SECRET": "zzz", "SOME_UNRELATED_VAR": "1",
    }

    def test_child_env_is_allowlisted(self):
        env = build_child_env(parent=self.PARENT)
        self.assertEqual(set(env), {"PATH", "SYSTEMROOT", "USERPROFILE"})

    def test_passthrough_cannot_reintroduce_credentials(self):
        env = build_child_env(passthrough=["ANTHROPIC_API_KEY", "SOME_UNRELATED_VAR"], parent=self.PARENT)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertIn("SOME_UNRELATED_VAR", env)
        with self.assertRaises(ValueError):
            build_child_env(extra={"CURSOR_API_KEY": "x"}, parent=self.PARENT)

    def test_child_process_never_sees_keys(self):
        record = str(self.tmp / "env.rec")
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": FAKE_KEY, "CURSOR_API_KEY": "key_" + "a" * 24,
                                          "GEMINI_API_KEY": "AIza" + "b" * 35}):
            a = self.adapter("cursor", record=record)
            r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual(r.status, "success")
        keys = json.loads(Path(record).read_text(encoding="utf-8"))["env_keys"]
        for k in ("ANTHROPIC_API_KEY", "CURSOR_API_KEY", "GEMINI_API_KEY"):
            self.assertNotIn(k, keys)

    def test_env_conflicts_report_names_only(self):
        found = env_conflicts(self.PARENT)
        names = {f["variable"] for f in found}
        self.assertTrue({"ANTHROPIC_API_KEY", "CURSOR_API_KEY", "GEMINI_API_KEY", "CLAUDE_CODE_USE_BEDROCK"} <= names)
        self.assertNotIn(FAKE_KEY, json.dumps(found))

    def test_claude_settings_conflicts(self):
        home = self.tmp / "home"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "settings.json").write_text(
            json.dumps({"apiKeyHelper": "get-key.sh", "env": {"ANTHROPIC_BASE_URL": "https://x"}}), encoding="utf-8")
        found = claude_settings_conflicts(home)
        self.assertEqual(len(found), 2)
        self.assertTrue(all(f["severity"] == "error" for f in found))

    def test_assess_claude_auth(self):
        self.assertEqual(assess_claude_auth({"loggedIn": True, "authMethod": "claude.ai",
                                             "subscriptionType": "pro"})["verdict"], "subscription")
        self.assertEqual(assess_claude_auth({"loggedIn": True, "authMethod": "api_key",
                                             "apiKeySource": "ANTHROPIC_API_KEY"})["verdict"], "api_billing")
        self.assertEqual(assess_claude_auth({"loggedIn": True, "authMethod": "claude.ai",
                                             "apiProvider": "bedrock", "subscriptionType": "pro"})["verdict"],
                         "api_billing")
        self.assertEqual(assess_claude_auth({"loggedIn": True, "authMethod": "claude.ai"})["verdict"], "ambiguous")
        self.assertEqual(assess_claude_auth(None)["verdict"], "unknown")

    def test_claude_api_key_auth_blocks_execution(self):
        with NO_SETTINGS:
            a = self.adapter("claude_code", "api_key", provider_extra={"headless_execution_enabled": True})
            r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual((r.status, r.error_category), ("refused", "billing_ambiguity"))

    def test_claude_headless_disabled_by_default(self):
        with NO_SETTINGS:
            r = self.adapter("claude_code").execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        self.assertEqual((r.status, r.error_category), ("refused", "disabled"))
        self.assertIsNone(r.exit_code)

    def test_cursor_bedrock_or_free_tier_blocks_execution(self):
        for scenario in ("bedrock_on", "free_tier"):
            with self.subTest(scenario=scenario):
                r = self.adapter("cursor", scenario).execute(
                    TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
                self.assertEqual((r.status, r.error_category), ("refused", "billing_ambiguity"))


class UnsafeArgumentTests(TempDirTestCase):
    def test_forbidden_flags(self):
        for args in (["--force"], ["-f"], ["--yolo"], ["--dangerously-skip-permissions"],
                     ["--permission-mode", "bypassPermissions"], ["--permission-mode=acceptEdits"],
                     ["--mode", "auto"], ["--api-key", "x"], ["-H", "X: y"], ["--endpoint=https://x"],
                     ["--sandbox", "disabled"], ["--approve-mcps"]):
            with self.subTest(args=args):
                with self.assertRaises(UnsafeArgumentError):
                    validate_args(args, via_shell=False)

    def test_prompt_value_not_treated_as_flag(self):
        validate_args(["--print", "--force is mentioned in my prompt"], via_shell=False, value_flags=("--print",))

    def test_nul_and_shell_metacharacters(self):
        with self.assertRaises(UnsafeArgumentError):
            validate_args(["a\x00b"], via_shell=False)
        for bad in ("a & calc", "x | y", "%PATH%", 'q"uote', "a\nb", "(x)", "^", "!x!"):
            with self.subTest(bad=bad):
                with self.assertRaises(UnsafeArgumentError):
                    validate_args([bad], via_shell=True)
        validate_args(["a & calc"], via_shell=False)  # safe without cmd.exe

    def test_prompt_validation(self):
        for bad in ("", "   ", "--force do things", "-p x", "x\x00y", "a" * 20_000):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(UnsafeArgumentError):
                    validate_prompt(bad, 16_000)

    def test_unsafe_prompt_refused_without_spawning(self):
        record = self.tmp / "r.rec"
        a = self.adapter("cursor", record=str(record))
        r = a.execute(TaskRequest(prompt="--yolo delete everything", workspace=str(self.workspace())))
        self.assertEqual((r.status, r.error_category), ("refused", "unsafe_argument"))
        if record.exists():  # only discovery calls may have recorded; never an execution
            self.assertNotIn("--yolo", json.loads(record.read_text(encoding="utf-8"))["argv"])

    def test_disallowed_mode_refused(self):
        r = self.adapter("cursor").execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace()), mode="edit"))
        self.assertEqual((r.status, r.error_category), ("refused", "invalid_mode"))


class LoggingTests(TempDirTestCase):
    def test_log_has_metadata_only(self):
        secret_prompt = "Analyse this proprietary code: def secret_algo(): return 42"
        a = self.adapter("cursor", "leak")
        r = a.execute(TaskRequest(prompt=secret_prompt, workspace=str(self.workspace())))
        self.assertEqual(r.status, "success")
        raw = (self.tmp / "logs" / "usage.jsonl").read_text(encoding="utf-8")
        for forbidden in ("secret_algo", FAKE_KEY, "person@example.com", "contact"):
            self.assertNotIn(forbidden, raw)
        row = self.read_log()[-1]
        for field in ("task_id", "provider", "requested_model", "actual_model", "status", "duration_s",
                      "input_tokens", "output_tokens", "error_category", "timestamp"):
            self.assertIn(field, row)
        self.assertEqual(row["input_tokens"], "unknown")
        self.assertEqual(row["prompt_chars"], len(secret_prompt))

    def test_result_dict_redacts_response_and_errors(self):
        a = self.adapter("cursor", "leak")
        r = a.execute(TaskRequest(prompt=PROMPT, workspace=str(self.workspace())))
        d = json.dumps(r.to_dict(include_response=True))
        self.assertNotIn(FAKE_KEY, d)
        self.assertNotIn("person@example.com", d)


class ConfigPolicyTests(TempDirTestCase):
    def write(self, data) -> Path:
        p = self.tmp / "c.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def test_example_config_is_valid(self):
        root = Path(__file__).resolve().parent.parent
        cfg = load_config(root / "config" / "orchestrator.example.json")
        self.assertEqual(cfg.execution["max_concurrent_workers"], 1)
        self.assertFalse(cfg.providers["claude_code"].get("headless_execution_enabled"))

    def test_policy_violations_rejected(self):
        bad_configs = [
            {"policy": {"allow_paid_api_fallback": True}},
            {"policy": {"subscription_only": False}},
            {"execution": {"max_concurrent_workers": 2}},
            {"execution": {"allowed_execution_modes": ["analysis", "edit"]}},
            {"execution": {"env_passthrough": ["ANTHROPIC_API_KEY"]}},
            {"execution": {"default_effort": "turbo"}},
            {"providers": {"cursor": {"default_model": "not-listed", "verified_models": ["auto"]}}},
            {"providers": {"unknown_provider": {}}},
        ]
        for data in bad_configs:
            with self.subTest(data=data):
                with self.assertRaises(ConfigError):
                    load_config(self.write(data))

    def test_invalid_json(self):
        p = self.tmp / "bad.json"
        p.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(p)


if __name__ == "__main__":
    unittest.main()
