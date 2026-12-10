"""Shared project context (.ai/): selection, compaction, the record_context tool, TASKS.json and restarts.
Fake providers only; no quota used."""

from __future__ import annotations

import json
import unittest

from orchestrator.coordinator import Coordinator
from orchestrator.mcp_server.service import OrchestratorService
from orchestrator.project_context import COMPACT_AFTER_ENTRIES, KEEP_FULL, ProjectContext
from orchestrator.routing.schema import TaskSpec

from tests.helpers import TempDirTestCase
from tests.mcp_fixtures import McpCase

PROJECT = """# Project context

## Stack
Python 3.10, standard library only.

## Architecture
Booking engine; scheduling package merges booked intervals.

## Requirements
Payments must settle within one business day.

## Conventions
unittest, no third-party dependencies.
"""


class SelectionTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.workspace()
        self.ctx = ProjectContext(self.root)

    def test_no_context_directory_means_no_context(self):
        self.assertEqual(self.ctx.select("t1", "Fix the interval merge bug.")["text"], "")

    def test_selects_only_relevant_entries(self):
        self.ctx.ensure()
        (self.root / ".ai" / "PROJECT_CONTEXT.md").write_text(PROJECT, encoding="utf-8")
        self.ctx.record("decision", "t0", "Merged intervals keep the larger end", "Contained ranges must not shrink.",
                        ["scheduling/intervals.py"], date="2026-12-10")
        self.ctx.record("decision", "t0", "Payments use idempotency keys", "Avoid double charges.",
                        ["billing/pay.py"], date="2026-12-10")
        self.ctx.record("finding", "wf-analysis", "merge_intervals sets end instead of max(prev_end, end)",
                        "Line 9. test_contained_range and test_total_booked fail.", ["scheduling/intervals.py"],
                        date="2026-12-10")
        self.ctx.record("finding", "other", "Invoice PDF renders slowly", "", ["billing/pdf.py"], date="2026-12-10")
        sel = self.ctx.select("t2", "Fix the interval merge bug in merge_intervals.", ["scheduling/intervals.py"])
        text = sel["text"]
        self.assertIn("Stack: Python 3.10", text)                     # always included
        self.assertIn("Conventions: unittest", text)
        self.assertIn("Architecture", sel["sections"])                # shares keywords (scheduling, intervals)
        self.assertNotIn("Requirements", sel["sections"])             # unrelated
        self.assertEqual(sel["decisions"], ["D-001"])
        self.assertIn("max(prev_end, end)", text)
        self.assertIn("Line 9", text)                                 # newest relevant finding in full
        self.assertNotIn("Invoice", text)
        self.assertNotIn("idempotency", text)
        self.assertLessEqual(sel["chars"], 2400)

    def test_budget_is_respected(self):
        for i in range(12):
            self.ctx.record("finding", f"t{i}", f"interval finding {i} " + "x" * 200, "y" * 1500,
                            ["scheduling/intervals.py"], date="2026-12-10")
        sel = self.ctx.select("t", "interval merge", ["scheduling/intervals.py"], budget=1200)
        self.assertLessEqual(sel["chars"], 1200)
        self.assertGreater(len(sel["findings"]), 2)                   # older ones still present as one line

    def test_compaction_keeps_decisions_and_recent_findings(self):
        self.ctx.record("decision", "t0", "Keep the larger end", "Reason.", ["scheduling/intervals.py"])
        for i in range(COMPACT_AFTER_ENTRIES + 1):
            self.ctx.record("finding", f"task-{i}", f"finding number {i}", "details " * 20,
                            ["scheduling/intervals.py"], date="2026-12-10")
        handoff = (self.root / ".ai" / "HANDOFF.md").read_text(encoding="utf-8")
        archive = handoff.split("## Archive", 1)[1].split("\n## ", 1)[0]
        self.assertIn("- task-0 | finding | 2026-12-10: finding number 0 [files: scheduling/intervals.py]", archive)
        self.assertEqual(handoff.count("\n## task-"), KEEP_FULL)
        self.assertEqual(len(self.ctx.handoff_entries()), COMPACT_AFTER_ENTRIES + 1)   # nothing lost
        self.assertIn("Keep the larger end", (self.root / ".ai" / "DECISIONS.md").read_text(encoding="utf-8"))
        self.assertIn("finding number 0", self.ctx.select("x", "finding", ["scheduling/intervals.py"],
                                                          budget=6000)["text"])

    def test_record_redacts_and_validates(self):
        with self.assertRaises(ValueError):
            self.ctx.record("opinion", "t", "x")
        self.ctx.record("finding", "t", "token sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789", "", [])
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789",
                         (self.root / ".ai" / "HANDOFF.md").read_text(encoding="utf-8"))

    def test_prompts_carry_the_context(self):
        self.ctx.record("finding", "a1", "merge_intervals drops the larger end", "", ["scheduling/intervals.py"])
        spec = TaskSpec("a2", "Propose a regression test for merge_intervals.", "testing", "moderate", "low",
                        str(self.root), relevant_files=("scheduling/intervals.py",))
        prompt = Coordinator.default_prompt(spec, Coordinator.handoff(spec)["text"])
        self.assertIn("Project context (selected for this task", prompt)
        self.assertIn("merge_intervals drops the larger end", prompt)
        self.assertTrue(prompt.rstrip().endswith("complete answer as plain text."))

        from orchestrator.engineering.service import _context, build_envelope
        from orchestrator.engineering.tasks import Subtask
        st = Subtask("p", "s1", "Fix merge_intervals.", "debugging", "simple", "low",
                     allowed_paths=("scheduling/intervals.py",))
        env = build_envelope(st, (), 6000, _context(str(self.root), st))
        self.assertIn("merge_intervals drops the larger end", env)


