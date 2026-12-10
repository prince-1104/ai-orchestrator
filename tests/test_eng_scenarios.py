"""Phase 4E required integration scenarios A-J, run against REAL Git worktrees, REAL Job Objects and FAKE provider
CLIs. No inference, no network, no quota. These prove orchestration behaviour; they say nothing about how the real
Cursor or Antigravity CLIs behave when asked to edit files (that needs the operator canary)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

from orchestrator.engineering import integration
from orchestrator.engineering.lifecycle import ExecutionHandle
from orchestrator.engineering.tasks import Subtask
from tests.eng_fixtures import FAILING, UNIT, EngCase, git, sub


def codes(info) -> set:
    return {v["code"] for v in (info.get("evidence") or {}).get("boundary", {}).get("violations", [])}


class ScenarioA(EngCase):
    def test_authorized_backend_task_runs_in_its_own_worktree_and_passes_verification(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        r = self.run_task("p1.a")
        self.assertTrue(r["ok"] and r["inference_invoked"], r)
        self.assertEqual(self.state("p1.a"), "COMPLETED")
        wt = self.eng.store.get_worktree("p1.a")
        self.assertEqual(wt["branch"], "ai/task-p1.a")
        self.assertNotIn(str(self.repo).lower(), wt["path"].lower().replace(str(self.tmp).lower() + "\\worktrees", ""))
        self.assertTrue(Path(wt["path"], "src", "feature.py").is_file())
        self.assertFalse((self.repo / "src" / "feature.py").exists())                     # application checkout untouched
        self.assertTrue(self.repo_untouched())
        self.assertEqual(git(self.repo, "log", "--oneline", "main").count("\n"), 0)
        branch_files = git(self.repo, "diff", "--name-only", f"{self.base}..ai/task-p1.a").split()
        self.assertEqual(sorted(branch_files), ["src/feature.py", "tests/test_feature.py"])
        v = self.eng.inspect_task("p1.a", "verification")
        self.assertEqual(v["levels"], {"implementation_completed": True, "mechanical_verification_passed": True,
                                       "semantic_review_required": True, "integration_approved": False})
        self.assertEqual(v["verification"]["results"]["commands"][0]["status"], "passed")
        self.assertTrue(v["verification"]["protected_path_compliant"] and v["verification"]["file_boundary_compliant"])
        self.assertIn("semantic review required", " ".join(v["verification"]["remaining_risks"]))
        d = self.eng.inspect_task("p1.a", "diff")
        self.assertEqual(sorted(f["path"] for f in d["diff"]["files"]), ["src/feature.py", "tests/test_feature.py"])
        self.assertNotIn("return 42", json.dumps(d))                                       # no source text returned

    def test_accounting_is_recorded_and_unknown_tokens_stay_unknown(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        self.run_task("p1.a")
        with self.svc._rt().db.read() as c:
            att = [dict(x) for x in c.execute("SELECT * FROM attempts WHERE task_id='p1.a'")]
            res = [dict(x) for x in c.execute("SELECT state FROM reservations WHERE task_id='p1.a'")]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["provider"], "cursor")
        self.assertIsNone(att[0]["input_tokens"])                                          # not fabricated
        self.assertEqual([r["state"] for r in res], ["done"])
        with self.eng.db.read() as c:
            h = c.execute("SELECT status, process_identity FROM eng_handles").fetchone()
        self.assertEqual(h["status"], "EXITED")
        self.assertTrue(h["process_identity"])

    def test_completed_worktree_with_commits_is_preserved_until_integrated(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        self.run_task("p1.a")
        from orchestrator.engineering.worktree import WorktreeError
        with self.assertRaises(WorktreeError) as cm:
            self.eng.wt.remove("p1.a")
        self.assertEqual(cm.exception.code, "worktree_has_unreviewed_changes")
        self.assertTrue(Path(self.eng.store.get_worktree("p1.a")["path"]).is_dir())


class ScenarioB(EngCase):
    def two_tasks(self):
        return [sub("back", allowed_paths=["src/api/**"], preferred_provider="cursor"),
                sub("front", allowed_paths=["src/front.py"], preferred_provider="antigravity")]

    def test_independent_tasks_get_distinct_worktrees_and_disjoint_ownership(self):
        self.eng_setup({"cursor": "w_task", "antigravity": "w_task"}, providers=("cursor", "antigravity"),
                       concurrency=2)
        r = self.submit(subtasks=self.two_tasks())
        self.assertEqual(r["independent_pairs"], [["back", "front"]])
        self.assertEqual(self.eng.sched.dispatchable("p1", 2), ["back", "front"])
        self.run_task("p1.back")
        self.run_task("p1.front")
        self.assertEqual((self.state("p1.back"), self.state("p1.front")), ("COMPLETED", "COMPLETED"))
        a, b = (self.eng.store.get_worktree(t) for t in ("p1.back", "p1.front"))
        self.assertNotEqual(a["path"], b["path"])
        self.assertNotEqual(a["branch"], b["branch"])
        self.assertEqual(self.info("p1.back")["provider"], "cursor")
        self.assertEqual(self.info("p1.front")["provider"], "antigravity")
        self.assertTrue(self.repo_untouched())

    def test_overlapping_ownership_between_independent_tasks_is_rejected_at_submission(self):
        self.eng_setup({"cursor": "w_ok"})
        r = self.eng.submit_plan(self.plan(subtasks=[sub("x", allowed_paths=["src/**"]),
                                                     sub("y", allowed_paths=["src/api/**"])]))
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "plan_invalid")
        self.assertEqual(r["errors"][0]["code"], "conflicting_file_ownership")
        self.assertIsNone(self.eng.store.get_plan("p1"))

    def test_concurrency_limit_one_blocks_a_second_running_writer(self):
        rec = str(self.tmp / "slow.rec")
        self.eng_setup({"cursor": "w_slow", "antigravity": "w_task"}, providers=("cursor", "antigravity"),
                       concurrency=1, records={"cursor": rec})
        self.submit(subtasks=self.two_tasks())
        r = self.eng.dispatch_task("p1.back", "req-slow-0001", dry_run=False)
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.pids(rec))
        r2 = self.eng.dispatch_task("p1.front", "req-fast-0001", dry_run=False, wait_seconds=5)
        self.assertFalse(r2["ok"], r2)
        self.assertEqual(self.state("p1.front"), "READY")
        self.assertIn("concurrency", json.dumps(r2))                                      # reservation refused atomically
        self.eng.cancel_task("p1.back")
        self.assertTrue(self.all_dead(self.pids(rec)))

    def test_concurrency_two_allows_parallel_writers_but_not_a_third(self):
        rec1, rec2 = str(self.tmp / "s1.rec"), str(self.tmp / "s2.rec")
        self.eng_setup({"cursor": "w_slow", "antigravity": "w_slow"}, providers=("cursor", "antigravity"),
                       concurrency=2, records={"cursor": rec1, "antigravity": rec2})
        self.submit(subtasks=self.two_tasks() + [sub("third", allowed_paths=["docs/**"], preferred_provider="cursor")])
        self.assertTrue(self.eng.dispatch_task("p1.back", "req-par-000a", dry_run=False)["ok"])
        self.assertTrue(self.eng.dispatch_task("p1.front", "req-par-000b", dry_run=False)["ok"])
        self.assertEqual(self.eng.registry.live().__len__(), 2)
        self.assertEqual(self.reservations(active_only=True), 2)
        r3 = self.eng.dispatch_task("p1.third", "req-par-000c", dry_run=False)
        self.assertFalse(r3["ok"], r3)
        self.eng.cancel_task("p1.back")
        self.eng.cancel_task("p1.front")
        self.assertTrue(self.all_dead(self.pids(rec1) + self.pids(rec2)))
        self.assertEqual(self.reservations(active_only=True), 0)


class ScenarioC(EngCase):
    def test_dependent_task_waits_and_inherits_the_verified_prerequisite_artifact(self):
        self.eng_setup({"cursor": "w_task", "antigravity": "w_task"}, providers=("cursor", "antigravity"))
        self.submit(subtasks=[
            sub("back", allowed_paths=["src/api/**"], preferred_provider="cursor"),
            sub("front", allowed_paths=["src/front.py"], preferred_provider="antigravity"),
            sub("needs_back", dependencies=["back", "front"], allowed_paths=["src/integration.py"],
                preferred_provider="cursor")])
        d = self.eng.dispatch_task("p1.needs_back", "req-wait-0001", dry_run=False)
        self.assertFalse(d["ok"])
        self.assertEqual(d["blockers"][0]["code"], "task_not_ready")                      # waits for its prerequisites
        self.assertEqual(self.state("p1.needs_back"), "BLOCKED")
        self.run_task("p1.back")
        self.eng.sched.refresh("p1")
        self.assertEqual(self.state("p1.needs_back"), "BLOCKED")                          # still waiting for `front`
        self.run_task("p1.front")
        self.assertEqual(self.state("p1.needs_back"), "READY")
        self.run_task("p1.needs_back")
        self.assertEqual(self.state("p1.needs_back"), "COMPLETED", self.info("p1.needs_back"))
        wt = Path(self.eng.store.get_worktree("p1.needs_back")["path"])
        self.assertTrue((wt / "src" / "api" / "backend.py").is_file())                    # inherited, not stale base code
        self.assertTrue((wt / "src" / "front.py").is_file())
        self.assertFalse((self.repo / "src" / "api").exists())

    def test_dependent_never_starts_from_a_failed_prerequisite(self):
        self.eng_setup({"cursor": "w_task"})
        self.submit(subtasks=[sub("fail_after_write", allowed_paths=["src/feature.py", "tests/**"]),
                              sub("needs_back", dependencies=["fail_after_write"], allowed_paths=["src/integration.py"])])
        self.run_task("p1.fail_after_write")
        self.assertEqual(self.state("p1.fail_after_write"), "REQUIRES_REVIEW")
        self.assertEqual(self.state("p1.needs_back"), "BLOCKED")
        self.assertEqual(self.eng.store.get_worktree("p1.needs_back"), None)
        r = self.eng.dispatch_task("p1.needs_back", "req-dep-00001", dry_run=False)
        self.assertFalse(r["ok"])


class ScenarioD(EngCase):
    def test_protected_file_modification_blocks_the_task_and_preserves_evidence(self):
        self.eng_setup({"cursor": "w_protected"})
        self.submit(subtasks=[sub("a"), sub("b", dependencies=["a"], allowed_paths=["docs/**"])])
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        info = self.info("p1.a")
        self.assertEqual(info["outcome"], "write_boundary_violation")
        self.assertIn("protected_path_modified", codes(info))
        wt = Path(self.eng.store.get_worktree("p1.a")["path"])
        self.assertTrue((wt / ".env").is_file())                                          # evidence preserved
        self.assertNotIn("commit", info)                                                  # nothing committed
        self.assertNotIn("verification", info)                                            # verification never ran
        self.assertEqual(self.state("p1.b"), "BLOCKED")                                   # automatic execution stops
        self.assertTrue(self.eng.inspect_task("p1.a", "diff")["preserved"])
        self.assertTrue(self.repo_untouched())


class BoundaryViolations(EngCase):
    def violation(self, scenario, expect, session_allowed=("src/**", "tests/**"), **sub_kw):
        self.eng_setup({"cursor": scenario}, session_allowed=session_allowed)
        self.submit(subtasks=[sub("a", **sub_kw)])
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW", self.info("p1.a"))
        self.assertIn(expect, codes(self.info("p1.a")))
        self.assertTrue(self.repo_untouched())

    def test_write_outside_allowed_paths(self):
        self.violation("w_outside", "unauthorized_file_creation")

    def test_ignored_file_created(self):
        self.violation("w_ignored", "unauthorized_file_creation")                         # build/ is git-ignored

    def test_unexpected_deletion(self):
        self.violation("w_delete", "unexpected_deletion", session_allowed=("src/**", "tests/**", "README.md"),
                       allowed_paths=["src/**", "tests/**", "README.md"])

    def test_junction_or_symlink(self):
        self.violation("w_symlink", "link_created")

    def test_nested_repository(self):
        self.violation("w_nested_repo", "nested_repository")

    def test_unexpected_binary_artifact(self):
        self.violation("w_binary", "unexpected_binary_artifact")

    def test_expected_binary_artifact_is_allowed(self):
        self.eng_setup({"cursor": "w_binary"})
        self.submit(subtasks=[sub("a", expected_artifacts=["src/blob.bin"])])
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "COMPLETED", self.info("p1.a"))

    def test_git_configuration_tampering(self):
        self.violation("w_githook", "git_configuration_modified")

    def test_main_checkout_modified_while_worker_runs(self):
        self.eng_setup({"cursor": "w_main_modify"})
        self.submit()
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertIn("main_checkout_modified", codes(self.info("p1.a")))

    def test_unsuccessful_mechanical_verification_fails_the_task_without_integration(self):
        self.eng_setup({"cursor": "w_ok"}, profiles={"unit": FAILING})
        self.submit()
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "FAILED")
        v = self.eng.inspect_task("p1.a", "verification")["levels"]
        self.assertTrue(v["implementation_completed"])
        self.assertFalse(v["mechanical_verification_passed"])
        self.assertFalse(v["integration_approved"])

    def test_no_changes_is_not_success(self):
        self.eng_setup({"cursor": "w_nochange"})
        self.submit()
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "FAILED")
        self.assertEqual(self.info("p1.a")["outcome"], "no_changes_produced")


class ScenarioE(EngCase):
    def test_timeout_terminates_the_process_tree_and_preserves_partial_changes(self):
        rec = str(self.tmp / "t.rec")
        self.eng_setup({"cursor": "w_timeout_after_write"}, records={"cursor": rec})
        self.submit(subtasks=[sub("a", max_duration_s=10)])
        r = self.run_task("p1.a", wait=90)
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW", r)
        info = self.info("p1.a")
        self.assertEqual(info["outcome"], "worker_timeout_partial_changes_preserved")
        self.assertTrue(info["evidence"]["timed_out"] and info["evidence"]["termination_confirmed"])
        pids = self.pids(rec)
        self.assertEqual(len(pids), 2)
        self.assertTrue(self.all_dead(pids), "worker and its grandchild must both be gone")
        wt = Path(self.eng.store.get_worktree("p1.a")["path"])
        self.assertTrue((wt / "src" / "feature.py").is_file())                            # partial changes preserved
        self.assertEqual(self.reservations(active_only=True), 0)                          # released after confirmation
        self.assertEqual(self.eng.store.open_blocks(), [])
        self.assertEqual(self.worker_calls(rec), 1)
        self.assertFalse(self.eng.dispatch_task("p1.a", "req-retry-0001", dry_run=False)["ok"])   # never replayed
        self.assertEqual(self.worker_calls(rec), 1)


class ScenarioF(EngCase):
    def test_exhausted_provider_is_replaced_before_any_write_starts(self):
        cr, ar = str(self.tmp / "c.rec"), str(self.tmp / "a.rec")
        self.eng_setup({"cursor": "w_ok", "antigravity": "w_ok"}, providers=("cursor", "antigravity"),
                       records={"cursor": cr, "antigravity": ar})
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18", observed_at="2026-12-09T16:17:00Z")
        self.submit(subtasks=[sub("a", preferred_provider="cursor")])
        d = self.eng.dispatch_task("p1.a", "req-dry-run-1", dry_run=True)
        self.assertEqual(d["would_select"]["provider"], "antigravity", d)
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "COMPLETED", self.info("p1.a"))
        self.assertEqual(self.info("p1.a")["provider"], "antigravity")
        self.assertEqual(self.worker_calls(cr), 0)                                        # no write ever began on cursor
        self.assertEqual(self.worker_calls(ar), 1)

    def test_provider_failing_billing_verification_is_skipped_before_execution(self):
        cr, ar = str(self.tmp / "c.rec"), str(self.tmp / "a.rec")
        self.eng_setup({"cursor": "auth_fail", "antigravity": "w_ok"}, providers=("cursor", "antigravity"),
                       records={"cursor": cr, "antigravity": ar})
        self.submit(subtasks=[sub("a", preferred_provider="cursor")])
        self.run_task("p1.a")
        self.assertEqual(self.info("p1.a")["provider"], "antigravity")
        self.assertEqual(self.worker_calls(cr), 0)

    def test_no_provider_left_means_blocked_not_a_paid_fallback(self):
        self.eng_setup({"cursor": "w_ok"})
        self.snap("cursor_first_party", "monthly", 0, reset_date="2026-12-18", observed_at="2026-12-09T16:17:00Z")
        self.submit(subtasks=[sub("a", preferred_provider="cursor")])
        r = self.run_task("p1.a")
        self.assertFalse(r["ok"], r)
        self.assertFalse(r["inference_invoked"])
        self.assertEqual(self.state("p1.a"), "READY")                                     # nothing was consumed
        self.assertEqual(self.reservations(), 0)
        self.assertIsNone(self.eng.store.get_worktree("p1.a"))


class ScenarioG(EngCase):
    def test_failure_after_changes_never_falls_back_or_replays(self):
        cr, ar = str(self.tmp / "c.rec"), str(self.tmp / "a.rec")
        self.eng_setup({"cursor": "w_fail_after_write", "antigravity": "w_ok"}, providers=("cursor", "antigravity"),
                       records={"cursor": cr, "antigravity": ar})
        self.submit(subtasks=[sub("a", preferred_provider="cursor")])
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertEqual(self.info("p1.a")["outcome"], "provider_failed_after_changes")
        self.assertEqual(self.worker_calls(cr), 1)
        self.assertEqual(self.worker_calls(ar), 0)                                        # no automatic fallback
        wt = Path(self.eng.store.get_worktree("p1.a")["path"])
        self.assertTrue((wt / "src" / "feature.py").is_file())
        again = self.eng.dispatch_task("p1.a", "req-again-0001", dry_run=False)
        self.assertFalse(again["ok"])
        self.assertEqual((self.worker_calls(cr), self.worker_calls(ar)), (1, 0))
        # even the same request id cannot restart it
        self.assertFalse(self.eng.dispatch_task("p1.a", "req-p1-a-1", dry_run=False)["ok"])
        self.assertEqual((self.worker_calls(cr), self.worker_calls(ar)), (1, 0))


class ScenarioH(EngCase):
    def test_conflicting_independent_patches_block_integration(self):
        self.eng_setup({"cursor": "w_task", "antigravity": "w_task"}, providers=("cursor", "antigravity"))
        # Bypass submission-time validation to simulate a plan whose ownership declarations were wrong.
        subs = [Subtask.from_dict("p1", dict(sub("conflict_a", allowed_paths=["src/shared.py"], preferred_provider="cursor"))),
                Subtask.from_dict("p1", dict(sub("conflict_b", allowed_paths=["src/shared.py"], preferred_provider="antigravity")))]
        self.eng.store.create_plan("p1", self.repo_canon, self.base, {}, subs)
        self.eng.sched.refresh("p1")
        self.run_task("p1.conflict_a")
        self.run_task("p1.conflict_b")
        self.assertEqual((self.state("p1.conflict_a"), self.state("p1.conflict_b")), ("COMPLETED", "COMPLETED"))
        p = self.eng.propose_integration("p1")
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["status"], "BLOCKED_CONFLICTS")
        self.assertEqual(p["potential_conflicts"][0]["paths"], ["src/shared.py"])
        with self.assertRaises(integration.IntegrationError) as cm:
            integration.approve(self.eng.store, self.clock, p["proposal_id"])
        self.assertEqual(cm.exception.code, "proposal_not_approvable")
        self.assertTrue(self.repo_untouched())

    def test_target_branch_moved_into_conflict(self):
        self.eng_setup({"cursor": "w_task"})
        self.submit(subtasks=[sub("conflict_a", allowed_paths=["src/shared.py"])])
        self.run_task("p1.conflict_a")
        (self.repo / "src" / "shared.py").write_text("VALUE = 'user'\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "user work")
        p = self.eng.propose_integration("p1")
        self.assertEqual(p["status"], "BLOCKED_CONFLICTS")
        self.assertIn("<target>", p["potential_conflicts"][0]["between"])
        self.assertIn("moved", " ".join(p["outstanding_risks"]))


class ScenarioI(EngCase):
    def completed_plan(self):
        self.eng_setup({"cursor": "w_task", "antigravity": "w_task"}, providers=("cursor", "antigravity"))
        self.submit(subtasks=[sub("back", allowed_paths=["src/api/**"], preferred_provider="cursor"),
                              sub("front", allowed_paths=["src/front.py"], preferred_provider="antigravity"),
                              sub("needs_back", dependencies=["back", "front"], allowed_paths=["src/integration.py"],
                                  preferred_provider="cursor")])
        for t in ("back", "front", "needs_back"):
            self.run_task(f"p1.{t}")

    def test_proposal_is_generated_and_the_application_branch_is_unchanged(self):
        self.completed_plan()
        head = git(self.repo, "rev-parse", "HEAD")
        p = self.eng.propose_integration("p1")
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["status"], "READY_FOR_OPERATOR_REVIEW")
        self.assertFalse(p["integration_approved"])
        self.assertFalse(p["application_branch_modified"])
        self.assertEqual(p["dependency_order"], ["back", "front", "needs_back"])
        self.assertEqual({t["task_id"] for t in p["tasks"]}, {"p1.back", "p1.front", "p1.needs_back"})
        self.assertTrue(all(t["mechanical_verification_passed"] and t["semantic_review_required"] for t in p["tasks"]))
        self.assertEqual(p["base_commit"], self.base)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertTrue(self.repo_untouched())
        self.assertFalse((self.repo / "src" / "api").exists())

    def test_incomplete_plan_cannot_be_proposed(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        r = self.eng.propose_integration("p1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "plan_not_complete")

    def test_apply_requires_explicit_operator_approval_and_revalidates_the_target(self):
        self.completed_plan()
        p = self.eng.propose_integration("p1")
        pid = p["proposal_id"]
        wt = self.eng.wt
        with self.assertRaises(integration.IntegrationError) as cm:
            integration.apply(self.eng.store, wt, self.clock, pid)
        self.assertEqual(cm.exception.code, "not_approved")
        integration.approve(self.eng.store, self.clock, pid)
        (self.repo / "mine.txt").write_text("user work in progress", encoding="utf-8")     # a user modification
        with self.assertRaises(integration.IntegrationError) as cm:
            integration.apply(self.eng.store, wt, self.clock, pid)
        self.assertEqual(cm.exception.code, "target_dirty")
        self.assertEqual((self.repo / "mine.txt").read_text(encoding="utf-8"), "user work in progress")   # preserved
        (self.repo / "mine.txt").unlink()
        git(self.repo, "checkout", "-q", "-b", "other")
        with self.assertRaises(integration.IntegrationError) as cm:
            integration.apply(self.eng.store, wt, self.clock, pid)
        self.assertEqual(cm.exception.code, "target_branch_changed")
        git(self.repo, "checkout", "-q", "main")
        out = integration.apply(self.eng.store, wt, self.clock, pid)
        self.assertEqual(out["applied"], ["p1.back", "p1.front", "p1.needs_back"])
        self.assertTrue((self.repo / "src" / "api" / "backend.py").is_file())
        self.assertTrue((self.repo / "src" / "integration.py").is_file())
        self.assertEqual(git(self.repo, "remote"), "")                                    # nothing pushed (no remote)
        self.assertEqual(integration.get(self.eng.store, pid)["status"], "APPLIED")
        with self.assertRaises(integration.IntegrationError):                              # one-shot
            integration.apply(self.eng.store, wt, self.clock, pid)


class ScenarioJ(EngCase):
    def test_client_disconnect_terminates_workers_and_reconciles_state(self):
        rec = str(self.tmp / "j.rec")
        self.eng_setup({"cursor": "w_slow"}, records={"cursor": rec})
        self.submit()
        self.assertTrue(self.eng.dispatch_task("p1.a", "req-disc-0001", dry_run=False)["ok"])
        pids = self.pids(rec)
        self.assertEqual(len(pids), 2)
        self.assertEqual(self.reservations(active_only=True), 1)
        out = self.eng.shutdown("client_disconnect")
        self.assertEqual(out["still_running"], [])
        self.assertTrue(self.all_dead(pids))
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertEqual(self.info("p1.a")["outcome"], "interrupted:client_disconnect")
        self.assertEqual(self.reservations(active_only=True), 0)
        self.assertEqual(self.eng.store.open_blocks(), [])
        self.assertTrue((Path(self.eng.store.get_worktree("p1.a")["path"]) / "src" / "feature.py").is_file())
        self.assertEqual(self.worker_calls(rec), 1)
        self.assertFalse(self.eng.dispatch_task("p1.a", "req-disc-0002", dry_run=False)["ok"])
        self.assertEqual(self.worker_calls(rec), 1)

    def test_operator_cancel_is_cancelled_not_review(self):
        rec = str(self.tmp / "c.rec")
        self.eng_setup({"cursor": "w_slow"}, records={"cursor": rec})
        self.submit(subtasks=[sub("a"), sub("b", dependencies=["a"], allowed_paths=["docs/**"])])
        self.eng.dispatch_task("p1.a", "req-cancel-001", dry_run=False)
        pids = self.pids(rec)
        r = self.eng.cancel_task("p1.a")
        self.assertTrue(r["ok"] and r["cancel_requested"], r)
        self.assertEqual(self.state("p1.a"), "CANCELLED")
        self.assertTrue(self.all_dead(pids))
        self.assertEqual(self.state("p1.b"), "CANCELLED")                                  # cancellation propagates
        self.assertEqual(self.reservations(active_only=True), 0)

    def test_orchestrator_crash_is_recovered_without_replay(self):
        rec = str(self.tmp / "k.rec")
        self.eng_setup({"cursor": "w_slow"}, records={"cursor": rec})
        self.submit()
        self.eng.dispatch_task("p1.a", "req-crash-0001", dry_run=False)
        pids = self.pids(rec)
        from orchestrator.engineering.service import EngineeringService
        successor = EngineeringService(self.svc, profiles={"unit": UNIT}, worktree_root=self.tmp / "worktrees")
        successor.recover()                                                              # new process, no live handle
        self.assertTrue(self.all_dead(pids))
        self.eng.wait("p1.a", 30)
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")                          # never COMPLETED / READY
        # either the successor or the (still attached) old runner records it first; both are interruptions
        self.assertIn(successor.store.get_task("p1.a")["info"]["outcome"],
                      ("interrupted_owner_gone", "provider_failed_after_changes"))
        self.assertEqual(self.reservations(active_only=True), 0)
        self.assertEqual(self.worker_calls(rec), 1)
        self.assertFalse(successor.dispatch_task("p1.a", "req-crash-0002", dry_run=False)["ok"])
        self.assertEqual(self.worker_calls(rec), 1)

    def test_unconfirmed_termination_blocks_capacity_until_the_operator_reconciles(self):
        rec = str(self.tmp / "u.rec")
        self.eng_setup({"cursor": "w_slow"}, records={"cursor": rec})
        self.submit(subtasks=[sub("a"), sub("b", allowed_paths=["docs/**"])])
        real = ExecutionHandle.terminate
        calls = {"n": 0}

        def fake_terminate(handle):
            calls["n"] += 1
            if calls["n"] == 1:
                real(handle)                       # the tree is really killed, but we report it as unconfirmed
                return False
            return real(handle)
        with mock.patch.object(ExecutionHandle, "terminate", fake_terminate):
            self.eng.dispatch_task("p1.a", "req-unc-00001", dry_run=False)
            self.pids(rec)
            self.eng.cancel_task("p1.a")
            self.eng.wait("p1.a", 30)
        self.assertEqual(self.state("p1.a"), "REQUIRES_REVIEW")
        self.assertEqual(self.info("p1.a")["outcome"], "termination_unconfirmed")
        blocks = self.eng.store.open_blocks()
        self.assertEqual(len(blocks), 1)
        self.assertEqual(self.reservations(active_only=True), 1)                           # reservation NOT released
        r = self.eng.dispatch_task("p1.b", "req-unc-00002", dry_run=False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["blockers"][0]["code"], "capacity_blocked")
        self.eng.store.reconcile_block(blocks[0]["block_id"])
        self.assertEqual(self.eng.store.open_blocks(), [])
        self.assertNotIn("capacity_blocked", json.dumps(self.eng.dispatch_task("p1.b", "req-unc-00003", dry_run=True)))


class StaleBaseAndRepo(EngCase):
    def test_stale_base_commit_blocks_dispatch_and_dry_run_says_why(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        (self.repo / "later.txt").write_text("x", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "moved on")
        d = self.eng.dispatch_task("p1.a", "req-stale-0001", dry_run=True)
        self.assertIn("stale_base_commit", [b["code"] for b in d["blockers"]])
        r = self.run_task("p1.a")
        self.assertFalse(r["ok"])
        self.assertFalse(r["inference_invoked"])
        self.assertEqual(self.state("p1.a"), "READY")
        self.assertIsNone(self.eng.store.get_worktree("p1.a"))

    def test_unauthorized_non_repo_and_subdirectory_are_rejected(self):
        self.eng_setup({"cursor": "w_ok"})
        stranger = self.tmp / "stranger"
        stranger.mkdir()
        git(stranger, "init", "-q", "-b", "main")
        r = self.eng.submit_plan({"plan_id": "px", "workspace": str(stranger), "subtasks": [sub("a")]})
        self.assertEqual(r["error"]["code"], "workspace_not_authorized")
        plain = self.tmp / "plain"
        plain.mkdir()
        self.store.allow_workspace(str(plain.resolve()))
        r = self.eng.submit_plan({"plan_id": "py", "workspace": str(plain), "subtasks": [sub("a")]})
        self.assertEqual(r["error"]["code"], "not_a_repository")
        r = self.eng.submit_plan({"plan_id": "pz", "workspace": str(self.repo / "src"), "subtasks": [sub("a")]})
        self.assertIn(r["error"]["code"], ("workspace_not_authorized", "not_repository_root"))
        for bad in ("\\\\server\\share\\repo", "..\\x", "relative/repo"):
            self.assertFalse(self.eng.submit_plan({"plan_id": "pq", "workspace": bad, "subtasks": [sub("a")]})["ok"])

    def test_dirty_checkout_is_reported_never_touched_and_invisible_to_workers(self):
        self.eng_setup({"cursor": "w_ok"})
        (self.repo / "README.md").write_text("# edited by the user\n", encoding="utf-8")
        (self.repo / "scratch.txt").write_text("untracked", encoding="utf-8")
        r = self.submit()
        self.assertEqual(r["repository_dirty_files"], 2)
        self.assertTrue(any("uncommitted" in w for w in r["warnings"]))
        self.run_task("p1.a")
        self.assertEqual(self.state("p1.a"), "COMPLETED")
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "# edited by the user\n")
        self.assertEqual((self.repo / "scratch.txt").read_text(encoding="utf-8"), "untracked")
        wt = Path(self.eng.store.get_worktree("p1.a")["path"])
        self.assertEqual((wt / "README.md").read_text(encoding="utf-8"), "# app\n")
        self.assertFalse((wt / "scratch.txt").exists())
        self.assertEqual(git(self.repo, "stash", "list"), "")                              # never stashed

    def test_duplicate_worktree_and_branch_are_refused(self):
        from orchestrator.engineering.worktree import WorktreeError
        self.eng_setup({"cursor": "w_ok"})
        repo = self.eng.wt.validate_repo(self.repo_canon)
        self.eng.wt.create("t.one", repo, self.base)
        with self.assertRaises(WorktreeError) as cm:
            self.eng.wt.create("t.one", repo, self.base)
        self.assertEqual(cm.exception.code, "worktree_exists")
        git(self.repo, "branch", "ai/task-t.two")
        with self.assertRaises(WorktreeError) as cm:
            self.eng.wt.create("t.two", repo, self.base)
        self.assertEqual(cm.exception.code, "branch_exists")
        with self.assertRaises(WorktreeError) as cm:
            self.eng.wt.create("t.three", repo, "deadbeef")
        self.assertEqual(cm.exception.code, "base_commit_unknown")
        for bad in ("x/../y", "..", "x.lock"):
            with self.assertRaises(WorktreeError):
                self.eng.wt.create(bad, repo, self.base)

    def test_plan_ids_are_immutable_and_resubmission_is_idempotent(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        again = self.eng.submit_plan(self.plan())
        self.assertTrue(again["ok"] and again["idempotent_replay"])
        changed = self.eng.submit_plan(self.plan(subtasks=[sub("a", objective="something else")]))
        self.assertEqual(changed["error"]["code"], "plan_id_in_use")

    def test_plan_validation_errors_are_precise(self):
        self.eng_setup({"cursor": "w_ok"})
        r = self.eng.submit_plan(self.plan(subtasks=[sub("a", dependencies=["b"]), sub("b", dependencies=["a"])]))
        self.assertEqual(r["errors"][0]["code"], "dependency_cycle")
        r = self.eng.submit_plan(self.plan(subtasks=[sub("a", verification_profile="made-up")]))
        self.assertEqual(r["errors"][0]["code"], "unknown_verification_profile")
        r = self.eng.submit_plan(self.plan(subtasks=[sub("a", allowed_paths=[".env"])]))
        self.assertEqual(r["errors"][0]["code"], "allowed_path_is_protected")
        r = self.eng.submit_plan(self.plan(subtasks=[sub("a", dependencies=["ghost"])]))
        self.assertEqual(r["errors"][0]["code"], "unknown_dependency")
        r = self.eng.submit_plan(self.plan(subtasks=[sub("a"), sub("a")]))
        self.assertEqual(r["errors"][0]["code"], "duplicate_subtask_id")
        r = self.eng.submit_plan(self.plan(base_commit="0" * 40))
        self.assertEqual(r["error"]["code"], "base_commit_unknown")
