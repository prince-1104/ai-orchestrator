"""Phase 4C CLI commands: quota, health, circuit, execute, usage summary, task.

Conventions follow the existing CLI: JSON on stdout (redacted) by default, ``--format text`` for a
readable rendering. Exit codes: 0 ok, 1 warnings / blocked / failed, 2 configuration or input error.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

from .config import PROVIDER_NAMES
from .errors import ConfigError
from .redaction import redact_obj

FORMAT_ARG = argparse.ArgumentParser(add_help=False)
FORMAT_ARG.add_argument("--format", choices=("json", "text"), default="json",
                        help="structured JSON (default) or readable text")


def emit(args, data: Any, text: Callable[[Any], list[str]] | None = None) -> None:
    data = redact_obj(data)
    if getattr(args, "format", "json") == "text" and text is not None:
        sys.stdout.write("\n".join(text(data)) + "\n")
    else:
        sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _runtime(config):
    from .runtime import build_runtime

    return build_runtime(config)


def _guard(func):
    def wrapper(config, args) -> int:
        try:
            return func(config, args)
        except ConfigError as exc:
            emit(args, {"error": "config_error", "detail": str(exc)})
            return 2
        except (OSError, ValueError) as exc:
            emit(args, {"error": "input_error", "detail": str(exc)})
            return 2
    return wrapper


# ---------------------------------------------------------------------------------------------
# quota
# ---------------------------------------------------------------------------------------------

def _quota_text(d: dict[str, Any]) -> list[str]:
    lines = []
    for gid, g in d["quota_groups"].items():
        rem = g["effective_remaining_percentage"]
        head = f"{gid} ({g['label']}) [{g['capacity_use']}]"
        lines.append(f"{head}: {g['availability_status'].upper()}"
                     + (f" {rem}% remaining via {g['effective_constraint_window']}" if rem is not None else "")
                     + (f", band {g['routing_band']}" if g.get("routing_band") else "")
                     + (" [LATCHED exhaustion]" if g["exhaustion_latched"] else ""))
        for w in g["windows"]:
            if w["snapshot_id"] is None:
                lines.append(f"    {w['window_type']}: no snapshot")
                continue
            lines.append(f"    {w['window_type']}: used {w['used_percentage']}% / remaining "
                         f"{w['remaining_percentage']}%, {w['freshness_status']} ({w['source_kind']}, observed "
                         f"{w['observed_at']}, age {w['age_seconds']}s), reset {w['reset_at'] or w['reset_date']}"
                         f"{' (' + w['reset_date_source'] + ')' if w.get('reset_date_source') and not w['reset_at'] else ''}"
                         f" [{w['reset_status']}]")
        for r in g["reasons"]:
            lines.append(f"    ! {r}")
    for p, ok in d["overage_protection_confirmed"].items():
        lines.append(f"overage protection {p}: {'CONFIRMED by operator' if ok else 'not confirmed'}")
    for p, t in d["subscription_trials"].items():
        lines.append(f"trial {p}: " + (f"expires {t['expiry_date']} ({t['days_remaining']} days)" if t["recorded"]
                                         else "expiry not recorded (track manually)"))
    return lines


@_guard
def cmd_quota_status(config, args) -> int:
    rt = _runtime(config)
    refresh = {}
    if not args.no_refresh:
        for p in ([args.provider] if args.provider else sorted({g.provider for g in rt.quota_config.groups.values()})):
            if rt.quota.live_groups(p):
                try:
                    refresh[p] = rt.quota.refresh_live(p)
                except Exception as exc:
                    refresh[p] = {"error": f"{type(exc).__name__}: {exc}"}
    groups = {}
    for gid, st in rt.quota.evaluate_all().items():
        if args.group and gid != args.group or args.provider and st.provider != args.provider:
            continue
        d = st.to_dict()
        if args.window:
            d["windows"] = [w for w in d["windows"] if w["window_type"] == args.window]
        groups[gid] = d
    providers = sorted({g["provider"] for g in groups.values()})
    emit(args, {"quota_groups": groups, "live_refresh": refresh,
                "overage_protection_confirmed": {p: rt.quota.overage_confirmed(p) for p in providers},
                "subscription_trials": {p: rt.quota.trial_status(p) for p in providers if p == "antigravity"},
                "notes": ["unknown stays unknown; stale evidence is never treated as unlimited quota",
                          "exhaustion is latched until a fresh snapshot shows remaining quota",
                          "token usage is never used to infer remaining subscription quota"]}, _quota_text)
    return 0


@_guard
def cmd_quota_set(config, args) -> int:
    rt = _runtime(config)
    if (args.used is None) == (args.remaining is None):
        raise ValueError("give exactly one of --used or --remaining (percentages are never inferred)")
    sid = rt.quota.record_snapshot(
        quota_group=args.group, window_type=args.window, observed_at=args.observed_at,
        used_percentage=args.used, remaining_percentage=args.remaining, reset_at=args.reset_at,
        reset_date=args.reset_date, reset_timezone=args.reset_timezone, source=args.source or "operator_manual_entry",
        source_kind="manual", evidence_reference=args.evidence or "operator-entered via `quota set`")
    emit(args, {"recorded": True, "snapshot_id": sid, "source_kind": "manual (operator-entered)",
                "state": rt.quota.evaluate_group(args.group).to_dict()}, lambda d: [
        f"recorded snapshot {d['snapshot_id']} (operator-entered)",
        f"{d['state']['quota_group']}: {d['state']['availability_status']}, "
        f"{d['state']['effective_remaining_percentage']}% remaining"])
    return 0


@_guard
def cmd_quota_import(config, args) -> int:
    rt = _runtime(config)
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("snapshots"), list) or not data.get("observed_at"):
        raise ValueError("import file needs observed_at and a snapshots list")
    ids = []
    for s in data["snapshots"]:
        ids.append(rt.quota.record_snapshot(
            quota_group=s["quota_group"], window_type=s["window"], observed_at=data["observed_at"],
            used_percentage=s.get("used_percentage"), remaining_percentage=s.get("remaining_percentage"),
            reset_at=s.get("reset_at"), reset_date=s.get("reset_date"), reset_timezone=s.get("reset_timezone"),
            source=data.get("source", "operator_import"), source_kind="manual",
            evidence_reference=data.get("evidence_reference", f"operator import {args.file}")))
    emit(args, {"imported": len(ids), "snapshot_ids": ids, "source_kind": "manual (operator-provided)",
                "observed_at": data["observed_at"]}, lambda d: [
        f"imported {d['imported']} operator-provided snapshot(s) observed at {d['observed_at']}"])
    return 0


@_guard
def cmd_quota_refresh(config, args) -> int:
    rt = _runtime(config)
    out = {}
    for p in ([args.provider] if args.provider else sorted({g.provider for g in rt.quota_config.groups.values()})):
        out[p] = rt.quota.refresh_live(p, force=args.force)
    emit(args, {"refresh": out, "note": "only providers with a verified usage command can refresh; Cursor and "
                                        "Claude need operator snapshots (`quota set`)"},
         lambda d: [f"{p}: " + (("refreshed" if r.get("refreshed") else "cached/no change") if r.get("supported", True)
                                else "no programmatic quota command")
                    + (f" ({r.get('error') or r.get('detail')})" if r.get("error") or r.get("detail") else "")
                    for p, r in d["refresh"].items()])
    return 0


@_guard
def cmd_quota_clear(config, args) -> int:
    rt = _runtime(config)
    if not (args.group or args.provider):
        raise ValueError("specify --group or --provider (nothing is cleared implicitly)")
    res = rt.quota.clear(args.group, args.window, args.provider)
    emit(args, res, lambda d: [f"cleared: {', '.join(d['cleared']) or 'nothing'}",
                               f"exhaustion latches retained: {', '.join(d['exhaustion_latches_retained']) or 'none'}",
                               d["note"]])
    return 0


@_guard
def cmd_quota_history(config, args) -> int:
    rt = _runtime(config)
    rows = rt.quota.history(args.group, args.window, args.provider, args.limit)
    emit(args, {"history": rows}, lambda d: [
        f"#{r['id']} {r['quota_group']}/{r['window_type']} {r['record_kind']} "
        f"used={r['used_percentage']} remaining={r['remaining_percentage']} observed={r['observed_at']} "
        f"[{r['source_kind']}: {r['source']}]" for r in d["history"]])
    return 0


@_guard
def cmd_quota_confirm_overage(config, args) -> int:
    rt = _runtime(config)
    if args.revoke:
        rt.quota.delete_fact(f"overage_protection:{args.provider}")
        emit(args, {"provider": args.provider, "overage_protection_confirmed": False})
        return 0
    if not args.evidence:
        raise ValueError("--evidence is required: describe how you verified the account-level overage setting")
    rt.quota.set_fact(f"overage_protection:{args.provider}", "confirmed", f"operator: {args.evidence}")
    emit(args, {"provider": args.provider, "overage_protection_confirmed": True,
                "note": "operator attestation only; this harness cannot verify account-level billing settings"})
    return 0


@_guard
def cmd_quota_trial(config, args) -> int:
    rt = _runtime(config)
    rt.quota.set_fact(f"trial_expiry:{args.provider}", args.expiry, "operator entry")
    emit(args, {"provider": args.provider, "trial": rt.quota.trial_status(args.provider)})
    return 0


# ---------------------------------------------------------------------------------------------
# health / circuit
# ---------------------------------------------------------------------------------------------

@_guard
def cmd_health_status(config, args) -> int:
    from .providers import get_adapter

    rt = _runtime(config)
    out: dict[str, Any] = {}
    worst = 0
    for name in ([args.provider] if args.provider else [n for n in PROVIDER_NAMES if config.providers[n].enabled]):
        h = get_adapter(name, config).health_check()   # discovery/auth queries only: no inference
        blocks = rt.circuits.check(name, None, [])
        out[name] = {"status": h.get("status"), "authenticated": h.get("authenticated"),
                     "billing": h.get("billing"), "subscription_tier": h.get("subscription_tier"),
                     "circuit_blocks": blocks, "overage_protection_confirmed": rt.quota.overage_confirmed(name),
                     "trial": rt.quota.trial_status(name) if name == "antigravity" else None,
                     "headless_execution": ("disabled by policy" if name == "claude_code" else "analysis-only")}
        if h.get("status") != "ok" or blocks:
            worst = 1
    emit(args, {"health": out}, lambda d: [
        f"{n}: {h['status']} billing={((h['billing'] or {}).get('verdict'))} circuits="
        f"{[b['scope'] + ':' + b['state'] for b in h['circuit_blocks']] or 'closed'}"
        for n, h in d["health"].items()])
    return worst


@_guard
def cmd_circuit_status(config, args) -> int:
    rt = _runtime(config)
    rows = rt.circuits.status()
    emit(args, {"circuits": rows, "settings": rt.circuits.s.__dict__,
                "latched_quota_groups": [g for g, s in rt.quota.evaluate_all().items() if s.latched]},
         lambda d: [f"{c['scope_type']}:{c['scope_id']} {c['state']} blocker={c['blocker']} "
                    f"until={c['open_until']} {c['reason'] or ''}" for c in d["circuits"]] or ["all circuits CLOSED"])
    return 0


@_guard
def cmd_circuit_reset(config, args) -> int:
    from .providers import get_adapter

    rt = _runtime(config)
    reverified = False
    note = None
    if args.reverify:
        if args.scope != "provider":
            raise ValueError("--reverify applies to provider circuits")
        h = get_adapter(args.id, config).health_check()
        verdict = (h.get("billing") or {}).get("verdict")
        reverified = bool(h.get("authenticated")) and verdict == "subscription"
        note = f"re-verification: authenticated={h.get('authenticated')} billing={verdict}"
    res = rt.circuits.reset(args.scope, args.id, reverified=reverified, operator_evidence=args.operator_evidence)
    if note:
        res["reverification"] = note
    emit(args, res, lambda d: [("RESET" if d["reset"] else "NOT reset") + f": {d.get('reason') or d.get('note')}"])
    return 0 if res["reset"] else 1


# ---------------------------------------------------------------------------------------------
# execute / usage / task
# ---------------------------------------------------------------------------------------------

def _execute_text(d: dict[str, Any]) -> list[str]:
    if d.get("dry_run"):
        lines = [f"DRY RUN {d['logical_task_id']}: {d['decision_status']} (no inference, no budget consumed)"]
        if d["selected"]:
            e = d.get("requested_effort") or {}
            lines.append(f"selected {d['selected']['provider']}:{d['selected']['model']} effort="
                         f"{e.get('applied') or 'n/a'} groups={d['required_quota_groups']}")
            a = (d.get("quota_evidence") or {}).get("assessment") or {}
            lines.append(f"  quota: {a.get('status')} {a.get('effective_remaining_percentage')}% band={a.get('routing_band')}"
                         f" snapshots={(d['quota_evidence'] or {}).get('snapshot_refs')}")
        for c in d["ordered_fallback_candidates"]:
            lines.append(f"  fallback #{c['rank']}: {c['provider']}:{c['model']}")
        for r in d["rejected_candidates"]:
            lines.append(f"  rejected {r['provider']}:{r['model']}: "
                         + "; ".join(f"[{x['code']}]" for x in r["reasons"]))
        for p, b in d["local_budgets"].items():
            lines.append(f"  budget {p}: {b['calls_last_hour']}/{b['max_calls_per_hour']} per hour, "
                         f"{b['calls_last_24h']}/{b['max_calls_per_day']} per day")
        lines += [f"  BLOCKER {b.get('code')}: {b.get('detail')}" for b in d["blockers"]]
        return lines
    lines = [f"{d['logical_task_id']}: {d['final_status']} ({d['attempt_count']} attempt(s), "
             f"fallback={'yes' if d['fallback_used'] else 'no'})"]
    for a in d["attempts"]:
        lines.append(f"  attempt {a['attempt_number']}: {a['provider']}:{a['requested_model']} -> {a['status']}"
                     f" {a.get('failure_kind') or ''}")
    if d.get("stop_reason"):
        lines.append(f"  stop: {d['stop_reason']}")
    return lines


@_guard
def cmd_execute(config, args) -> int:
    from . import cli as base
    from .coordinator import Coordinator
    from .routing.context import build_router

    if args.live and args.dry_run:
        raise ValueError("--live and --dry-run are mutually exclusive")
    task = base._task_input(args)
    if isinstance(task, dict) and "_invalid_json" in task:
        raise ValueError(f"task file is not valid JSON: {task['_invalid_json']}")
    rt = _runtime(config)
    router = build_router(config, project_override=args.project_config, discover=args.discover, runtime=rt)
    coord = Coordinator(config, rt, router)
    if not args.live:   # default is dry-run, like `smoke-test`
        out = coord.dry_run(task, approved=args.approve, refresh=not args.no_refresh)
        emit(args, out, _execute_text)
        return 0 if out["decision_status"] in ("DELEGATE",) else (2 if out["decision_status"] == "INVALID_TASK" else 1)
    prompt = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else None
    out = coord.execute(task, prompt, approved=args.approve, refresh=not args.no_refresh)
    if not args.show_response:
        out["response"] = "<omitted; use --show-response to print the provider's answer>" if out.get("response") else None
    emit(args, out, _execute_text)
    return {"SUCCESS": 0, "INVALID_TASK": 2}.get(out["final_status"], 1)


@_guard
def cmd_usage_summary(config, args) -> int:
    from .usage import usage_summary

    rt = _runtime(config)
    out = usage_summary(rt, args.provider)

    def text(d):
        lines = [f"attempts recorded: {d['attempts_recorded']} across {d['logical_tasks']} logical task(s); "
                 f"fallback frequency {d['fallback']['frequency']}"]
        for p, c in d["calls_per_provider"].items():
            lines.append(f"{p}: {c['calls']} call(s), {c['successful']} ok / {c['failed']} failed, avg "
                         f"{c['average_duration_s']}s, tokens reported in {c['attempts_with_reported_tokens']} attempt(s)")
        for q in d["remaining_verified_quotas"]:
            lines.append(f"quota {q['quota_group']}: {q['availability']} "
                         f"{'' if q['remaining_percentage'] is None else str(q['remaining_percentage']) + '%'} "
                         f"({q['freshness']}; {q['capacity_use']})")
        for p, b in d["local_budget_utilization"].items():
            lines.append(f"budget {p}: hour {b['calls_last_hour']}/{b['max_calls_per_hour']}, day "
                         f"{b['calls_last_24h']}/{b['max_calls_per_day']}")
        for c in d["blocked"]["circuits"]:
            lines.append(f"BLOCKED {c['scope']} {c['state']} ({c['blocker']})")
        for g in d["blocked"]["quota_groups"]:
            lines.append(f"BLOCKED quota group {g['quota_group']}")
        return lines
    emit(args, out, text)
    return 0


@_guard
def cmd_task_state(config, args) -> int:
    rt = _runtime(config)
    if args.task_id:
        st = rt.tasks.get(args.task_id)
        if st is None:
            emit(args, {"error": "not_found", "task_id": args.task_id})
            return 1
        emit(args, {"task_state": st})
    else:
        emit(args, {"tasks": [{k: s[k] for k in ("task_id", "current_stage", "final_status", "updated_at")}
                              for s in rt.tasks.list(args.limit)], "interrupted": rt.tasks.interrupted()})
    return 0


def register(sub: argparse._SubParsersAction, add_task_args: Callable) -> None:
    from .routing.registry import PROVIDERS as _P  # noqa: F401

    fmt = [FORMAT_ARG]
    q = sub.add_parser("quota", help="quota snapshots, freshness and operator entries")
    qs = q.add_subparsers(dest="quota_command", required=True)

    def scope(p, group=True, window=True):
        p.add_argument("--provider", choices=PROVIDER_NAMES)
        if group:
            p.add_argument("--group", help="quota group id (see config/quota.json)")
        if window:
            p.add_argument("--window", choices=("session", "five_hour", "daily", "weekly", "monthly"))

    p = qs.add_parser("status", parents=fmt, help="effective quota per group (live where supported)")
    scope(p)
    p.add_argument("--no-refresh", action="store_true", help="do not query `agy usage` (read-only) first")
    p.set_defaults(func=cmd_quota_status)

    p = qs.add_parser("set", parents=fmt, help="record an operator-entered snapshot")
    p.add_argument("--group", required=True)
    p.add_argument("--window", required=True, choices=("session", "five_hour", "daily", "weekly", "monthly"))
    p.add_argument("--used", type=float, help="percent used (0-100)")
    p.add_argument("--remaining", type=float, help="percent remaining (0-100)")
    p.add_argument("--observed-at", help="ISO timestamp WITH offset (default: now)")
    p.add_argument("--reset-date", help="YYYY-MM-DD (date only; no timestamp is invented)")
    p.add_argument("--reset-at", help="exact reset instant, ISO with offset (only if verified)")
    p.add_argument("--reset-timezone", help="only if verified (IANA name or +HH:MM)")
    p.add_argument("--source")
    p.add_argument("--evidence", help="where the numbers came from (e.g. dashboard, time observed)")
    p.set_defaults(func=cmd_quota_set)

    p = qs.add_parser("import", parents=fmt, help="import operator-provided snapshots from a JSON file")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_quota_import)

    p = qs.add_parser("refresh", parents=fmt, help="query providers' usage commands (never a model)")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.add_argument("--force", action="store_true", help="ignore the live cache window")
    p.set_defaults(func=cmd_quota_refresh)

    p = qs.add_parser("clear", parents=fmt, help="forget snapshot values (exhaustion latches are retained)")
    scope(p)
    p.set_defaults(func=cmd_quota_clear)

    p = qs.add_parser("history", parents=fmt, help="recorded snapshots, newest first")
    scope(p)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_quota_history)

    p = qs.add_parser("confirm-overage", parents=fmt,
                      help="record that YOU verified account-level overage/usage-based billing is off")
    p.add_argument("--provider", choices=PROVIDER_NAMES, required=True)
    p.add_argument("--evidence", help="how it was verified")
    p.add_argument("--revoke", action="store_true")
    p.set_defaults(func=cmd_quota_confirm_overage)

    p = qs.add_parser("trial", parents=fmt, help="record a subscription trial expiry date (tracked manually)")
    p.add_argument("--provider", choices=PROVIDER_NAMES, required=True)
    p.add_argument("--expiry", required=True, help="YYYY-MM-DD")
    p.set_defaults(func=cmd_quota_trial)

    h = sub.add_parser("health", help="provider health")
    hs = h.add_subparsers(dest="health_command", required=True)
    p = hs.add_parser("status", parents=fmt, help="auth/billing verdicts plus circuit state (no inference)")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.set_defaults(func=cmd_health_status)

    c = sub.add_parser("circuit", help="persistent circuit breakers")
    cs = c.add_subparsers(dest="circuit_command", required=True)
    p = cs.add_parser("status", parents=fmt, help="all breaker states")
    p.set_defaults(func=cmd_circuit_status)
    p = cs.add_parser("reset", parents=fmt, help="close a breaker (never overrides quota/billing/eligibility)")
    p.add_argument("--scope", choices=("provider", "group", "model"), required=True)
    p.add_argument("--id", required=True, help="provider name, quota group id, or provider:model_id")
    p.add_argument("--reverify", action="store_true", help="re-verify provider auth/billing before resetting")
    p.add_argument("--operator-evidence", help="reliable quota evidence (for ambiguous quota scope)")
    p.set_defaults(func=cmd_circuit_reset)

    p = sub.add_parser("execute", parents=fmt,
                       help="safe bounded execution with analysis-only fallback (dry-run unless --live)")
    add_task_args(p)
    p.add_argument("--live", action="store_true", help="actually invoke a provider (consumes subscription quota)")
    p.add_argument("--dry-run", action="store_true", help="explicit dry-run (the default)")
    p.add_argument("--approve", action="store_true", help="operator approval for APPROVAL_REQUIRED decisions")
    p.add_argument("--prompt-file", help="prompt text file (default: derived from the task spec)")
    p.add_argument("--no-refresh", action="store_true", help="skip read-only live quota refresh")
    p.add_argument("--show-response", action="store_true", help="print the provider's answer")
    p.set_defaults(func=cmd_execute)

    t = sub.add_parser("task-state", parents=fmt, help="persistent task state (resume information)")
    t.add_argument("--task-id")
    t.add_argument("--limit", type=int, default=20)
    t.set_defaults(func=cmd_task_state)
