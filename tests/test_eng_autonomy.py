"""Phase 4F autonomous mode: corrections, preauthorized dev-branch integration, expiry/revocation, operator launcher.
Real Git and processes, FAKE providers."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

from orchestrator import cli_mcp
from orchestrator.engineering import autonomy
from orchestrator.engineering.verify import VerificationCommand, VerificationProfile
from orchestrator.mcp_server.authorization import AuthorizationDenied

from tests.eng_fixtures import FAILING, EngCase, git, sub

FIXABLE = VerificationProfile("unit", "passes once the feature is fixed", (
    VerificationCommand("tests", "test", ("{python}", "-c",
                        "import sys; sys.exit(0 if 'FIXED' in open('src/feature.py').read() else 3)"), 60.0),
), {})
DEV = "ai-dev/work"


class Corrections(EngCase):
    def start(self, scenario="w_fix", corrections=1, profile=FIXABLE, **kw):
        self.rec = str(self.tmp / "w.rec")
        self.eng_setup({"cursor": scenario}, records={"cursor": self.rec}, profiles={"unit": profile}, **kw)
        if corrections:
            autonomy.record(self.eng.store, session_id=self.session["session_id"], repo=self.repo_canon,
                            dev_branch=None, max_corrections=corrections)
        self.submit()
        self.run_task("p1.a")

    def attempts_used(self):
        return self.eng.auth.sessions()[0]["attempts_used"]

    def test_one_correction_fixes_a_failing_test(self):
        self.start()
        self.assertEqual(self.state("p1.a"), "COMPLETED", self.info("p1.a"))
        self.assertEqual((self.worker_calls(self.rec), self.attempts_used()), (2, 2))
        self.assertEqual(self.info("p1.a")["corrections"], 1)
        self.assertTrue(self.repo_untouched())

    def test_corrections_are_bounded(self):
        self.start(profile=FAILING)
        self.assertEqual(self.state("p1.a"), "FAILED")
        self.assertEqual(self.worker_calls(self.rec), 2)

    def test_no_correction_without_preauthorization(self):
        self.start(corrections=0)
        self.assertEqual((self.state("p1.a"), self.worker_calls(self.rec)), ("FAILED", 1))

    def test_correction_may_not_edit_existing_tests(self):
        self.start("w_weaken", session_allowed=("src/**", "tests/**"))
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertEqual(self.info("p1.a")["outcome"], "correction_modified_existing_tests")

    def test_exhausted_budget_stops_without_a_second_worker(self):
        self.start(max_attempts=1)
        self.assertEqual((self.state("p1.a"), self.worker_calls(self.rec)), ("FAILED", 1))
        self.assertEqual(self.info("p1.a")["correction_refused"], "write_session_attempts_exhausted")


class DevIntegration(EngCase):
    def start(self, subtasks=None, *, record=True, scenario="w_task", **kw):
        self.eng_setup({"cursor": scenario}, **kw)
        git(self.repo, "branch", DEV, self.base)
        if record:
            autonomy.record(self.eng.store, session_id=self.session["session_id"], repo=self.repo_canon,
                            dev_branch=DEV, max_corrections=0)
        subtasks = subtasks or [sub("back", allowed_paths=["src/api/**"]),
                                sub("needs_back", dependencies=["back"], allowed_paths=["src/integration.py"])]
        self.submit(subtasks=subtasks)
        for s in subtasks:
            self.run_task(f"p1.{s['subtask_id']}")
            self.assertEqual(self.state(f"p1.{s['subtask_id']}"), "COMPLETED", self.info(f"p1.{s['subtask_id']}"))

    def head(self, ref):
        return git(self.repo, "rev-parse", ref)

    def test_verified_plan_reaches_only_the_dev_branch(self):
        self.start()
        r = self.eng.propose_integration("p1")
        done = r["preauthorized_integration"]
        self.assertTrue(done["applied"], r)
        self.assertEqual(r["status"], "INTEGRATED_DEV")
        self.assertEqual(done["merged"], ["p1.back"] * ("p1.back" in done["merged"]) + ["p1.needs_back"])
        self.assertIn("src/api/backend.py", git(self.repo, "ls-tree", "-r", "--name-only", DEV))
        self.assertIn("src/integration.py", git(self.repo, "ls-tree", "-r", "--name-only", DEV))
        self.assertEqual(self.head("main"), self.base)
        self.assertTrue(self.repo_untouched())
        again = self.eng.propose_integration("p1")["preauthorized_integration"]
        self.assertEqual((again["applied"], again["merged"]), (True, []))

    def refused(self, reason):
        before = self.head(DEV)
        done = self.eng.propose_integration("p1")["preauthorized_integration"]
        self.assertEqual((done["applied"], done["reason"]), (False, reason), done)
        self.assertEqual(self.head(DEV), before)

    def test_revoked_session_cannot_integrate(self):
        self.start()
        self.eng.auth.revoke()
        self.refused("authorization_ended")

    def test_checked_out_dev_branch_is_refused(self):
        self.start()
        git(self.repo, "checkout", "-q", DEV)
        self.refused("dev_branch_checked_out")

    def test_moved_task_branch_is_refused(self):
        self.start()
        git(self.eng.store.get_worktree("p1.back")["path"], "commit", "-q", "--allow-empty", "-m", "later")
        self.refused("task_branch_moved")

    PROTECTS_PREREQ = [sub("back", allowed_paths=["src/api/**"]),
                       sub("needs_back", dependencies=["back"], allowed_paths=["src/integration.py"],
                           protected_paths=["src/api/**"])]

    def test_dependent_task_may_protect_files_it_inherits(self):
        self.start(self.PROTECTS_PREREQ)
        done = self.eng.propose_integration("p1")["preauthorized_integration"]
        self.assertTrue(done["applied"], done)
        self.assertIn("src/api/backend.py", git(self.repo, "ls-tree", "-r", "--name-only", DEV))

    def test_a_tasks_own_changes_are_still_checked_against_its_protected_paths(self):
        self.start(self.PROTECTS_PREREQ)
        self.eng.store.update_worktree("p1.needs_back", head_commit=self.base)   # inherited files now count as own
        self.refused("path_not_authorized")

    def test_task_commit_not_built_on_its_recorded_start_is_refused(self):
        self.start()
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "unrelated")       # not an ancestor of any task
        self.eng.store.update_worktree("p1.needs_back", head_commit=self.head("HEAD"))
        self.refused("task_start_unknown")

    def test_without_preauthorization_the_operator_flow_is_unchanged(self):
        self.start(record=False)
        r = self.eng.propose_integration("p1")
        self.assertNotIn("preauthorized_integration", r)
        self.assertEqual(r["status"], "READY_FOR_OPERATOR_REVIEW")
        self.assertEqual(self.head(DEV), self.base)

    def test_tasks_that_fail_only_when_combined_never_reach_the_dev_branch(self):
        clash = VerificationProfile("unit", "front and back clash", (
            VerificationCommand("t", "test", ("{python}", "-c", "import os,sys; sys.exit(os.path.exists('src/front.py') "
                                "and os.path.exists('src/api/backend.py'))"), 60.0),), {})
        self.start([sub("back", allowed_paths=["src/api/**"]), sub("front", allowed_paths=["src/front.py"])],
                   profiles={"unit": clash})
        self.refused("merged_verification_failed")

    def test_only_ai_dev_branches_are_accepted(self):
        self.eng_setup({"cursor": "w_ok"})
        for bad in ("main", "master", "release/1", "ai-dev/../main", "refs/heads/main", ""):
            with self.assertRaises(autonomy.AutonomyError, msg=bad):
                autonomy.validate_dev_branch(self.repo, bad)


class ExpiryAndRevocation(EngCase):
    def test_ending_the_session_stops_a_running_worker(self):
        rec = str(self.tmp / "slow.rec")
        self.eng_setup({"cursor": "w_slow"}, records={"cursor": rec})
        self.submit()
        self.assertTrue(self.eng.dispatch_task("p1.a", "req-slow-0001", dry_run=False)["ok"])
        pids = self.pids(rec)
        self.eng.auth.revoke()
        self.eng.wait("p1.a", 45)
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertEqual(self.info("p1.a")["outcome"], "interrupted:authorization_ended")
        self.assertTrue(self.all_dead(pids))
        self.assertEqual(self.reservations(active_only=True), 0)

    def test_no_analysis_attempt_starts_as_the_session_expires(self):
        self.mcp()
        self.grant(minutes=0.1)
        r = self.live()
        self.assertEqual(r["error"]["code"], "session_expired", r)
        self.assertEqual(self.reservations(), 0)

    def test_plan_scope_in_an_analysis_session(self):
        self.mcp()
        self.grant(task_ids=["feat", "feat.*"])
        for ok in ("feat", "feat.review"):
            self.assertTrue(self.svc.auth.require_live(self.ws_canon, ok))
        for bad in ("feature", "other.review"):
            with self.assertRaises(AuthorizationDenied):
                self.svc.auth.require_live(self.ws_canon, bad)


class Launcher(EngCase):
    def setup_cli(self, *, live=True, **kw):
        self.eng_setup({"cursor": "w_ok"}, session=False, **kw)
        profiles = self.tmp / "verify.json"
        profiles.write_text(json.dumps({"profiles": {"unit": {"commands": [{"id": "t", "argv": ["{python}", "-V"]}]}}}),
                            encoding="utf-8")
        self.mcp_json = self.tmp / "mcp.json"
        self.mcp_json.write_text(json.dumps({"engineering": {"live_write_enabled": live, "max_write_concurrency": 2,
                                                            "verification_config": str(profiles)}}), encoding="utf-8")

    def launch(self, *extra, answer="autonomous", tty=True, base=True):
        import argparse

        parser = argparse.ArgumentParser()
        cli_mcp.register(parser.add_subparsers())
        argv = ["mcp-auth", "--mcp-config", str(self.mcp_json), "autonomous", "--workspace", self.repo_canon,
                "--minutes", "30", "--provider", "cursor"]
        if base:
            argv += ["--budget", "4", "--concurrency", "2", "--allow-path", "src/**", "--profile", "unit",
                     "--dev-branch", DEV]
        args = parser.parse_args(argv + list(extra))
        out = io.StringIO()
        with mock.patch.object(cli_mcp, "interactive", return_value=tty), \
                mock.patch("builtins.input", return_value=answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli_mcp.cmd_mcp_auth(self.config, args)
        return code, out.getvalue()

    def created(self):
        return (len(self.eng.auth.sessions()), len(self.store.sessions()),
                autonomy.ref_head(self.repo, DEV) is not None)

    def test_one_confirmation_creates_the_whole_session(self):
        self.setup_cli()
        code, out = self.launch("--task-id", "p1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.created(), (1, 1, True))
        session = self.eng.auth.sessions()[0]
        self.assertEqual((session["max_attempts"], session["max_concurrency"]), (4, 2))
        self.assertEqual(autonomy.get(self.eng.store, session["session_id"])["dev_branch"], DEV)
        self.assertEqual(self.store.sessions()[0]["task_ids"], ["p1", "p1.*"])
        code, out = self.launch()
        self.assertIn("session_already_active", out)

    def test_refusals_create_nothing(self):
        self.setup_cli()
        for expect, extra, kw in (("confirmation_required", (), {"tty": False}),
                                  ("confirmation_required", (), {"answer": "yes"}),
                                  ("dev_branch_invalid", ("--dev-branch", "main"), {}),
                                  ("too_many_attempts", ("--budget", "99"), {}),
                                  ("session_too_long", ("--minutes", "999"), {}),
                                  ("unknown_verification_profile", ("--profile", "nope"), {})):
            code, out = self.launch(*extra, **kw)
            self.assertEqual(code, 2, expect)
            self.assertIn(expect, out)
            self.assertEqual(self.created(), (0, 0, False), expect)

    def test_writing_needs_the_canaries(self):
        self.setup_cli(canary=False)
        self.assertIn("write_canary_missing", self.launch()[1])
        self.assertEqual(self.created(), (0, 0, False))

    def test_analysis_only_works_while_writing_is_disabled(self):
        self.setup_cli(live=False)
        self.assertIn("live_write_disabled", self.launch()[1])
        code, out = self.launch("--analysis-only", base=False)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.created(), (0, 1, False))


if __name__ == "__main__":
    unittest.main()
