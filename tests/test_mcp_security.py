"""MCP security: Windows workspace validation, operator-only authorization, settings, formatter, static surface."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from orchestrator import cli_mcp
from orchestrator.cli import main as cli_main
from orchestrator.errors import ConfigError
from orchestrator.mcp_server import response_formatter as rf
from orchestrator.mcp_server.settings import load_settings
from orchestrator.mcp_server.workspace import (WorkspaceError, authorize_workspace, canonicalize, check_relevant_files,
                                               is_within)

from tests.helpers import TempDirTestCase
from tests.mcp_fixtures import McpCase

WINDOWS = os.name == "nt"
ROOT = Path(__file__).resolve().parent.parent
MCP_DIR = ROOT / "orchestrator" / "mcp_server"


def make_junction(link: Path, target: Path) -> bool:
    try:
        if WINDOWS:
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
            return r.returncode == 0
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


class WorkspaceValidationTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.allowed = self.tmp / "allowed"
        self.outside = self.tmp / "outside"
        (self.allowed / "repo").mkdir(parents=True)
        self.outside.mkdir()
        self.root = canonicalize(str(self.allowed))

    def code(self, raw, allow=None):
        with self.assertRaises(WorkspaceError) as cm:
            authorize_workspace(raw, [self.root] if allow is None else allow)
        return cm.exception.code

    def test_accepts_an_allowlisted_subdirectory_and_returns_canonical_form(self):
        d = authorize_workspace(str(self.allowed / "repo"), [self.root])
        self.assertTrue(is_within(d.canonical, self.root))

    def test_rejects_relative_paths(self):
        self.assertEqual(self.code("repo"), "workspace_not_absolute")
        self.assertEqual(self.code(r"..\repo"), "workspace_not_absolute" if WINDOWS else "workspace_not_absolute")

    def test_rejects_path_traversal(self):
        self.assertEqual(self.code(str(self.allowed / "repo" / ".." / ".." / "outside")), "workspace_traversal")
        self.assertEqual(self.code(str(self.allowed) + "/repo/../../outside"), "workspace_traversal")

    @unittest.skipUnless(WINDOWS, "UNC paths are a Windows concern")
    def test_rejects_unc_and_device_paths(self):
        for raw in (r"\\server\share\repo", "//server/share/repo", r"\\?\C:\Windows", r"\\?\UNC\server\share",
                    r"\\.\pipe\x"):
            self.assertEqual(self.code(raw), "workspace_unc_rejected", raw)

    @unittest.skipUnless(WINDOWS, "Windows path rules")
    def test_rejects_ads_device_names_and_trailing_dots(self):
        self.assertEqual(self.code(str(self.allowed) + r"\repo:stream"), "workspace_invalid")
        self.assertEqual(self.code(r"C:\temp\CON"), "workspace_invalid")
        self.assertEqual(self.code(r"C:\temp\repo."), "workspace_invalid")

    def test_rejects_invalid_values(self):
        for raw in ("", "   ", None, 5, "a\x00b", "C:\\" + "x" * 2000):
            self.assertEqual(self.code(raw), "workspace_invalid" if raw not in ("a\x00b",) else "workspace_invalid")

    def test_rejects_missing_directory_and_files(self):
        self.assertEqual(self.code(str(self.allowed / "missing")), "workspace_missing")
        f = self.allowed / "file.txt"
        f.write_text("x")
        self.assertEqual(self.code(str(f)), "workspace_missing")

    def test_rejects_filesystem_root(self):
        root = Path(self.tmp.anchor)
        self.assertEqual(self.code(str(root), allow=[str(root)]), "workspace_invalid")

    def test_unauthorized_repository_and_empty_allowlist(self):
        self.assertEqual(self.code(str(self.outside)), "workspace_not_authorized")
        self.assertEqual(self.code(str(self.allowed / "repo"), allow=[]), "workspace_not_authorized")

    def test_sibling_with_common_prefix_is_not_inside(self):
        sib = self.tmp / "allowed-evil"
        sib.mkdir()
        self.assertEqual(self.code(str(sib)), "workspace_not_authorized")

    @unittest.skipUnless(WINDOWS, "case-insensitive file system")
    def test_case_insensitive_match(self):
        swapped = str(self.allowed / "repo").swapcase()
        d = authorize_workspace(swapped, [self.root])
        self.assertTrue(is_within(d.canonical, self.root))

    def test_junction_out_of_the_allowlist_is_refused(self):
        link = self.allowed / "escape"
        if not make_junction(link, self.outside):
            self.skipTest("cannot create a junction/symlink here")
        self.assertEqual(self.code(str(link)), "workspace_not_authorized")

    def test_junction_into_the_allowlist_resolves_to_the_real_location(self):
        link = self.outside / "alias"
        if not make_junction(link, self.allowed / "repo"):
            self.skipTest("cannot create a junction/symlink here")
        d = authorize_workspace(str(link), [self.root])
        self.assertEqual(os.path.normcase(d.canonical), os.path.normcase(canonicalize(str(self.allowed / "repo"))))

    def test_allowlisted_junction_is_resolved_not_trusted(self):
        ws = self.outside / "real"
        ws.mkdir()
        link = self.tmp / "allowed-link"
        if not make_junction(link, self.allowed):
            self.skipTest("cannot create a junction/symlink here")
        d = authorize_workspace(str(self.allowed / "repo"), [str(link)])       # allowlist entry is a junction
        self.assertTrue(is_within(d.canonical, self.root))
        self.assertEqual(self.code(str(ws), allow=[str(link)]), "workspace_not_authorized")

    def test_relevant_files_may_not_escape_through_links(self):
        link = self.allowed / "repo" / "leak"
        if not make_junction(link, self.outside):
            self.skipTest("cannot create a junction/symlink here")
        ws = canonicalize(str(self.allowed / "repo"))
        self.assertTrue(check_relevant_files(ws, ["leak"]))
        self.assertEqual(check_relevant_files(ws, ["src/main.py", "README.md"]), [])


class ServiceWorkspaceTests(McpCase):
    def test_forbidden_workspaces_are_rejected_by_every_workspace_tool(self):
        svc = self.mcp(session={})
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        for bad, code in ((str(elsewhere), "workspace_not_authorized"), ("relative/path", "workspace_not_absolute"),
                          (str(self.ws) + r"\..\x", "workspace_traversal"), (str(self.tmp / "none"), "workspace_missing")):
            task = self.mtask(workspace=bad)
            self.assertEqual(svc.route_task(task)["error"]["code"], code, bad)
            self.assertEqual(svc.delegate_task(task, "req-000001")["error"]["code"], code, bad)
            self.assertEqual(svc.delegate_task(task, "req-000001", "rd-x", dry_run=False)["error"]["code"], code, bad)
        self.assertEqual(self.inference_calls(), 0)

    @unittest.skipUnless(WINDOWS, "UNC paths are a Windows concern")
    def test_unc_workspace_is_rejected(self):
        svc = self.mcp()
        self.assertEqual(svc.route_task(self.mtask(workspace=r"\\server\share\repo"))["error"]["code"],
                         "workspace_unc_rejected")

    def test_junction_pointing_outside_is_rejected_by_the_service(self):
        svc = self.mcp()
        outside = self.tmp / "outside2"
        outside.mkdir()
        link = Path(self.ws_canon) / "escape"
        if not make_junction(link, outside):
            self.skipTest("cannot create a junction/symlink here")
        self.assertEqual(svc.route_task(self.mtask(workspace=str(link)))["error"]["code"], "workspace_not_authorized")

    def test_relevant_file_escaping_the_workspace_is_rejected(self):
        svc = self.mcp()
        self.assertEqual(svc.route_task(self.mtask(relevant_files=["..\\..\\secret.txt"]))["error"]["code"],
                         "invalid_task")
        outside = self.tmp / "outside3"
        outside.mkdir()
        link = Path(self.ws_canon) / "leak"
        if make_junction(link, outside):
            self.assertEqual(svc.route_task(self.mtask(relevant_files=["leak/secret.txt"]))["error"]["code"],
                             "relevant_file_outside_workspace")

    def test_workspace_allowlist_applies_to_status_visibility(self):
        svc = self.mcp(session={})
        self.store.revoke_workspace(self.ws_canon)
        self.rt.tasks.create("t-vis", "objective", [], self.ws_canon)
        self.assertEqual(svc.get_task_status("t-vis")["error"]["code"], "task_not_found")


class OperatorAuthorizationCliTests(McpCase):
    def run_cli(self, *argv, tty=False, answer="", mcp_overrides=None):
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli_mcp, "interactive", return_value=tty), \
                mock.patch("builtins.input", return_value=answer), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            code = cli_main(["--config", str(self.tmp / "config.json"), "mcp-auth", *argv])
        out = buf.getvalue()
        return code, (json.loads(out) if out.strip() else None)

    def setUp(self):
        super().setUp()
        self.mcp(allow=False)

    def test_allow_workspace_needs_an_interactive_terminal(self):
        code, out = self.run_cli("allow-workspace", self.ws_canon, tty=False)
        self.assertEqual((code, out["error"]), (2, "confirmation_required"))
        self.assertEqual(self.store.workspaces(), [])

    def test_allow_workspace_needs_the_typed_word(self):
        code, out = self.run_cli("allow-workspace", self.ws_canon, tty=True, answer="yes please")
        self.assertEqual(code, 2)
        self.assertEqual(self.store.workspaces(), [])

    def test_allow_then_grant_then_revoke(self):
        code, out = self.run_cli("allow-workspace", self.ws_canon, tty=True, answer="allow")
        self.assertEqual(code, 0)
        self.assertEqual(self.store.workspaces(), [self.ws_canon])
        code, out = self.run_cli("grant", "--workspace", self.ws_canon, "--provider", "cursor", "--max-attempts", "2",
                                 "--minutes", "15", tty=True, answer="grant")
        self.assertEqual(code, 0, out)
        s = out["granted"]
        self.assertEqual((s["providers"], s["mode"], s["max_attempts"]), (["cursor"], "analysis", 2))
        code, out = self.run_cli("revoke")
        self.assertEqual(out["revoked_sessions"], 1)
        code, out = self.run_cli("revoke-workspace", self.ws_canon)
        self.assertEqual(code, 0)

    def test_grant_without_tty_or_confirmation_changes_nothing(self):
        self.store.allow_workspace(self.ws_canon)
        for kwargs in ({"tty": False, "answer": "grant"}, {"tty": True, "answer": "no"}):
            code, out = self.run_cli("grant", "--workspace", self.ws_canon, "--provider", "cursor", **kwargs)
            self.assertEqual(code, 2)
        self.assertEqual(self.store.sessions(), [])

    def test_grant_requires_an_allowlisted_workspace_and_sane_limits(self):
        code, out = self.run_cli("grant", "--workspace", self.ws_canon, "--provider", "cursor", tty=True, answer="grant")
        self.assertEqual((code, out["error"]), (2, "workspace_not_authorized"))
        self.store.allow_workspace(self.ws_canon)
        for extra in (["--minutes", "100000"], ["--max-attempts", "99"], ["--minutes", "0"]):
            code, out = self.run_cli("grant", "--workspace", self.ws_canon, "--provider", "cursor", *extra,
                                     tty=True, answer="grant")
            self.assertEqual(code, 2, extra)
        self.assertEqual(self.store.sessions(), [])

    def test_claude_code_cannot_be_granted(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli("grant", "--workspace", self.ws_canon, "--provider", "claude_code", tty=True, answer="grant")


class SettingsAndFormatterTests(unittest.TestCase):
    def test_defaults_load_and_record_output_limits(self):
        s = load_settings()
        self.assertEqual(s.limit("max_result_chars"), 6000)
        self.assertGreater(s.limit("max_response_chars"), s.limit("max_result_chars"))
        self.assertTrue(s.live_execution_enabled)

    def test_invalid_settings_are_rejected(self):
        for bad in ({"limits": {"max_result_chars": -1}}, {"limits": {"bogus": 1}}, {"bogus": {}},
                    {"authorization": {"default_session_minutes": 500}},
                    {"limits": {"max_result_chars": 90000}}, {"server": {"live_execution_enabled": "yes"}}):
            with self.assertRaises(ConfigError):
                load_settings(None, bad)

    def test_bound_text_reports_truncation(self):
        text, truncated, total = rf.bound_text("a" * 50, 10)
        self.assertEqual((len(text), truncated, total), (10, True, 50))
        self.assertEqual(rf.bound_text("short", 10), ("short", False, 5))

    def test_control_characters_and_secrets_are_stripped(self):
        out = rf.clean_text("ok\x00\x1b[31m sk-ant-api03-FAKEFAKEFAKEFAKEFAKE1234567890 me@example.com")
        self.assertNotIn("\x00", out)
        self.assertNotIn("sk-ant", out)
        self.assertNotIn("me@example.com", out)

    def test_finalize_keeps_safety_fields_when_trimming(self):
        payload = {"blockers": [{"code": "x", "detail": "d" * 50}], "stop_reason": "important",
                   "worker_output": {"content": "w" * 5000, "truncated": False},
                   "rejected_candidates": [{"i": i} for i in range(20)]}
        out = rf.finalize(payload, 1500)
        self.assertEqual(out["stop_reason"], "important")
        self.assertEqual(out["blockers"], payload["blockers"])
        self.assertTrue(out["worker_output"]["truncated"])
        self.assertTrue(out["response_trimmed"])


class StaticSurfaceTests(unittest.TestCase):
    PROTOCOL_FILES = ("service.py", "tools.py", "server.py", "schemas.py")
    FORBIDDEN = ("allow_workspace", "revoke_workspace", "create_session", "grant_session", "revoke_session",
                 "cli_mcp", "confirm_overage", "record_snapshot", "latch_group", "circuits.reset", "subprocess",
                 "os.system", "shell=True", "environ", "approved=True")

    def test_protocol_and_service_code_has_no_operator_or_shell_paths(self):
        for name in self.PROTOCOL_FILES:
            text = (MCP_DIR / name).read_text(encoding="utf-8")
            code = "\n".join(line for line in text.splitlines() if not line.strip().startswith(("#", '"""')))
            for needle in self.FORBIDDEN:
                self.assertNotIn(needle, code, f"{name} contains {needle!r}")

    def test_stdout_is_not_written_by_server_code(self):
        for path in MCP_DIR.glob("*.py"):
            code = path.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"(?<![\w.])print\((?![^)]*file=sys\.stderr)", code), path.name)
            self.assertNotIn("sys.stdout", code, path.name)

    def test_headless_claude_remains_disabled_in_config(self):
        raw = json.loads((ROOT / "config" / "orchestrator.json").read_text(encoding="utf-8"))
        self.assertFalse(raw["providers"]["claude_code"]["headless_execution_enabled"])
        self.assertFalse(raw["policy"]["allow_paid_api_fallback"])
        self.assertEqual(raw["execution"]["allowed_execution_modes"], ["analysis"])
        self.assertEqual(raw["execution"]["max_concurrent_workers"], 1)


if __name__ == "__main__":
    unittest.main()
