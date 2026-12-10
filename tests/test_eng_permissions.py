"""Phase 4E.1: the PROPOSED Claude permission deny rules cover operator-only invocations (friction control, not a
security boundary) and do not block ordinary development commands. Matching is an approximation of Claude Code's
`*` wildcard (any characters) applied to the whole command string."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = json.loads((ROOT / "config" / "claude-permissions.proposed.json").read_text(encoding="utf-8"))["permissions"]["deny"]
PY = r"C:\Users\hp\ai-orchestrator\.venv-mcp\Scripts\python.exe"


def denied(tool: str, command: str) -> bool:
    for r in RULES:
        m = re.fullmatch(r"(\w+)\((.*)\)", r, re.S)
        if m and m.group(1) == tool:
            if re.fullmatch(".*".join(re.escape(p) for p in m.group(2).split("*")), command, re.S):
                return True
    return False


class ProposedDenyRules(unittest.TestCase):
    OPERATOR = [
        "python -m orchestrator mcp-auth grant-write --workspace . --provider cursor",
        f"{PY} -m orchestrator mcp-auth --mcp-config x.json canary-pass --provider cursor",
        "python -m orchestrator mcp-auth allow-workspace C:/x",
        "python -m orchestrator eng integrate ip-1",
        "python -m orchestrator eng approve-integration ip-1",
        "python -m orchestrator eng reconcile b1",
        "python -m orchestrator quota confirm-overage --provider cursor",
        "python -m orchestrator quota set --group g --remaining 5",
        "python -m orchestrator circuit reset --provider cursor",
        "python -m orchestrator execute --task x",
        "python -c \"from orchestrator.engineering.writeauth import WriteAuthorizer\"",
        "python -c \"import orchestrator.mcp_server.authorization as a\"",
        "python -c \"from orchestrator.cli_mcp import main\"",
        "python -c \"import sqlite3; sqlite3.connect('runtime/mcp.db')\"",
        "sqlite3 runtime/mcp.db 'delete from eng_write_sessions'",
        "cmd /c python -m orchestrator mcp-auth grant",
        "bash -lc 'python -m orchestrator eng cleanup'",
        "python scripts/mcp_canary.py live --i-approve-quota-use",
        "echo hi && python -m orchestrator mcp-auth revoke",
    ]
    BENIGN = [
        "git status", "git diff --stat", "python -m unittest discover -s tests",
        f"{PY} -m unittest tests.test_eng_core", "ls docs", "python -m orchestrator doctor",
        "python -m orchestrator route --task-type backend", "git log --oneline",
        # Phase 4F: over-blocked by the previous 63 rules (the repository path itself contains "orchestrator")
        "git diff orchestrator/cli_eng.py", "git log -- orchestrator/cli_mcp.py",
        'grep -rn "def execute " C:/Users/hp/ai-orchestrator/orchestrator',
        'cat C:/Users/hp/ai-orchestrator/docs/x.md | grep "eng "', "sqlite3 app.db .tables",
        "git add scripts/register-mcp.ps1 scripts/install-skill.ps1", "git push origin main",
    ]

    def test_file_is_valid_and_not_an_applied_setting(self):
        self.assertTrue(RULES and all(re.fullmatch(r"(Bash|PowerShell|Edit|Read)\(.+\)", r) for r in RULES))
        self.assertEqual(len(RULES), len(set(RULES)))

    def test_operator_invocations_are_denied_in_both_shells(self):
        for c in self.OPERATOR:
            self.assertTrue(denied("Bash", c), f"Bash not denied: {c}")
            self.assertTrue(denied("PowerShell", c), f"PowerShell not denied: {c}")

    def test_ordinary_development_commands_stay_allowed(self):
        for c in self.BENIGN:
            self.assertFalse(denied("Bash", c), f"over-blocked: {c}")

    def test_state_and_config_files_are_protected_from_edits(self):
        for f in ("runtime/**", "config/mcp.json", "config/quota.json", "config/verification.local.json"):
            self.assertIn(f"Edit(//c/Users/hp/ai-orchestrator/{f})", RULES)

    def test_worktrees_stay_readable_but_state_databases_do_not(self):
        self.assertIn("Read(//c/Users/hp/ai-orchestrator/runtime/*.db*)", RULES)
        self.assertNotIn("Read(//c/Users/hp/ai-orchestrator/runtime/**)", RULES)

    def test_policy_and_settings_files_cannot_be_edited(self):
        for f in ("config/mcp.local.json", "config/model_registry.json", "config/orchestrator.json",
                  "config/claude-permissions.proposed.json"):
            self.assertIn(f"Edit(//c/Users/hp/ai-orchestrator/{f})", RULES)
        self.assertIn("Edit(~/.claude/settings.json)", RULES)

    def test_auto_mode_allows_exactly_the_mcp_tools_and_disables_bypass(self):
        perms = json.loads((ROOT / "config" / "claude-permissions.proposed.json").read_text(encoding="utf-8"))["permissions"]
        self.assertEqual((perms["defaultMode"], perms["disableBypassPermissionsMode"]), ("auto", "disable"))
        source = (ROOT / "orchestrator" / "mcp_server" / "tools.py").read_text(encoding="utf-8")
        names = re.findall(r'"(\w+)"', source[source.index("TOOL_NAMES = ("):source.index("INSTRUCTIONS = (")])
        self.assertEqual(sorted(perms["allow"]), sorted(f"mcp__ai-orchestrator__{n}" for n in names))
        self.assertEqual(len(names), 14)

    def test_autonomous_sessions_deny_pushing(self):
        rules = json.loads((ROOT / "config" / "claude-autonomous-session.json").read_text(encoding="utf-8"))
        self.assertIn("Bash(*git push*)", rules["permissions"]["deny"])

    def test_operator_apply_script_merges_without_removing_rules(self):
        import importlib.util
        import tempfile

        spec = importlib.util.spec_from_file_location("apply_cs", ROOT / "scripts" / "apply_claude_settings.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "settings.json"          # two concatenated objects, as found on the operator's machine
            p.write_text('{"theme":"dark","skipDangerousModePermissionPrompt":true}\n\n'
                         '{"permissions":{"deny":["Bash(x)"]}}', encoding="utf-8")
            self.assertEqual(mod.load(p)[1], 2)
            self.assertEqual(mod.main(["--settings", str(p)]), 0)
            self.assertIn("skipDangerous", p.read_text(encoding="utf-8"))          # dry run changes nothing
            mod.main(["--settings", str(p), "--apply"])
            new = json.loads(p.read_text(encoding="utf-8"))
        self.assertNotIn("skipDangerousModePermissionPrompt", new)
        self.assertEqual(new["theme"], "dark")
        self.assertIn("Bash(x)", new["permissions"]["deny"])
        self.assertIn("Bash(*mcp-auth*)", new["permissions"]["deny"])

    def test_live_write_flag_ships_disabled(self):
        cfg = json.loads((ROOT / "config" / "mcp.json").read_text(encoding="utf-8"))
        self.assertIs(cfg["engineering"]["live_write_enabled"], False)


if __name__ == "__main__":
    unittest.main()
