"""The launcher's Claude subscription guard, run against a fake `claude` on PATH."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from tests.helpers import TempDirTestCase

GUARD = Path(__file__).resolve().parent.parent / "scripts" / "check-claude-auth.ps1"
SUBSCRIPTION = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
                "apiKeySource": None, "subscriptionType": "pro"}


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "needs Windows PowerShell")
class ClaudeAuthGuardTests(TempDirTestCase):
    def guard(self, status, env_extra=None):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")
        # the fake also reports whether the key variable reached it
        (bin_dir / "claude.cmd").write_text(
            '@echo off\r\nif defined ANTHROPIC_API_KEY (echo not-json) else (type "%~dp0status.json")\r\n',
            encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))}
        env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
        env.update(env_extra or {})
        return subprocess.run(["powershell", "-NoProfile", "-File", str(GUARD), "-Directory", str(self.tmp)], env=env, capture_output=True, text=True, timeout=60)

    def test_subscription_login_passes_and_an_inherited_key_is_removed_without_being_printed(self):
        r = self.guard(SUBSCRIPTION, {"ANTHROPIC_API_KEY": "dummy-value-123"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Removed ANTHROPIC_API_KEY", r.stdout)
        self.assertNotIn("dummy-value-123", r.stdout + r.stderr)

    def test_api_key_or_ambiguous_authentication_is_refused(self):
        for change in ({"authMethod": "api_key", "apiKeySource": "ANTHROPIC_API_KEY"}, {"loggedIn": False},
                       {"authMethod": "oauth_token"}, {"subscriptionType": None}, {"apiProvider": "bedrock"}):
            r = self.guard({**SUBSCRIPTION, **change})
            self.assertNotEqual(r.returncode, 0, (change, r.stdout))

    def test_project_settings_with_a_key_helper_are_refused(self):
        (self.tmp / ".claude").mkdir()
        (self.tmp / ".claude" / "settings.json").write_text('{"apiKeyHelper": "x"}', encoding="utf-8")
        self.assertNotEqual(self.guard(SUBSCRIPTION).returncode, 0)
