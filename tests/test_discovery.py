"""Provider discovery, help parsing, model listing and executable resolution."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.providers.base import parse_choices, parse_flags, parse_subcommands
from orchestrator.resolve import resolve_executable
from tests.helpers import FAKES, TempDirTestCase

HELP = {n: (FAKES / f"help_{n}.txt").read_text(encoding="utf-8") for n in ("claude", "cursor", "agy")}


class HelpParsingTests(unittest.TestCase):
    def test_claude_flags_and_choices(self):
        flags = parse_flags(HELP["claude"])
        for f in ("--print", "--output-format", "--permission-mode", "--tools", "--model", "--effort"):
            self.assertIn(f, flags)
        self.assertEqual(parse_choices(HELP["claude"], "--output-format"), ["text", "json", "stream-json"])
        self.assertIn("plan", parse_choices(HELP["claude"], "--permission-mode"))
        self.assertEqual(parse_choices(HELP["claude"], "--effort"), ["low", "medium", "high", "xhigh", "max"])
        self.assertIn("auth", parse_subcommands(HELP["claude"]))

    def test_wrapped_description_lines_are_not_options(self):
        # "--print and --output-format=stream-json)" is a wrapped description line in claude --help
        self.assertNotIn("--output-format=stream-json", parse_flags(HELP["claude"]))

    def test_cursor_choices(self):
        self.assertEqual(parse_choices(HELP["cursor"], "--mode"), ["plan", "ask"])
        self.assertEqual(parse_choices(HELP["cursor"], "--output-format"), ["text", "json", "stream-json"])
        subs = parse_subcommands(HELP["cursor"])
        for s in ("status", "models", "about", "bedrock"):
            self.assertIn(s, subs)
        self.assertNotIn("--effort", parse_flags(HELP["cursor"]))

    def test_agy_choices(self):
        self.assertEqual(parse_choices(HELP["agy"], "--mode"), ["accept-edits", "auto", "plan"])
        self.assertEqual(parse_choices(HELP["agy"], "--effort"), ["none", "low", "medium", "high", "xhigh", "max"])
        self.assertEqual(parse_choices(HELP["agy"], "--output-format"), ["text", "json", "stream-json"])
        subs = parse_subcommands(HELP["agy"])
        for s in ("models", "usage"):
            self.assertIn(s, subs)


class AdapterDiscoveryTests(TempDirTestCase):
    def test_discover_all_providers(self):
        for provider in ("claude_code", "cursor", "antigravity"):
            with self.subTest(provider=provider):
                d = self.adapter(provider).public_discovery()
                self.assertTrue(d["installed"])
                self.assertTrue(d["version"])
                self.assertTrue(d["capabilities"]["headless_print"])
                self.assertTrue(d["capabilities"]["structured_output"])
                self.assertNotIn("_help_text", d)

    def test_missing_executable_reported_not_invented(self):
        cfg = self.make_config("cursor")
        cfg.providers["cursor"].command_override = None
        cfg.providers["cursor"].executable = "definitely-not-a-real-cli-xyz"
        from orchestrator.providers import get_adapter

        d = get_adapter("cursor", cfg).discover()
        self.assertFalse(d["installed"])
        self.assertEqual(d["error_category"], "not_installed")

    def test_cursor_models_parsing(self):
        models = self.adapter("cursor").list_models()
        ids = [m["id"] for m in models["models"]]
        self.assertEqual(ids, ["auto", "composer-2.5", "grok-4.7-low-fast"])
        self.assertTrue(all("​" not in m["label"] for m in models["models"]))

    def test_agy_models_and_usage(self):
        a = self.adapter("antigravity")
        self.assertEqual([m["id"] for m in a.list_models()["models"]], ["model-a-low", "model-a-high"])
        usage = a.get_usage()
        self.assertTrue(usage["available"])
        self.assertEqual(usage["groups"][0]["buckets"][0]["remaining_percent"], 75.0)
        self.assertFalse(usage["quota_exhausted"])

    def test_claude_models_unsupported(self):
        m = self.adapter("claude_code").list_models()
        self.assertFalse(m["supported"])
        self.assertEqual(m["models"], [])
        self.assertEqual(self.adapter("claude_code").get_usage()["quota"], "unknown")

    def test_cursor_usage_unknown(self):
        self.assertEqual(self.adapter("cursor").get_usage()["quota"], "unknown")

    def test_health_checks_subscription(self):
        with mock.patch("orchestrator.providers.claude_code.claude_settings_conflicts", return_value=[]):
            for provider in ("claude_code", "cursor", "antigravity"):
                with self.subTest(provider=provider):
                    h = self.adapter(provider).health_check()
                    self.assertEqual(h["billing"]["verdict"], "subscription", h)

    def test_health_check_strips_personal_data(self):
        h = self.adapter("cursor").health_check()
        self.assertNotIn("person@example.com", str(h))
        with mock.patch("orchestrator.providers.claude_code.claude_settings_conflicts", return_value=[]):
            h = self.adapter("claude_code").health_check()
        self.assertNotIn("person@example.com", str(h))

    def test_bedrock_status_hang_is_bounded(self):
        h = self.adapter("cursor", "bedrock_hang").health_check()
        self.assertFalse(h["bedrock"]["enabled"])
        self.assertTrue(h["bedrock"]["timed_out_after_report"])
        self.assertEqual(h["billing"]["verdict"], "subscription")


@unittest.skipUnless(os.name == "nt", "Windows shim resolution")
class ResolveTests(TempDirTestCase):
    def test_npm_shim_unwrapped_to_native_exe(self):
        bindir = self.tmp / "npm"
        exe = bindir / "node_modules" / "@x" / "tool" / "bin" / "tool.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        (bindir / "tool.cmd").write_text(
            '@ECHO off\r\nSET dp0=%~dp0\r\n"%dp0%\\node_modules\\@x\\tool\\bin\\tool.exe"   %*\r\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(bindir)}):
            r = resolve_executable("tool")
        self.assertEqual(r.kind, "native")
        self.assertEqual(Path(r.argv_prefix[0]), exe.resolve())
        self.assertFalse(r.via_shell)

    def test_cursor_shim_unwrapped_to_latest_node(self):
        base = self.tmp / "cursor-agent"
        for v in ("2026.11.01-aaaa111", "2026.12.04-3564be9"):
            d = base / "versions" / v
            d.mkdir(parents=True)
            (d / "node.exe").write_bytes(b"MZ")
            (d / "index.js").write_text("//", encoding="utf-8")
        (base / "agent.cmd").write_text("@echo off\r\npowershell -File cursor-agent.ps1 %*\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(base)}):
            r = resolve_executable("agent", provider="cursor")
        self.assertEqual(r.kind, "node")
        self.assertIn("2026.12.04-3564be9", r.argv_prefix[0])
        self.assertEqual(r.env["CURSOR_INVOKED_AS"], "agent.cmd")

    def test_unknown_shim_marked_via_shell(self):
        (self.tmp / "weird.cmd").write_text("@echo off\r\necho hi\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp)}):
            r = resolve_executable("weird")
        self.assertTrue(r.via_shell)


if __name__ == "__main__":
    unittest.main()
