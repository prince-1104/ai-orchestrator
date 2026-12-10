"""Phase 4E: worktree manager safety and process lifecycle (real git, real Windows Job Objects / POSIX groups)."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from orchestrator.clock import FakeClock
from orchestrator.engineering.tasks import EngStore
from orchestrator.state import StateDB
from orchestrator.execution import ResolvedCommand
from orchestrator.engineering.lifecycle import ExecutionHandle, ProcessRegistry, run_tracked
from orchestrator.engineering.worktree import WorktreeError, WorktreeManager
from tests.eng_fixtures import git
from tests.helpers import TempDirTestCase


class Worktrees(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.store = EngStore(StateDB(self.tmp / "s.db"), FakeClock())
        self.wm = WorktreeManager(self.store, self.tmp / "wts")
        self.canon = self.wm.validate_repo(str(self.repo))

    def test_worktree_is_outside_the_repo_on_its_own_branch(self):
        info = self.wm.create("t.one", self.canon, self.base)
        p = Path(info["path"]).resolve()
        self.assertNotIn(self.repo.resolve(), p.parents)
        self.assertEqual(info["branch"], "ai/task-t.one")
        self.assertEqual(git(p, "rev-parse", "--abbrev-ref", "HEAD"), "ai/task-t.one")

    def test_user_changes_are_never_touched_by_create_or_remove(self):
        (self.repo / "a.txt").write_text("user edit\n", encoding="utf-8")
        (self.repo / "new.txt").write_text("untracked\n", encoding="utf-8")
        self.wm.create("t.two", self.canon, self.base)
        self.wm.remove("t.two")
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "user edit\n")
        self.assertTrue((self.repo / "new.txt").exists())
        self.assertEqual(git(self.repo, "stash", "list"), "")

    def test_remove_refuses_unreviewed_changes_and_never_forces(self):
        info = self.wm.create("t.three", self.canon, self.base)
        (Path(info["path"]) / "x.txt").write_text("work\n", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            self.wm.remove("t.three")
        self.assertTrue((Path(info["path"]) / "x.txt").exists())

    def test_unknown_or_unowned_worktree_is_rejected(self):
        with self.assertRaises(WorktreeError):
            self.wm.assert_owned("ghost")


class Lifecycle(TempDirTestCase):
    def run_py(self, code, timeout, handle=None):
        rc = ResolvedCommand([sys.executable], None, sys.executable, "override")
        return run_tracked(rc, ["-c", code], cwd=str(self.tmp), env=dict(os.environ), timeout=timeout,
                           handle=handle or ExecutionHandle("t", "a"), max_output_bytes=10000, validate=False)

    def test_normal_exit(self):
        r = self.run_py("print('hi')", 20)
        self.assertTrue(r.termination_confirmed)
        self.assertFalse(r.timed_out or r.cancelled)

    def test_timeout_kills_tree_including_grandchild(self):
        code = ("import subprocess,sys,time;"
                "subprocess.Popen([sys.executable,'-c','import time;time.sleep(120)']);time.sleep(120)")
        t0 = time.time()
        r = self.run_py(code, 3)
        self.assertTrue(r.timed_out)
        self.assertTrue(r.termination_confirmed)
        self.assertLess(time.time() - t0, 30)

    def test_cancel_before_completion(self):
        import threading
        h = ExecutionHandle("t", "a")
        threading.Timer(1.5, lambda: h.request_cancel("test")).start()
        r = self.run_py("import time;time.sleep(120)", 60, h)
        self.assertTrue(r.cancelled)
        self.assertTrue(r.termination_confirmed)

    def test_registry_tracks_and_cancels_all(self):
        reg = ProcessRegistry()
        h = ExecutionHandle("t", "a")
        reg.add(h)
        self.assertEqual(len(reg.live()), 1)
        self.assertIs(reg.get("t"), h)
        reg.cancel_all("bye")
        self.assertTrue(h.cancel_requested)
        reg.remove(h)
        self.assertEqual(reg.live(), [])


if __name__ == "__main__":
    unittest.main()