class McpContextTests(McpCase):
    def test_record_context_requires_an_allowlisted_workspace(self):
        svc = self.mcp(allow=False)
        r = svc.record_context(str(self.ws), "finding", "t1", "x")
        self.assertFalse(r["ok"])
        self.assertFalse((self.ws / ".ai").exists())

    def test_record_context_rejects_files_outside_the_workspace(self):
        svc = self.mcp()
        r = svc.record_context(self.ws_canon, "finding", "t1", "x", files=["../../etc/passwd"])
        self.assertEqual(r["error"]["code"], "relevant_file_outside_workspace")

    def test_no_context_writes_while_a_writer_runs(self):
        from orchestrator.engineering.tasks import EngStore, Subtask
        svc = self.mcp()
        eng = EngStore(self.store.db, self.clock)
        eng.create_plan("p1", self.ws_canon, "0" * 40, {"plan_id": "p1"},
                        [Subtask("p1", "s1", "Fix it.", "backend", "simple", "low", allowed_paths=("src/",))])
        with self.store.db.tx() as c:
            c.execute("UPDATE eng_tasks SET state='RUNNING' WHERE task_id='p1.s1'")
        self.assertEqual(svc.record_context(self.ws_canon, "finding", "t1", "x")["error"]["code"], "writer_running")
        with self.store.db.tx() as c:
            c.execute("UPDATE eng_tasks SET state='COMPLETED' WHERE task_id='p1.s1'")
        self.assertTrue(svc.record_context(self.ws_canon, "finding", "t1", "x")["ok"])
        self.assertEqual((self.ws / ".ai" / ".gitignore").read_text(encoding="utf-8"), "TASKS.json\n")
        plans = json.loads((self.ws / ".ai" / "TASKS.json").read_text(encoding="utf-8"))["plans"]
        self.assertEqual(plans[0]["tasks"][0]["state"], "COMPLETED")

    def test_handoff_tasks_and_restart(self):
        svc = self.mcp(session={"providers": ("cursor",)})
        r = svc.record_context(self.ws_canon, "finding", "doc-1", "README install section is outdated",
                               "Verified: it names the removed setup.py.", ["README.md"])
        self.assertTrue(r["ok"], r)

        # a later task on the same files receives the finding (dry run shows what is included)
        task = self.mtask(task_id="doc-2", objective="Update the README install section.", relevant_files=["README.md"])
        dry = svc.delegate_task(task, "req-ctx-dry-1", None, dry_run=True)
        self.assertEqual(dry["handoff_context"]["findings"], ["doc-1/finding"])

        live = self.live(task, "req-ctx-live-1")
        self.assertEqual(live["status"], "SUCCESS", live)
        tasks = json.loads((self.ws / ".ai" / "TASKS.json").read_text(encoding="utf-8"))
        row = next(t for t in tasks["tasks"] if t["task_id"] == "doc-2")
        self.assertEqual((row["status"], row["attempts"][0]["provider"]), ("SUCCESS", "cursor"))

        # restart: a new service over the same state still sees task progress and context
        svc2 = OrchestratorService(self.config, self.settings, self.store, clock=self.clock,
                                   adapter_factory=self._factory)
        self.assertEqual(svc2.get_task_status("doc-2")["final_status"], "SUCCESS")
        task3 = self.mtask(task_id="doc-3", objective="Check the README install section.", relevant_files=["README.md"])
        self.assertEqual(svc2.delegate_task(task3, "req-ctx-dry-3", None, dry_run=True)["handoff_context"]["findings"],
                         ["doc-1/finding"])


if __name__ == "__main__":
    unittest.main()
