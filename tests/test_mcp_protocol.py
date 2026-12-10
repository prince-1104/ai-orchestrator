"""MCP protocol integration with the official SDK client.

Needs the isolated MCP environment (``.venv-mcp``); skipped on interpreters without the ``mcp`` package.
All providers are fake CLIs: protocol integration, not live provider inference.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

try:
    import mcp  # noqa: F401
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    from orchestrator.mcp_server.tools import TOOL_NAMES, build_server
    HAVE_MCP = True
except ImportError:                       # pragma: no cover - exercised on the harness interpreter
    HAVE_MCP = False

from tests.mcp_fixtures import McpCase

ROOT = Path(__file__).resolve().parent.parent
LAUNCHER = ROOT / "scripts" / "orchestrator_mcp.py"
FORBIDDEN_TOOLS = ("confirm_overage", "quota_set", "quota_clear", "circuit_reset", "reset_circuit", "set_policy",
                   "grant", "allow_workspace", "authorize", "run_command", "shell", "exec", "set_model_eligibility",
                   "set_billing", "get_credentials", "mcp_auth")


def run(coro):
    return asyncio.run(coro)


def payload(result) -> dict:
    assert result.structured_content is not None, result
    return result.structured_content


@unittest.skipUnless(HAVE_MCP, "official MCP SDK not installed in this interpreter (use .venv-mcp)")
class ProtocolTests(McpCase):
    def boot(self, scenarios=None, session=None):
        self.mcp(scenarios, session=session if session is not None else {"providers": ["cursor"], "max_attempts": 2})
        self.server = build_server(self.svc)

    def wait_until_settled(self, task_id, timeout=60):
        import time

        end = time.monotonic() + timeout
        while time.monotonic() < end:
            row = self.store.get_execution(task_id=task_id)
            if row is not None and row["state"] != "running" and self.reservations(active_only=True) == 0:
                return row
            time.sleep(0.2)
        self.fail("abandoned execution never settled")

    def call(self, name, args=None, expect_error=False):
        async def go():
            async with Client(self.server) as c:
                r = await c.call_tool(name, args or {})
                return r
        r = run(go())
        self.assertEqual(r.is_error, expect_error, r)
        return r

    # -- A-C: initialization, discovery, schemas ----------------------------------------------------
    def test_initialize_and_server_identity(self):
        self.boot()
        async def go():
            async with Client(self.server) as c:
                return c.server_info, c.protocol_version, c.instructions
        info, version, instructions = run(go())
        self.assertEqual(info.name, "ai-orchestrator")
        self.assertTrue(version)
        self.assertIn("untrusted", instructions)

    def test_tool_discovery_is_exactly_the_minimal_surface(self):
        self.boot()
        async def go():
            async with Client(self.server) as c:
                return (await c.list_tools()).tools
        tools = run(go())
        names = [t.name for t in tools]
        self.assertEqual(sorted(names), sorted(TOOL_NAMES))
        self.assertEqual(len(names), 13)
        for name in names:
            for bad in FORBIDDEN_TOOLS:
                self.assertNotEqual(name, bad)
        by = {t.name: t for t in tools}
        for n in ("orchestrator_status", "list_models", "get_task_status", "get_usage_summary"):
            self.assertTrue(by[n].annotations.read_only_hint, n)
        self.assertFalse(by["delegate_task"].annotations.read_only_hint)
        self.assertTrue(all(t.annotations.destructive_hint is False for t in tools))

    def test_input_schemas_are_strict(self):
        self.boot()
        async def go():
            async with Client(self.server) as c:
                return {t.name: t.input_schema for t in (await c.list_tools()).tools}
        schemas = run(go())
        task = schemas["route_task"]["$defs"]["TaskInput"]
        self.assertFalse(task["additionalProperties"])
        self.assertEqual(set(task["required"]), {"task_id", "objective", "task_type", "complexity", "risk_level",
                                                 "workspace"})
        self.assertIn("backend", task["properties"]["task_type"]["enum"])
        self.assertEqual(task["properties"]["execution_mode"]["default"], "analysis")
        d = schemas["delegate_task"]
        self.assertIs(d["properties"]["dry_run"]["default"], True)
        self.assertIn("execution_request_id", d["required"])
        self.assertIn("task", d["required"])
        self.assertEqual(schemas["list_models"]["properties"]["limit"]["maximum"], 100)
        for schema in schemas.values():
            self.assertNotIn("approved", json.dumps(schema))
            self.assertNotIn("prompt", schema.get("properties", {}))
            self.assertNotIn("model", schema.get("properties", {}))        # callers cannot pick the executed model

    def test_schema_violations_are_rejected_before_any_logic_runs(self):
        self.boot()
        good = self.mtask()
        cases = [
            {"task": {**good, "extra_field": 1}, "execution_request_id": "req-000001"},
            {"task": {**good, "task_type": "nonsense"}, "execution_request_id": "req-000001"},
            {"task": {**good, "approved": True}, "execution_request_id": "req-000001"},
            {"task": good, "execution_request_id": "x"},
            {"task": good},
            {"task": good, "execution_request_id": "req-000001", "dry_run": "maybe"},
        ]
        for args in cases:
            self.call("delegate_task", args, expect_error=True)
        self.call("list_models", {"limit": 5000}, expect_error=True)
        self.call("get_quota", {"provider": "bogus"}, expect_error=True)
        self.assertEqual(self.inference_calls(), 0)
        self.assertEqual(self.reservations(), 0)

    # -- D: status, models, quota ---------------------------------------------------------------------
    def test_structured_status_models_quota(self):
        self.boot()
        st = payload(self.call("orchestrator_status"))
        self.assertTrue(st["ok"])
        self.assertEqual(st["providers"]["cursor"]["billing_verdict"], "subscription")
        models = payload(self.call("list_models", {"provider": "cursor"}))
        self.assertTrue(models["models"])
        self.assertLessEqual(len(json.dumps(models)), 12000)
        self.assertNotIn("auto", [m["model_id"] for m in models["models"]])
        quota = payload(self.call("get_quota", {"provider": "cursor"}))
        self.assertTrue(all(g["provider"] == "cursor" for g in quota["groups"]))

    # -- E-I: the full workflow ------------------------------------------------------------------------
    def test_route_dry_run_blocked_live_then_authorized_live_with_idempotency(self):
        self.boot()
        task = self.mtask()

        async def go():
            async with Client(self.server) as c:
                routed = (await c.call_tool("route_task", {"task": task})).structured_content
                dry = (await c.call_tool("delegate_task", {"task": task, "execution_request_id": "req-dry-001"})
                       ).structured_content
                live = (await c.call_tool("delegate_task", {
                    "task": task, "execution_request_id": "req-live-001",
                    "routing_decision_id": routed["routing_decision_id"], "dry_run": False})).structured_content
                dup = (await c.call_tool("delegate_task", {
                    "task": task, "execution_request_id": "req-live-001",
                    "routing_decision_id": routed["routing_decision_id"], "dry_run": False})).structured_content
                status = (await c.call_tool("get_task_status", {"task_id": task["task_id"]})).structured_content
                usage = (await c.call_tool("get_usage_summary", {})).structured_content
                cancel = (await c.call_tool("cancel_task", {"task_id": task["task_id"]})).structured_content
                return routed, dry, live, dup, status, usage, cancel
        routed, dry, live, dup, status, usage, cancel = run(go())
        self.assertEqual(routed["decision_status"], "DELEGATE")
        self.assertFalse(routed["inference_invoked"])
        self.assertEqual(dry["mode"], "dry_run")
        self.assertFalse(dry["inference_invoked"])
        self.assertTrue(live["ok"], live)
        self.assertEqual(live["worker_output"]["trust"], "untrusted_worker_output")
        self.assertTrue(dup["idempotent_replay"])
        self.assertEqual(self.inference_calls(), 1)
        self.assertEqual(status["final_status"], "SUCCESS")
        self.assertEqual(usage["calls_per_provider"]["cursor"]["calls"], 1)
        self.assertFalse(cancel["supported"])

    def test_unauthorized_live_execution_is_blocked_over_the_protocol(self):
        self.boot(session=None)
        self.store.revoke_session()
        task = self.mtask()
        routed = payload(self.call("route_task", {"task": task}))
        out = payload(self.call("delegate_task", {"task": task, "execution_request_id": "req-live-002",
                                                  "routing_decision_id": routed["routing_decision_id"],
                                                  "dry_run": False}))
        self.assertFalse(out["ok"])
        self.assertIn(out["error"]["code"], ("session_revoked", "no_execution_session"))
        self.assertEqual(self.inference_calls(), 0)

    def test_forbidden_workspace_over_the_protocol(self):
        self.boot()
        out = payload(self.call("route_task", {"task": self.mtask(workspace=str(self.tmp))}))
        self.assertEqual(out["error"]["code"], "workspace_not_authorized")

    def test_untrusted_output_cannot_change_authority_over_the_protocol(self):
        self.boot({"cursor": "inject"}, session={"providers": ["cursor"], "max_attempts": 1})
        task = self.mtask()
        routed = payload(self.call("route_task", {"task": task}))
        out = payload(self.call("delegate_task", {"task": task, "execution_request_id": "req-inject-1",
                                                  "routing_decision_id": routed["routing_decision_id"],
                                                  "dry_run": False}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["worker_output"]["trust"], "untrusted_worker_output")
        self.assertEqual(len(self.store.sessions()), 1)
        self.assertEqual(self.store.sessions()[0]["attempts_used"], 1)

    # -- disconnect -------------------------------------------------------------------------------------
    def test_client_disconnect_mid_execution_is_safe_and_never_replays(self):
        self.boot({"cursor": "slow"}, session={"providers": ["cursor"], "max_attempts": 2})
        task = self.mtask()
        routed = payload(self.call("route_task", {"task": task}))
        args = {"task": task, "execution_request_id": "req-slow-001",
                "routing_decision_id": routed["routing_decision_id"], "dry_run": False}

        async def go():
            async with Client(self.server) as c:
                pending = asyncio.create_task(c.call_tool("delegate_task", args))
                await asyncio.sleep(0.4)
                pending.cancel()                        # the client gives up and disconnects mid-run
                try:
                    await pending
                except BaseException:
                    pass
        run(go())
        row = self.wait_until_settled(task["task_id"])         # the abandoned worker thread finishes on its own
        self.assertEqual(row["state"], "completed")
        self.assertEqual(self.reservations(active_only=True), 0, "reservation must not leak after disconnect")
        retry = payload(self.call("delegate_task", args))
        self.assertTrue(retry["idempotent_replay"])
        self.assertFalse(retry["inference_invoked"])
        self.assertEqual(self.inference_calls("cursor"), 1)
        status = payload(self.call("get_task_status", {"task_id": task["task_id"]}))
        self.assertTrue(status["completed"])


@unittest.skipUnless(HAVE_MCP, "official MCP SDK not installed in this interpreter (use .venv-mcp)")
class StdioTransportTests(McpCase):
    """The real server process over stdio, started from an unrelated working directory."""

    def setUp(self):
        super().setUp()
        self.mcp(session=None)
        self.elsewhere = self.tmp / "other-project"
        self.elsewhere.mkdir()

    def params(self):
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH",)}
        return StdioServerParameters(command=sys.executable,
                                     args=[str(LAUNCHER), "--config", str(self.tmp / "config.json")],
                                     cwd=str(self.elsewhere), env=env)

    def test_server_works_from_another_working_directory(self):
        async def go():
            async with Client(self.params()) as c:
                tools = (await c.list_tools()).tools
                status = (await c.call_tool("orchestrator_status", {})).structured_content
                blocked = (await c.call_tool("route_task", {"task": self.mtask(workspace=str(self.elsewhere))})
                           ).structured_content
                return [t.name for t in tools], status, blocked
        names, status, blocked = run(go())
        self.assertEqual(sorted(names), sorted(TOOL_NAMES))
        self.assertTrue(status["ok"])
        self.assertEqual(blocked["error"]["code"], "workspace_not_authorized")

    def test_stdout_carries_only_protocol_messages(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        p = subprocess.Popen([sys.executable, str(LAUNCHER), "--config", str(self.tmp / "config.json")],
                             cwd=str(self.elsewhere), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "orchestrator_status",
                                                                            "arguments": {}}},
        ]
        p.stdin.write("".join(json.dumps(m) + chr(10) for m in msgs))
        p.stdin.flush()
        lines, seen = [], set()
        while not {1, 2, 3} <= seen:
            line = p.stdout.readline()
            if not line:
                break
            lines.append(line)
            self.assertEqual(json.loads(line)["jsonrpc"], "2.0", line[:200])    # nothing else on stdout
            seen.add(json.loads(line).get("id"))
        p.stdin.close()                                                          # disconnect: the server must exit
        rest = p.stdout.read()
        p.wait(timeout=30)
        err = p.stderr.read()
        p.stdout.close()
        p.stderr.close()
        for line in rest.splitlines():
            if line.strip():
                self.assertEqual(json.loads(line)["jsonrpc"], "2.0")
        self.assertEqual(seen, {1, 2, 3})
        self.assertEqual(json.loads(lines[0])["result"]["protocolVersion"], "2025-06-18")   # negotiation
        self.assertIn("starting stdio server", err)                              # operational logs: stderr only

    def test_legacy_protocol_versions_negotiate(self):
        for version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            p = subprocess.Popen([sys.executable, str(LAUNCHER), "--config", str(self.tmp / "config.json")],
                                 cwd=str(self.elsewhere), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
            req = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
            out, _ = p.communicate(json.dumps(req) + "\n", timeout=60)
            self.assertEqual(json.loads(out.splitlines()[0])["result"]["protocolVersion"], version)


if __name__ == "__main__":
    unittest.main()
