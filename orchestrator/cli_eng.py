"""Operator CLI for Phase 4E (``python -m orchestrator eng ...`` and the write-authorization half of ``mcp-auth``).

Everything here widens authority or touches the application branch, so it is reachable ONLY from a human terminal:
commands that approve, apply, discard or reconcile require an interactive TTY and a typed confirmation. No MCP tool
imports this module. Deny these commands in Claude Code's permission settings (see docs/MULTI_AGENT_EXECUTION.md).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .cli_mcp import _confirm, _emit, _store
from .clock import SystemClock
from .engineering import integration
from .engineering.gitutil import GitError
from .engineering.scheduler import Scheduler
from .engineering.tasks import CANCELLED, FAILED, REQUIRES_REVIEW, EngStore, InvalidTransition
from .engineering.worktree import WorktreeError, WorktreeManager
from .engineering.writeauth import WRITE_PROVIDERS, WriteAuthorizer
from .errors import ConfigError
from .mcp_server.authorization import AuthorizationDenied
from .mcp_server.settings import load_settings
from .mcp_server.workspace import WorkspaceError, canonicalize


def _stores(config, mcp_config=None):
    settings = load_settings(mcp_config)
    mstore = _store(config)
    clock = SystemClock()
    store = EngStore(mstore.db, clock)
    root = Path(settings.eng("worktree_root")) if settings.eng("worktree_root") else config.state_dir / "worktrees"
    return settings, mstore, store, WorktreeManager(store, root), WriteAuthorizer(store, clock), clock


def grant_write(config, args) -> int:
    settings, mstore, store, wt, auth, clock = _stores(config, args.mcp_config)
    canonical = canonicalize(args.workspace)
    if not any(canonical == canonicalize(w) for w in mstore.workspaces()):
        raise AuthorizationDenied("workspace_not_authorized", "allowlist the repository first (mcp-auth allow-workspace)")
    repo = WorktreeManager.validate_repo(canonical)
    base = WorktreeManager.resolve_commit(repo, args.base_commit or "HEAD")
    args.mode = args.mode or ["implementation"]
    from .runtime import build_runtime

    rt = build_runtime(config)
    missing = [p for p in args.provider if not rt.quota.overage_confirmed(p)]
    if missing:
        raise AuthorizationDenied("overage_protection_unconfirmed",
                                  f"confirm account-level overage protection first for {missing} "
                                  "(python -m orchestrator quota confirm-overage)")
    if not args.canary:
        no_canary = [p for p in args.provider if not auth.canary(p)]
        if no_canary:
            raise AuthorizationDenied("write_canary_missing", f"no recorded writing canary for {no_canary}; run a "
                                                              "--canary session first (docs/MULTI_AGENT_EXECUTION.md)")
    summary = (f"Open a WRITE session{' (CANARY)' if args.canary else ''}:\n  repository : {canonical}\n  base commit: "
               f"{base}\n  providers  : {args.provider}\n  modes      : {args.mode}\n  allowed    : {args.allow_path}\n"
               f"  protected  : {args.protect_path or '(defaults only)'}\n  attempts   : {args.max_attempts} "
               f"(uses subscription quota)\n  concurrency: {args.max_concurrency}\n  profiles   : {args.profile}\n"
               f"  tasks      : {args.task_id or 'any in the repository'}\n  duration   : {args.minutes} minute(s)\n"
               "Writing agents edit files inside isolated worktrees, but git worktrees are NOT an OS sandbox.")
    if not _confirm(summary, "grant-write"):
        _emit({"error": "confirmation_required", "detail": "grant-write needs an interactive terminal and typed "
                                                           "confirmation; nothing was changed"})
        return 2
    row = auth.create_session(repo=canonical, base_commit=base, providers=args.provider, modes=args.mode,
                              allowed_paths=args.allow_path, protected_paths=args.protect_path or [],
                              max_attempts=args.max_attempts, max_concurrency=args.max_concurrency,
                              max_calls_per_hour=args.max_calls_per_hour, verification_profiles=args.profile,
                              minutes=args.minutes, task_ids=args.task_id, note=args.note, canary=args.canary)
    _emit({"granted": row})
    return 0


def run_auth_write(config, args) -> int:
    action = args.action
    if action == "grant-write":
        return grant_write(config, args)
    settings, mstore, store, wt, auth, clock = _stores(config, getattr(args, "mcp_config", None))
    if action == "write-status":
        _emit({"sessions": auth.sessions(), "canary": {p: auth.canary(p) for p in WRITE_PROVIDERS},
               "live_write_enabled": settings.eng("live_write_enabled"), "capacity_blocks": store.open_blocks()})
        return 0
    if action == "revoke-write":
        _emit({"revoked_write_sessions": auth.revoke(args.session)})
        return 0
    if action == "canary-pass":
        if not _confirm(f"Record that a supervised writing canary PASSED for {args.provider}.\n  evidence: {args.evidence}",
                        "canary-pass"):
            _emit({"error": "confirmation_required", "detail": "interactive typed confirmation needed"})
            return 2
        auth.record_canary(args.provider, args.evidence, args.cli_version)
        _emit({"canary_recorded": args.provider})
        return 0
    if action == "canary-clear":
        _emit({"cleared": auth.clear_canary(args.provider)})
        return 0
    return 2


def cmd_eng(config, args) -> int:
    try:
        return _run_eng(config, args)
    except (WorkspaceError, AuthorizationDenied) as exc:
        _emit({"error": exc.code, "detail": exc.detail})
    except (integration.IntegrationError, WorktreeError) as exc:
        _emit({"error": exc.code, "detail": exc.detail})
    except (ConfigError, GitError, InvalidTransition) as exc:
        _emit({"error": type(exc).__name__, "detail": str(exc)})
    return 2


def _run_eng(config, args) -> int:
    settings, mstore, store, wt, auth, clock = _stores(config, args.mcp_config)
    a = args.eng_action
    if a == "status":
        out: dict[str, Any] = {"capacity_blocks": store.open_blocks(), "worktrees": [
            {k: w[k] for k in ("task_id", "branch", "state", "path")} for w in store.worktrees()][:50]}
        if args.plan:
            out["plan"] = store.get_plan(args.plan) and [{"task": t["task_id"], "state": t["state"]}
                                                         for t in store.plan_tasks(args.plan)]
        _emit(out)
        return 0
    if a == "reconcile":
        if not _confirm(f"Assert that the process tree for capacity block {args.block_id} is gone (verify in Task "
                        "Manager first). Provider capacity will be released.", "reconcile"):
            _emit({"error": "confirmation_required"})
            return 2
        _emit({"reconciled": store.reconcile_block(args.block_id)})
        return 0
    if a == "resolve":
        t = store.get_task(args.task_id)
        if t is None or t["state"] != REQUIRES_REVIEW:
            _emit({"error": "not_in_review", "detail": "only REQUIRES_REVIEW tasks can be resolved"})
            return 2
        if not _confirm(f"Close {args.task_id} as {args.to}. The worktree is KEPT; the task is never replayed.", "resolve"):
            _emit({"error": "confirmation_required"})
            return 2
        store.transition(args.task_id, args.to, "operator resolution")
        Scheduler(store).refresh(t["plan_id"])
        _emit({"resolved": args.task_id, "state": args.to})
        return 0
    if a == "approve-integration":
        p = integration.get(store, args.proposal_id)
        if not p:
            _emit({"error": "proposal_not_found"})
            return 2
        if not _confirm(f"APPROVE integration {args.proposal_id}: plan {p['plan_id']}, branches "
                        f"{[e['branch'] for e in p['tasks']]} into {p['target_branch']}. Status: {p['status']}.",
                        "approve"):
            _emit({"error": "confirmation_required"})
            return 2
        _emit({"approved": integration.approve(store, clock, args.proposal_id)["status"]})
        return 0
    if a == "integrate":
        if not _confirm(f"MERGE approved proposal {args.proposal_id} into the application branch (no push).", "integrate"):
            _emit({"error": "confirmation_required"})
            return 2
        _emit(integration.apply(store, wt, clock, args.proposal_id))
        return 0
    if a == "cleanup":
        if args.discard:
            if not _confirm(f"DISCARD worktree and branch of {args.task_id} INCLUDING unreviewed changes.", "discard"):
                _emit({"error": "confirmation_required"})
                return 2
            _emit(wt.discard(args.task_id))
        else:
            _emit(wt.remove(args.task_id))
        return 0
    return 2


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("eng", help="operator-only: Phase 4E engineering administration")
    p.add_argument("--mcp-config")
    s = p.add_subparsers(dest="eng_action", required=True)
    st = s.add_parser("status")
    st.add_argument("--plan")
    r = s.add_parser("reconcile", help="release a capacity block after verifying the process tree is gone")
    r.add_argument("block_id")
    rs = s.add_parser("resolve", help="close a REQUIRES_REVIEW task (worktree kept)")
    rs.add_argument("task_id")
    rs.add_argument("--to", choices=(FAILED, CANCELLED), required=True)
    ap = s.add_parser("approve-integration")
    ap.add_argument("proposal_id")
    ig = s.add_parser("integrate", help="merge an approved proposal into the application branch (never pushes)")
    ig.add_argument("proposal_id")
    cl = s.add_parser("cleanup", help="remove a worktree with no unreviewed changes (or --discard)")
    cl.add_argument("task_id")
    cl.add_argument("--discard", action="store_true")
    p.set_defaults(func=cmd_eng)
