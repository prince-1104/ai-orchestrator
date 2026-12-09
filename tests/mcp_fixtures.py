"""Phase 4D fixtures: the Phase 4C fake-provider environment plus an MCP service and operator state."""

from __future__ import annotations

from orchestrator.mcp_server.authorization import grant_session
from orchestrator.mcp_server.service import OrchestratorService, spec_hash
from orchestrator.mcp_server.settings import load_settings
from orchestrator.mcp_server.store import McpStore
from orchestrator.mcp_server.workspace import canonicalize
from orchestrator.routing.schema import TaskSpec

from tests.p4c_fixtures import P4CCase


class McpCase(P4CCase):
    def mcp(self, scenarios=None, *, allow=True, session=None, settings=None, **kw) -> OrchestratorService:
        """Fake-provider environment + MCP service + canonical workspace + (optionally) operator authority."""
        self.build(scenarios, **kw)
        self.operator_snapshot()
        self.antigravity(80, 80)
        self.settings = load_settings(None, settings or {})
        self.store = McpStore(self.config.state_dir / "mcp.db", self.clock)
        self.svc = OrchestratorService(self.config, self.settings, self.store, clock=self.clock,
                                       adapter_factory=self._factory)
        self.ws = self.workspace()
        self.ws_canon = canonicalize(str(self.ws))
        if allow:
            self.store.allow_workspace(self.ws_canon, "test")
        if session is not None:
            self.grant(**session)
        return self.svc

    def grant(self, providers=("cursor",), max_attempts=2, minutes=30, task_ids=None, workspace=None):
        return grant_session(self.store, self.settings, workspace=workspace or self.ws_canon,
                             providers=list(providers), task_ids=task_ids, minutes=minutes, max_attempts=max_attempts)

    def mtask(self, **kw):
        """Routine documentation task on the allowlisted workspace (cursor first-party has 46% in the fixture)."""
        kw.setdefault("workspace", self.ws_canon)
        kw.setdefault("preferred_provider", "cursor")
        for k, v in (("task_type", "documentation"), ("complexity", "simple"), ("risk_level", "low")):
            kw.setdefault(k, v)
        return self.task(**kw)

    def route(self, task):
        r = self.svc.route_task(task)
        self.assertTrue(r["ok"], r)
        return r["routing_decision_id"]

    def live(self, task=None, request_id="req-000001", decision=None):
        task = task or self.mtask()
        return self.svc.delegate_task(task, request_id, decision or self.route(task), dry_run=False)

    def spec_hash_of(self, task) -> str:
        spec = TaskSpec.from_dict(task, self.router.policies.capability_vocabulary, self.router.registry.providers)
        return spec_hash(spec)

    def reservations(self, active_only=False) -> int:
        sql = "SELECT COUNT(*) FROM reservations" + (" WHERE state IN ('reserved','running')" if active_only else "")
        with self.rt.db.read() as c:
            return c.execute(sql).fetchone()[0]
