"""One small, operator-approved live canary for the MCP path (NOT run automatically, NOT part of the tests).

It exercises route_task -> delegate_task (live) through the real stdio server and the official MCP client
against a throw-away workspace holding one file with a random verification word. One provider attempt,
read-only analysis, consumes a little subscription quota.

Phases (run with the isolated interpreter):

  prepare   create the disposable workspace and print the exact operator commands (changes nothing else)
  dry       route + dry-run delegate: no inference, no quota
  live      route + ONE live delegate. Refuses to run unless you also pass --i-approve-quota-use, and the
            operator has already allowlisted the workspace and granted a session (the server enforces this)

    .venv-mcp\\Scripts\\python.exe scripts\\mcp_canary.py prepare
    .venv-mcp\\Scripts\\python.exe scripts\\mcp_canary.py dry
    .venv-mcp\\Scripts\\python.exe scripts\\mcp_canary.py live --i-approve-quota-use [--provider cursor|antigravity]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

STATE = REPO / "runtime" / "canary_workspace.json"
TASK_ID = "canary-mcp-001"


def load() -> dict:
    if not STATE.is_file():
        sys.exit("no canary workspace: run `prepare` first")
    return json.loads(STATE.read_text(encoding="utf-8"))


def prepare() -> None:
    from orchestrator.workspace import MARKER

    ws = Path(tempfile.mkdtemp(prefix="orch-canary-"))
    word = "CANARY-" + secrets.token_hex(4).upper()
    (ws / MARKER).write_text("created by ai-orchestrator canary; safe to delete\n", encoding="utf-8")
    (ws / "sample.txt").write_text(f"The verification word is {word}\n", encoding="utf-8")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"workspace": str(ws.resolve()), "word": word}), encoding="utf-8")
    py = REPO / ".venv-mcp" / "Scripts" / "python.exe"
    print(f"Disposable workspace: {ws}\n\nOperator steps (interactive terminal; each asks you to type a word):\n")
    print(f'  python -m orchestrator mcp-auth allow-workspace "{ws}"')
    print(f'  python -m orchestrator mcp-auth grant --workspace "{ws}" --provider cursor --task-id {TASK_ID} '
          f"--max-attempts 1 --minutes 15")
    print(f"\nThen:  {py} scripts\\mcp_canary.py dry\n       {py} scripts\\mcp_canary.py live --i-approve-quota-use")
    print(f"\nCleanup: python -m orchestrator mcp-auth revoke ; python -m orchestrator mcp-auth revoke-workspace "
          f'"{ws}" ; Remove-Item -Recurse "{ws}"')


async def run(phase: str, provider: str | None) -> int:
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters

    info = load()
    task = {"task_id": TASK_ID, "objective": "Read sample.txt and reply with only the verification word it contains.",
            "task_type": "exploration", "complexity": "trivial", "risk_level": "low", "workspace": info["workspace"],
            "relevant_files": ["sample.txt"], "acceptance_criteria": ["the reply contains the verification word"]}
    if provider:
        task["preferred_provider"] = provider
    params = StdioServerParameters(command=sys.executable, args=[str(REPO / "scripts" / "orchestrator_mcp.py")])
    async with Client(params) as client:
        routed = (await client.call_tool("route_task", {"task": task})).structured_content
        print("route:", json.dumps({k: routed.get(k) for k in ("ok", "decision_status", "selected", "quota_groups",
                                                                "blockers", "error")}, indent=1))
        if not routed.get("ok") or routed.get("decision_status") != "DELEGATE":
            return 1
        live = phase == "live"
        out = (await client.call_tool("delegate_task", {
            "task": task, "execution_request_id": f"canary-{secrets.token_hex(6)}",
            "routing_decision_id": routed["routing_decision_id"], "dry_run": not live})).structured_content
        shown = {k: out.get(k) for k in ("ok", "mode", "status", "inference_invoked", "attempts", "blockers",
                                         "live_authorization", "error", "stop_reason")}
        print("delegate:", json.dumps(shown, indent=1))
        if live:
            text = ((out.get("worker_output") or {}).get("content")) or ""
            passed = out.get("ok") and info["word"] in text
            print("verification word returned:", bool(passed))
            return 0 if passed else 1
        return 0 if out.get("ok") else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("phase", choices=("prepare", "dry", "live"))
    ap.add_argument("--provider", choices=("cursor", "antigravity"))
    ap.add_argument("--i-approve-quota-use", action="store_true", help="required for `live`")
    args = ap.parse_args()
    if args.phase == "prepare":
        prepare()
        return 0
    if args.phase == "live" and not args.i_approve_quota_use:
        sys.exit("refusing: `live` uses subscription quota; pass --i-approve-quota-use after the operator approves")
    return asyncio.run(run(args.phase, args.provider))


if __name__ == "__main__":
    sys.exit(main())
