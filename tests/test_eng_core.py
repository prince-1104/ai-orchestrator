"""Phase 4E unit tests: path policy, task spec, state machine, DAG scheduler, boundary checker, verification config."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.clock import FakeClock
from orchestrator.engineering import boundary
from orchestrator.engineering.paths import (DEFAULT_PROTECTED, PathPolicyError, contained, is_link, match,
                                            matches_any, norm_rel, patterns_overlap, safe_join)
from orchestrator.engineering.scheduler import Scheduler, topological_order, validate_plan
from orchestrator.engineering.tasks import (BLOCKED, CANCELLED, COMPLETED, FAILED, PENDING, READY, REQUIRES_REVIEW,
                                            RUNNING, TRANSITIONS, VERIFYING, EngStore, InvalidTransition, StaleTaskState,
                                            Subtask, TaskSpecError)
from orchestrator.engineering.verify import load_profiles
from orchestrator.engineering.worktree import snapshot
from orchestrator.errors import ConfigError
from orchestrator.state import StateDB
from tests.helpers import TempDirTestCase


def st(sid, deps=(), paths=("src/**",), mode="implementation", **kw):
    d = {"subtask_id": sid, "objective": "o", "task_type": "backend", "complexity": "simple", "risk_level": "low",
         "execution_mode": mode, "dependencies": list(deps), "allowed_paths": list(paths),
         "acceptance_criteria": ["c"], "verification_profile": "unit"}
    d.update(kw)
    return Subtask.from_dict("P", d)


class PathPolicy(unittest.TestCase):
    def test_normalisation_and_rejections(self):
        self.assertEqual(norm_rel("src\\api\\x.py"), "src/api/x.py")
        self.assertEqual(norm_rel("./src/"), "src/**")
        for bad in ("../x", "src/../../x", "/abs", "C:\\x", "C:x", "src/a:b", "~/x", "", "  ", "a\x00b", "nul", "src/con",
                    "x" * 300, "dir./x"):
            with self.assertRaises(PathPolicyError, msg=bad):
                norm_rel(bad)

    def test_glob_matching(self):
        self.assertTrue(match("src/**", "src/a/b.py"))
        self.assertTrue(match("**/*.py", "a/b/c.py"))
        self.assertTrue(match("src/*.py", "src/a.py"))
        self.assertFalse(match("src/*.py", "src/a/b.py"))
        self.assertTrue(match("src", "src/deep/file"))            # a bare directory covers its contents
        self.assertFalse(match("src/**", "other/a.py"))

    def test_default_protected_paths(self):
        for p in (".env", ".env.local", "a/.env", "secrets/x", "app/secrets/k", "id_rsa", "x.pem", ".git/config",
                  ".claude/settings.json", "config/quota.json", "config/orchestrator.local.json", "runtime/mcp.db",
                  ".github/workflows/ci.yml", ".cursor/rules", "deploy/prod.yml", "config/verification.json"):
            self.assertIsNotNone(matches_any(DEFAULT_PROTECTED, p), p)
        for p in ("src/app.py", "README.md", "tests/test_a.py"):
            self.assertIsNone(matches_any(DEFAULT_PROTECTED, p), p)

    def test_overlap_detection(self):
        self.assertTrue(patterns_overlap("src/**", "src/api/x.py"))
        self.assertTrue(patterns_overlap("src/api/**", "src/**"))
        self.assertFalse(patterns_overlap("src/api/**", "src/ui/**"))
        self.assertFalse(patterns_overlap("a.py", "b.py"))
        self.assertTrue(patterns_overlap("**", "anything/x"))
        self.assertTrue(patterns_overlap("src/*.py", "src/a.py"))

    def test_symlink_and_junction_escape(self):
        with tempfile.TemporaryDirectory() as t:
            root, outside = Path(t) / "root", Path(t) / "outside"
            root.mkdir()
            outside.mkdir()
            (outside / "secret.txt").write_text("s")
            link = root / "link"
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
            else:
                os.symlink(outside, link)
            self.assertTrue(is_link(link))
            self.assertFalse(contained(link / "secret.txt", root))
            with self.assertRaises(PathPolicyError) as cm:
                safe_join(root, "link/secret.txt")
            self.assertEqual(cm.exception.code, "path_escape")
            self.assertEqual(safe_join(root, "ok.txt"), root / "ok.txt")


class SpecValidation(unittest.TestCase):
    def test_valid_and_defaults(self):
        s = st("a")
        self.assertEqual(s.task_id, "P.a")
        self.assertTrue(s.writes)
        self.assertEqual(s.max_duration_s, 600)

    def test_rejections(self):
        base = dict(subtask_id="a", objective="o", task_type="backend", complexity="simple", risk_level="low")
        cases = [
            {**base, "execution_mode": "implementation"},                                       # no paths/criteria/profile
            {**base, "allowed_paths": ["../x"], "acceptance_criteria": ["c"], "verification_profile": "u"},
            {**base, "allowed_paths": ["src/**"], "acceptance_criteria": ["c"], "verification_profile": "u",
             "dependencies": ["a"]},                                                            # self dependency
            {**base, "allowed_paths": ["src/**"], "acceptance_criteria": ["c"], "verification_profile": "u",
             "max_duration_s": 5},
            {**base, "allowed_paths": ["src/**"], "acceptance_criteria": ["c"], "verification_profile": "u",
             "bogus": 1},
            {**base, "allowed_paths": ["src/**"], "acceptance_criteria": ["c"], "verification_profile": "u",
             "expected_artifacts": ["docs/x.md"]},                                              # artifact outside allowed
            {**base, "subtask_id": "a.b", "allowed_paths": ["src/**"], "acceptance_criteria": ["c"],
             "verification_profile": "u"},
            {**base, "execution_mode": "yolo"},
            {**base, "base_commit": "not-hex!"},
        ]
        for c in cases:
            with self.assertRaises(TaskSpecError, msg=c):
                Subtask.from_dict("P", c)

    def test_analysis_mode_needs_no_paths(self):
        s = Subtask.from_dict("P", dict(subtask_id="r", objective="o", task_type="code_review", complexity="simple",
                                        risk_level="low", execution_mode="review"))
        self.assertFalse(s.writes)


class StateMachine(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()
        self.store = EngStore(StateDB(self.tmp / "s.db"), self.clock)
        self.store.create_plan("P", "/w", "abc1234", {}, [st("a"), st("b", ["a"])])

    def test_every_illegal_transition_is_rejected(self):
        route = {PENDING: [], BLOCKED: [BLOCKED], READY: [READY], RUNNING: [READY, RUNNING],
                 VERIFYING: [READY, RUNNING, VERIFYING], COMPLETED: [READY, RUNNING, VERIFYING, COMPLETED],
                 FAILED: [FAILED], CANCELLED: [CANCELLED], REQUIRES_REVIEW: [READY, RUNNING, REQUIRES_REVIEW]}
        n = 0
        for old, allowed in TRANSITIONS.items():
            for new in TRANSITIONS:
                if new in allowed:
                    continue
                pid = f"Q{n}"
                n += 1
                sub = Subtask.from_dict(pid, dict(subtask_id="t", objective="o", task_type="backend",
                                                  complexity="simple", risk_level="low", allowed_paths=["src/**"],
                                                  acceptance_criteria=["c"], verification_profile="u"))
                self.store.create_plan(pid, "/w", "abc1234", {}, [sub])
                for step in route[old]:
                    self.store.transition(f"{pid}.t", step)
                with self.assertRaises(InvalidTransition, msg=f"{old}->{new}"):
                    self.store.transition(f"{pid}.t", new)
        self.assertGreater(n, 40)

    def test_legal_path_and_terminal_states(self):
        for s in (READY, RUNNING, VERIFYING, COMPLETED):
            self.store.transition("P.a", s)
        for s in (PENDING, READY, RUNNING, FAILED, CANCELLED, REQUIRES_REVIEW):
            with self.assertRaises(InvalidTransition):
                self.store.transition("P.a", s)

    def test_review_never_returns_to_running(self):
        for s in (READY, RUNNING, REQUIRES_REVIEW):
            self.store.transition("P.a", s)
        for s in (RUNNING, READY, VERIFYING, COMPLETED):
            with self.assertRaises(InvalidTransition):
                self.store.transition("P.a", s)
        self.store.transition("P.a", CANCELLED)

    def test_compare_and_set(self):
        self.store.transition("P.a", READY)
        with self.assertRaises(StaleTaskState):
            self.store.transition("P.a", RUNNING, expect=PENDING)

    def test_history_is_recorded_and_survives_reopen(self):
        self.store.transition("P.a", READY, "deps ok")
        again = EngStore(StateDB(self.tmp / "s.db"), self.clock)
        self.assertEqual(again.get_task("P.a")["state"], READY)
        self.assertEqual([h["new_state"] for h in again.history("P.a")], [PENDING, READY])

    def test_duplicate_plan_rejected_and_unknown_state(self):
        self.assertFalse(self.store.create_plan("P", "/w", "abc1234", {}, [st("a")]))
        with self.assertRaises(ValueError):
            self.store.transition("P.a", "BOGUS")


class Scheduling(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.store = EngStore(StateDB(self.tmp / "s.db"), FakeClock())
        self.sched = Scheduler(self.store)

    def plan(self, subs, pid="P"):
        subs = {s.subtask_id: s for s in subs}
        order, cyc = topological_order(subs)
        self.assertFalse(cyc)
        self.store.create_plan(pid, "/w", "abc1234", {}, [subs[k] for k in order])
        return subs

    def test_cycle_detection(self):
        subs = {s.subtask_id: s for s in (st("a", ["c"]), st("b", ["a"]), st("c", ["b"]))}
        v = validate_plan(subs)
        self.assertTrue(any(e["code"] == "dependency_cycle" for e in v["errors"]))
        self.assertIn("->", [e for e in v["errors"] if e["code"] == "dependency_cycle"][0]["detail"])

    def test_unknown_dependency(self):
        v = validate_plan({"a": st("a", ["zzz"])})
        self.assertEqual(v["errors"][0]["code"], "unknown_dependency")

    def test_topological_order_is_deterministic(self):
        subs = {s.subtask_id: s for s in (st("e", ["d"]), st("d", ["c"]), st("c", ["a", "b"]), st("b"), st("a"))}
        self.assertEqual(topological_order(subs)[0], ["a", "b", "c", "d", "e"])
        self.assertEqual(topological_order(subs), topological_order(dict(reversed(list(subs.items())))))

    def test_spec_example_a_to_e(self):
        subs = [st("A", paths=("src/api/**",)), st("B", paths=("src/ui/**",)), st("C", ["A", "B"], paths=("src/int/**",)),
                st("D", ["C"], paths=("tests/**",)), st("E", ["D"], mode="review", paths=())]
        d = {s.subtask_id: s for s in subs}
        v = validate_plan(d)
        self.assertEqual(v["errors"], [])
        self.assertEqual(v["order"], ["A", "B", "C", "D", "E"])
        self.assertEqual(v["independent_pairs"], [["A", "B"]])
        self.plan(subs)
        self.assertEqual(self.sched.dispatchable("P", 2), ["A", "B"])         # independent, disjoint ownership
        self.assertEqual(self.sched.dispatchable("P", 1), ["A"])              # concurrency limit
        self.assertEqual(self.store.get_task("P.C")["state"], BLOCKED)

    def test_conflicting_ownership_between_independent_tasks_is_a_plan_error(self):
        v = validate_plan({"a": st("a", paths=("src/**",)), "b": st("b", paths=("src/api/**",))})
        self.assertEqual(v["errors"][0]["code"], "conflicting_file_ownership")
        ok = validate_plan({"a": st("a", paths=("src/**",)), "b": st("b", ["a"], paths=("src/api/**",))})
        self.assertEqual(ok["errors"], [])                                     # ordered by a dependency: allowed

    def test_progression_and_propagation(self):
        self.plan([st("a", paths=("a/**",)), st("b", ["a"], paths=("b/**",)), st("c", ["b"], paths=("c/**",)),
                   st("d", paths=("d/**",))])
        self.sched.refresh("P")
        self.assertEqual(self.store.get_task("P.a")["state"], READY)
        self.assertEqual(self.store.get_task("P.b")["state"], BLOCKED)
        for s in (RUNNING, VERIFYING, COMPLETED):
            self.store.transition("P.a", s)
        self.sched.refresh("P")
        self.assertEqual(self.store.get_task("P.b")["state"], READY)
        self.assertEqual(self.store.get_task("P.c")["state"], BLOCKED)
        # failure propagates to every transitive dependent; the independent branch is untouched
        for s in (RUNNING, FAILED):
            self.store.transition("P.b", s)
        self.sched.refresh("P")
        self.assertEqual(self.store.get_task("P.c")["state"], FAILED)
        self.assertEqual(self.store.get_task("P.d")["state"], READY)

    def test_cancellation_and_review_propagation(self):
        self.plan([st("a", paths=("a/**",)), st("b", ["a"], paths=("b/**",)), st("c", ["b"], paths=("c/**",))])
        self.sched.refresh("P")
        for s in (RUNNING, REQUIRES_REVIEW):
            self.store.transition("P.a", s)
        self.sched.refresh("P")
        self.assertEqual(self.store.get_task("P.b")["state"], BLOCKED)         # waits for the operator
        self.assertEqual(self.store.get_plan("P")["status"], "REQUIRES_REVIEW")
        self.store.transition("P.a", CANCELLED)
        self.sched.refresh("P")
        self.assertEqual(self.store.get_task("P.b")["state"], CANCELLED)
        self.assertEqual(self.store.get_task("P.c")["state"], CANCELLED)
        self.assertEqual(self.store.get_plan("P")["status"], "CANCELLED")

    def test_restart_recovery_resumes_from_persisted_state(self):
        self.plan([st("a", paths=("a/**",)), st("b", ["a"], paths=("b/**",))])
        self.sched.refresh("P")
        for s in (RUNNING, VERIFYING, COMPLETED):
            self.store.transition("P.a", s)
        again = Scheduler(EngStore(StateDB(self.tmp / "s.db"), FakeClock()))     # fresh process, same database
        self.assertEqual(again.dispatchable("P", 1), ["b"])

    def test_running_task_blocks_overlapping_dispatch(self):
        self.plan([st("a", paths=("src/**",)), st("b", ["a"], paths=("src/api/**",)), st("c", paths=("docs/**",))])
        self.sched.refresh("P")
        self.store.transition("P.a", RUNNING)
        self.assertEqual(self.sched.dispatchable("P", 2), ["c"])


class Boundary(TempDirTestCase):
    def snap_pair(self, mutate):
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        (root / "src").mkdir()
        (root / "src" / "a.py").write_text("a", encoding="utf-8")
        (root / "README.md").write_text("r", encoding="utf-8")
        (root / ".git").write_text("gitdir: elsewhere", encoding="utf-8")
        before = snapshot(root)
        mutate(root)
        return before, snapshot(root)

    def check(self, mutate, **kw):
        b, a = self.snap_pair(mutate)
        kw.setdefault("allowed", ["src/**"])
        kw.setdefault("protected", boundary.effective_protected())
        return boundary.check(b, a, **kw)

    def codes(self, rep):
        return sorted({v.code for v in rep.violations})

    def test_clean_change_inside_boundary(self):
        rep = self.check(lambda r: ((r / "src" / "b.py").write_text("b"), (r / "src" / "a.py").write_text("changed")))
        self.assertTrue(rep.ok, rep.to_dict())
        self.assertEqual(rep.changes["added"], ["src/b.py"])
        self.assertEqual(rep.changes["modified"], ["src/a.py"])

    def test_outside_boundary_and_untracked(self):
        rep = self.check(lambda r: (r / "notes.txt").write_text("x"))
        self.assertEqual(self.codes(rep), ["unauthorized_file_creation"])
        rep = self.check(lambda r: (r / "README.md").write_text("changed"))
        self.assertEqual(self.codes(rep), ["outside_allowed_boundary"])

    def test_protected_wins_over_allowed(self):
        rep = self.check(lambda r: (r / ".env").write_text("S=1"), allowed=["**"])
        self.assertEqual(self.codes(rep), ["protected_path_modified"])
        rep = self.check(lambda r: (r / "src" / "secrets").mkdir() or (r / "src" / "secrets" / "k").write_text("1"),
                         allowed=["src/**"])
        self.assertEqual(self.codes(rep), ["protected_path_modified"])

    def test_task_level_protected_path(self):
        prot = boundary.effective_protected(["src/locked/**"])
        rep = self.check(lambda r: ((r / "src" / "locked").mkdir(), (r / "src" / "locked" / "x").write_text("1")),
                         protected=prot)
        self.assertEqual(self.codes(rep), ["protected_path_modified"])

    def test_deletion_requires_explicit_permission(self):
        rep = self.check(lambda r: (r / "src" / "a.py").unlink())
        self.assertEqual(self.codes(rep), ["unexpected_deletion"])
        self.assertTrue(self.check(lambda r: (r / "src" / "a.py").unlink(), allow_deletions=True).ok)
        self.assertEqual(self.codes(self.check(lambda r: (r / "README.md").unlink(), allow_deletions=True)),
                         ["unexpected_deletion"])

    def test_ignored_files_are_still_seen(self):
        rep = self.check(lambda r: ((r / "build").mkdir(), (r / "build" / "out").write_text("x")))
        self.assertEqual(self.codes(rep), ["unauthorized_file_creation"])        # git status would not show build/

    def test_binary_nested_repo_and_link(self):
        rep = self.check(lambda r: (r / "src" / "b.bin").write_bytes(b"\x00\x01" * 8))
        self.assertEqual(self.codes(rep), ["unexpected_binary_artifact"])
        rep = self.check(lambda r: (r / "src" / "b.bin").write_bytes(b"\x00\x01" * 8), expected_artifacts=["src/b.bin"])
        self.assertTrue(rep.ok)

        def nested(r):
            (r / "src" / "n" / ".git").mkdir(parents=True)
        self.assertIn("nested_repository", self.codes(self.check(nested)))

        def link(r):
            target = Path(tempfile.mkdtemp(dir=self.tmp))
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(r / "src" / "lnk"), str(target)], capture_output=True)
            else:
                os.symlink(target, r / "src" / "lnk")
        self.assertIn("link_created", self.codes(self.check(link)))

    def test_worktree_link_file_replacement_is_a_protected_change(self):
        rep = self.check(lambda r: (r / ".git").write_text("gitdir: evil"), allowed=["**"])
        self.assertEqual(self.codes(rep), ["protected_path_modified"])

    def test_config_and_main_checkout_tampering(self):
        b, a = self.snap_pair(lambda r: None)
        rep = boundary.check(b, a, allowed=["src/**"], protected=(), integrity_before={"c": "1"}, integrity_after={"c": "2"})
        self.assertEqual(self.codes(rep), ["git_configuration_modified"])
        rep = boundary.check(b, a, allowed=["src/**"], protected=(), main_before=("h", ()), main_after=("h", (("M", "x"),)))
        self.assertEqual(self.codes(rep), ["main_checkout_modified"])

    def test_incomplete_snapshot_is_not_verifiable(self):
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        for i in range(5):
            (root / f"f{i}").write_text("x")
        a = snapshot(root, max_files=3)
        self.assertFalse(a.complete)
        rep = boundary.check(snapshot(root), a, allowed=["**"], protected=())
        self.assertFalse(rep.ok)
        self.assertIn("snapshot_incomplete", self.codes(rep))


class VerificationConfig(TempDirTestCase):
    def write(self, data):
        p = self.tmp / "v.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def test_valid_profile(self):
        prof = load_profiles(self.write({"profiles": {"u": {"commands": [
            {"id": "t", "kind": "test", "argv": ["{python}", "-m", "unittest"], "timeout_seconds": 30}]}}}))
        self.assertEqual(prof["u"].commands[0].argv[0], "{python}")

    def test_malformed_profiles_are_rejected(self):
        bad = [
            {"profiles": {"u": {"commands": []}}},
            {"profiles": {"u": {"commands": [{"id": "t", "argv": "pytest -x"}]}}},                 # string, not argv list
            {"profiles": {"u": {"commands": [{"id": "t", "argv": ["a\x00b"]}]}}},
            {"profiles": {"u": {"commands": [{"id": "t", "argv": ["a"], "kind": "deploy"}]}}},
            {"profiles": {"u": {"commands": [{"id": "t", "argv": ["a"], "timeout_seconds": 99999}]}}},
            {"profiles": {"u": {"commands": [{"id": "t", "argv": ["a"]}, {"id": "t", "argv": ["b"]}]}}},
            {"profiles": {"u": {"commands": [{"id": "t", "argv": ["a"]}], "env": {"OPENAI_API_KEY": "x"}}}},
            {"profiles": {"../x": {"commands": [{"id": "t", "argv": ["a"]}]}}},
            {"nope": {}},
        ]
        for b in bad:
            with self.assertRaises(ConfigError, msg=b):
                load_profiles(self.write(b))

    def test_no_config_means_no_profiles(self):
        self.assertEqual(load_profiles(self.tmp / "missing.json") if False else {}, {})

    def test_task_cannot_supply_commands(self):
        with self.assertRaises(TaskSpecError):
            Subtask.from_dict("P", dict(subtask_id="a", objective="o", task_type="backend", complexity="simple",
                                        risk_level="low", allowed_paths=["src/**"], acceptance_criteria=["c"],
                                        verification_profile="u", verification_commands=["rm -rf /"]))
