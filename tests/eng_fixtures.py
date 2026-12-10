"""Phase 4E fixtures: a throwaway Git repository (the "application"), fake writing provider CLIs, a write session
and an EngineeringService wired to the Phase 4D test environment. No real inference, no network."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from orchestrator.engineering.paths import is_link
from orchestrator.engineering.service import EngineeringService
from orchestrator.engineering.verify import VerificationCommand, VerificationProfile
from orchestrator.mcp_server.workspace import canonicalize

from tests.helpers import pid_alive
from tests.mcp_fixtures import McpCase

GIT_ID = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
UNIT = VerificationProfile("unit", "unit tests", (
    VerificationCommand("tests", "test", ("{python}", "-m", "unittest", "discover", "-s", "tests", "-t", "."), 120.0),
), {})
FAILING = VerificationProfile("failing", "always fails", (
    VerificationCommand("tests", "test", ("{python}", "-c", "import sys; sys.exit(3)"), 60.0),
), {})


def git(repo, *args) -> str:
    p = subprocess.run(["git", "-C", str(repo), *GIT_ID, *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def make_repo(root: Path) -> Path:
    repo = root / "app"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# app\n", encoding="utf-8")
    (repo / ".gitignore").write_text("build/\n__pycache__/\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_base.py").write_text(
        "import unittest\n\n\nclass B(unittest.TestCase):\n    def test_base(self):\n        self.assertTrue(True)\n",
        encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    return repo


def sub(sid: str, **kw) -> dict:
    d = {"subtask_id": sid, "objective": f"Implement {sid}", "task_type": "backend", "complexity": "moderate",
         "risk_level": "low", "execution_mode": "implementation", "allowed_paths": ["src/**", "tests/**"],
         "acceptance_criteria": ["feature works"], "verification_profile": "unit", "max_duration_s": 60}
    d.update(kw)
    return d


class EngCase(McpCase):
    def eng_setup(self, scenarios=None, *, session=True, canary=True, overage=True, live=True, profiles=None,
                  records=None, settings=None, concurrency=1, providers=("cursor",), max_attempts=3,
                  session_allowed=("src/**", "tests/**"), **kw):
        s = {"engineering": {"live_write_enabled": live, "max_write_concurrency": concurrency,
                             "worktree_root": str(self.tmp / "worktrees")}}
        for k, v in (settings or {}).items():
            s.setdefault(k, {}).update(v)
        self.mcp(scenarios, allow=False, settings=s, records=records, **kw)
        self.repo = make_repo(self.tmp)
        self.repo_canon = canonicalize(str(self.repo))
        self.store.allow_workspace(self.repo_canon, "test repo")
        self.eng = EngineeringService(self.svc, profiles=profiles if profiles is not None else {"unit": UNIT},
                                      worktree_root=self.tmp / "worktrees")
        self.base = git(self.repo, "rev-parse", "HEAD")
        rt = self.svc._rt()
        for p in ("cursor", "antigravity"):
            if overage:
                rt.quota.set_fact(f"overage_protection:{p}", "confirmed", "test")
        for p in providers:
            if canary:
                self.eng.auth.record_canary(p, "test canary evidence", "fake")
        self.session = None
        if session:
            self.session = self.write_session(providers=providers, concurrency=concurrency, max_attempts=max_attempts,
                                              allowed=session_allowed)
        return self.eng

    def write_session(self, *, providers=("cursor",), concurrency=1, max_attempts=3, minutes=30, allowed=("src/**", "tests/**"),
                      protected=(), profiles=("unit",), modes=("implementation", "testing"), base=None, task_ids=None,
                      canary=False, calls=6):
        return self.eng.auth.create_session(
            repo=self.repo_canon, base_commit=base or self.base, providers=list(providers), modes=list(modes),
            allowed_paths=list(allowed), protected_paths=list(protected), max_attempts=max_attempts,
            max_concurrency=concurrency, max_calls_per_hour=calls, verification_profiles=list(profiles),
            minutes=minutes, task_ids=list(task_ids) if task_ids else None, canary=canary)

    def tearDown(self) -> None:
        """Worker scenarios create junctions; remove links first so recursive cleanup can never follow one."""
        reg = getattr(getattr(self, "eng", None), "registry", None)
        if reg is not None:
            reg.cancel_all("test teardown")
        for th in list(getattr(getattr(self, "eng", None), "_threads", {}).values()):
            th.join(timeout=20)
        for root, dirs, _files in os.walk(self.tmp, followlinks=False):
            keep = []
            for d in dirs:
                p = Path(root) / d
                if is_link(p):
                    try:
                        os.rmdir(p) if os.name == "nt" else os.unlink(p)
                    except OSError:
                        pass
                else:
                    keep.append(d)
            dirs[:] = keep
        super().tearDown()

    def plan(self, plan_id="p1", subtasks=None, **kw):
        return {"plan_id": plan_id, "workspace": self.repo_canon, "subtasks": subtasks or [sub("a")], **kw}

    def submit(self, plan_id="p1", subtasks=None, **kw):
        r = self.eng.submit_plan(self.plan(plan_id, subtasks, **kw))
        self.assertTrue(r.get("ok"), r)
        return r

    def run_task(self, task_id, request_id=None, wait=60):
        r = self.eng.dispatch_task(task_id, request_id or f"req-{task_id.replace('.', '-')}-1", dry_run=False,
                                   wait_seconds=wait)
        self.eng.wait(task_id, wait + 30)
        return r

    def state(self, task_id) -> str:
        return self.eng.store.get_task(task_id)["state"]

    def info(self, task_id) -> dict:
        return self.eng.store.get_task(task_id)["info"]

    def worker_calls(self, record_path: str) -> int:
        p = Path(record_path + ".calls")
        return len(p.read_text().split()) if p.exists() else 0

    def pids(self, record_path: str) -> list[int]:
        for _ in range(50):
            p = Path(record_path + ".pids")
            if p.exists():
                try:
                    return json.loads(p.read_text())
                except ValueError:
                    pass
            time.sleep(0.1)
        return []

    def all_dead(self, pids, wait=5.0) -> bool:
        end = time.time() + wait
        while time.time() < end:
            if not any(pid_alive(p) for p in pids):
                return True
            time.sleep(0.1)
        return not any(pid_alive(p) for p in pids)

    def repo_untouched(self) -> bool:
        return git(self.repo, "rev-parse", "HEAD") == self.base and git(self.repo, "status", "--porcelain") == ""
