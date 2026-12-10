"""Operator CLI for MCP authorization (``python -m orchestrator mcp-auth ...``).

This is the ONLY way to allowlist a workspace or open an execution session. The MCP server exposes no
tool that reaches this code. Commands that *widen* authority (allow-workspace, grant) refuse to run
without an interactive terminal and a typed confirmation, so an automated caller that merely has a
shell (no TTY) cannot create authority. Revocation needs no confirmation.

Limits: this is an operator speed-bump, not a cryptographic boundary. Anyone able to run commands as
the same OS user can edit the state database directly. Deny `python -m orchestrator mcp-auth` in Claude
Code's permission settings (see docs/MCP_INTEGRATION.md) so the model cannot invoke it.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable

from .errors import ConfigError
from .mcp_server.authorization import LIVE_PROVIDERS, AuthorizationDenied, grant_session
from .mcp_server.settings import load_settings
from .mcp_server.store import McpStore
from .mcp_server.workspace import WorkspaceError, canonicalize
from .redaction import redact_obj


def _emit(data: Any) -> None:
    sys.stdout.write(json.dumps(redact_obj(data), indent=2, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _confirm(summary: str, word: str, ask: Callable[[str], str] | None = None) -> bool:
    if not interactive():
        return False
    print(summary, file=sys.stderr)
    try:
        return (ask or input)(f"Type {word!r} to confirm: ").strip() == word
    except (EOFError, KeyboardInterrupt):
        return False


def _store(config) -> McpStore:
    return McpStore(config.state_dir / "mcp.db")


def cmd_mcp_auth(config, args) -> int:
    try:
        return _run(config, args)
    except (WorkspaceError, AuthorizationDenied) as exc:
        _emit({"error": exc.code, "detail": exc.detail})
        return 2
    except Exception as exc:                    # Phase 4E repository/worktree errors carry a code + detail
        if hasattr(exc, "code") and hasattr(exc, "detail"):
            _emit({"error": exc.code, "detail": exc.detail})
            return 2
        raise
    except ConfigError as exc:
        _emit({"error": "config_error", "detail": str(exc)})
        return 2


def _run(config, args) -> int:
    if args.action in ("autonomous", "grant-write", "write-status", "revoke-write", "canary-pass", "canary-clear"):
        from .cli_eng import run_auth_write

        return run_auth_write(config, args)
    store, action = _store(config), args.action
    if action == "status":
        _emit({"allowlisted_workspaces": store.workspaces(), "sessions": store.sessions(),
               "note": "sessions bind workspace, providers, task scope, analysis mode, attempts and expiry"})
        return 0
    if action == "revoke-workspace":
        n = store.revoke_workspace(canonicalize(args.path))
        _emit({"revoked_workspaces": n})
        return 0 if n else 1
    if action == "revoke":
        _emit({"revoked_sessions": store.revoke_session(args.session)})
        return 0
    if action == "allow-workspace":
        canonical = canonicalize(args.path)
        if not _confirm(f"Allow Claude (via MCP) to run dry-runs and, with a session, live READ-ONLY analysis "
                        f"against:\n  {canonical}", "allow"):
            _emit({"error": "confirmation_required", "detail": "allow-workspace needs an interactive terminal and "
                                                               "typed confirmation; nothing was changed"})
            return 2
        store.allow_workspace(canonical, args.note)
        _emit({"allowed_workspace": canonical})
        return 0
    if action == "grant":
        settings = load_settings(args.mcp_config)
        canonical = canonicalize(args.workspace)
        providers = args.provider or []
        summary = (f"Open an analysis-only execution session:\n  workspace : {canonical}\n  providers : {providers}\n"
                   f"  task ids  : {args.task_id or 'any in the workspace'}\n  attempts  : up to {args.max_attempts} "
                   f"provider attempt(s) (uses subscription quota)\n  duration  : "
                   f"{args.minutes or settings.auth('default_session_minutes')} minute(s)")
        if not _confirm(summary, "grant"):
            _emit({"error": "confirmation_required", "detail": "grant needs an interactive terminal and typed "
                                                               "confirmation; nothing was changed"})
            return 2
        row = grant_session(store, settings, workspace=canonical, providers=providers, task_ids=args.task_id,
                            minutes=args.minutes, max_attempts=args.max_attempts, note=args.note)
        _emit({"granted": row})
        return 0
    return 2


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("mcp-auth", help="operator-only: MCP workspace allowlist and execution sessions")
    p.add_argument("--mcp-config", help="MCP settings JSON (default: config/mcp.json)")
    s = p.add_subparsers(dest="action", required=True)
    s.add_parser("status", help="show the allowlist and sessions")
    a = s.add_parser("allow-workspace", help="allowlist a workspace (interactive confirmation)")
    a.add_argument("path")
    a.add_argument("--note")
    r = s.add_parser("revoke-workspace", help="remove a workspace from the allowlist")
    r.add_argument("path")
    g = s.add_parser("grant", help="open a time-limited, analysis-only execution session (interactive confirmation)")
    g.add_argument("--workspace", required=True)
    g.add_argument("--provider", action="append", choices=LIVE_PROVIDERS, required=True,
                   help="repeatable; claude_code is never permitted")
    g.add_argument("--task-id", action="append", help="optional scope (repeatable); default: any task in the workspace")
    g.add_argument("--max-attempts", type=int, default=1)
    g.add_argument("--minutes", type=float)
    g.add_argument("--note")
    v = s.add_parser("revoke", help="revoke one session (--session ID) or all active sessions")
    v.add_argument("--session")
    # ---- Phase 4E: write authorization (operator-only; analysis sessions never imply write permission)
    gw = s.add_parser("grant-write", help="open a time-limited WRITE session for isolated-worktree implementation "
                                          "(interactive confirmation)")
    gw.add_argument("--workspace", required=True)
    gw.add_argument("--base-commit", help="approved base commit (default: current HEAD)")
    gw.add_argument("--provider", action="append", choices=LIVE_PROVIDERS, required=True)
    gw.add_argument("--mode", action="append", choices=("implementation", "testing"), default=None)
    gw.add_argument("--allow-path", action="append", required=True, help="repo-relative glob the session may touch")
    gw.add_argument("--protect-path", action="append", help="extra protected glob (defaults are always protected)")
    gw.add_argument("--profile", action="append", required=True, help="approved verification profile (repeatable)")
    gw.add_argument("--task-id", action="append", help="scope to a plan id or <plan>.<subtask> (repeatable)")
    gw.add_argument("--max-attempts", type=int, default=1)
    gw.add_argument("--max-concurrency", type=int, default=1)
    gw.add_argument("--max-calls-per-hour", type=int, default=2)
    gw.add_argument("--minutes", type=float, default=30)
    gw.add_argument("--canary", action="store_true", help="single-task canary session (one provider, one attempt)")
    gw.add_argument("--note")
    s.add_parser("write-status", help="show write sessions, canary evidence and capacity blocks")
    rw = s.add_parser("revoke-write", help="revoke one write session (--session) or all")
    rw.add_argument("--session")
    cp = s.add_parser("canary-pass", help="record that a supervised writing canary passed for a provider")
    cp.add_argument("--provider", choices=LIVE_PROVIDERS, required=True)
    cp.add_argument("--evidence", required=True)
    cp.add_argument("--cli-version")
    cc = s.add_parser("canary-clear", help="forget canary evidence for a provider")
    cc.add_argument("--provider", choices=LIVE_PROVIDERS, required=True)
    au = s.add_parser("autonomous", help="Phase 4F: one preauthorized autonomous session (interactive confirmation)")
    au.add_argument("--workspace", required=True)
    au.add_argument("--minutes", type=float, required=True)
    au.add_argument("--provider", action="append", choices=LIVE_PROVIDERS, required=True)
    au.add_argument("--task-id", action="append", help="plan id scope (repeatable); default: any plan")
    au.add_argument("--budget", type=int, default=0, help="writing attempts, corrections included")
    au.add_argument("--analysis-budget", type=int, default=2, help="read-only provider attempts")
    au.add_argument("--allow-path", action="append")
    au.add_argument("--protect-path", action="append")
    au.add_argument("--profile", action="append")
    au.add_argument("--concurrency", type=int, default=1)
    au.add_argument("--corrections", type=int, default=1, help="test-failure corrections per task (0 or 1)")
    au.add_argument("--dev-branch", help="ai-dev/... branch preauthorized for integration; omit to integrate by hand")
    au.add_argument("--analysis-only", action="store_true", help="no write session (use until write canaries pass)")
    p.set_defaults(func=cmd_mcp_auth)
