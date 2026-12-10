"""Smoke: authorized backend task -> worktree -> fake provider writes -> boundary ok -> commit -> verification."""

from __future__ import annotations

from tests.eng_fixtures import EngCase, sub


class Smoke(EngCase):
    def test_scenario_a(self):
        self.eng_setup({"cursor": "w_ok"})
        self.submit()
        d = self.eng.dispatch_task("p1.a", "req-dry-0001", dry_run=True)
        self.assertTrue(d["ok"], d)
        r = self.run_task("p1.a")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.state("p1.a"), "COMPLETED", self.info("p1.a"))
        v = self.eng.inspect_task("p1.a", "verification")
        self.assertTrue(v["levels"]["mechanical_verification_passed"], v)
        self.assertTrue(self.repo_untouched())
