"""Usage summaries from recorded attempts (never estimated, never inferred from tokens)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .runtime import Runtime


def usage_summary(rt: Runtime, provider: str | None = None) -> dict[str, Any]:
    with rt.db.read() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM attempts ORDER BY started_at").fetchall()]
    if provider:
        rows = [r for r in rows if r["provider"] == provider]
    per: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "calls": 0, "successful": 0, "failed": 0, "by_failure_kind": defaultdict(int),
        "input_tokens_reported": 0, "output_tokens_reported": 0, "attempts_with_reported_tokens": 0,
        "attempts_without_reported_tokens": 0, "_dur": [], })
    tasks: dict[str, int] = defaultdict(int)
    for r in rows:
        p = per[r["provider"]]
        p["calls"] += 1
        tasks[r["task_id"]] += 1
        if r["status"] == "success":
            p["successful"] += 1
        else:
            p["failed"] += 1
            p["by_failure_kind"][r["failure_kind"] or r["error_category"] or "unknown"] += 1
        if isinstance(r["input_tokens"], int) and isinstance(r["output_tokens"], int):
            p["input_tokens_reported"] += r["input_tokens"]
            p["output_tokens_reported"] += r["output_tokens"]
            p["attempts_with_reported_tokens"] += 1
        else:
            p["attempts_without_reported_tokens"] += 1
        if isinstance(r["duration_s"], (int, float)):
            p["_dur"].append(r["duration_s"])
    calls = {}
    for name, p in sorted(per.items()):
        dur = p.pop("_dur")
        p["by_failure_kind"] = dict(p["by_failure_kind"])
        p["average_duration_s"] = round(sum(dur) / len(dur), 3) if dur else None
        calls[name] = p
    with_fallback = sum(1 for n in tasks.values() if n > 1)

    states = rt.quota.evaluate_all()
    verified = []
    for gid, st in states.items():
        verified.append({
            "quota_group": gid, "provider": st.provider, "availability": st.availability_status,
            "remaining_percentage": None if st.effective_remaining is None else round(st.effective_remaining * 100, 2),
            "constraint_window": st.effective_window, "freshness": st.freshness_status,
            "capacity_use": "agent CLI inference" if st.agent_capacity else "monitoring only"
            if st.kind == "monitoring_only" else "native orchestrator (outside the coordinator)",
            "blocking": st.blocking})
    budgets = {p: rt.budgets.preview(p) for p in sorted({g.provider for g in rt.quota_config.groups.values()})
               if p != "claude_code"}
    circuits = [c for c in rt.circuits.status() if c["state"] != "CLOSED"]
    return {
        "attempts_recorded": len(rows),
        "logical_tasks": len(tasks),
        "calls_per_provider": calls,
        "fallback": {"tasks_with_fallback": with_fallback, "logical_tasks": len(tasks),
                     "frequency": round(with_fallback / len(tasks), 3) if tasks else None},
        "remaining_verified_quotas": verified,
        "local_budget_utilization": {p: {k: b[k] for k in (
            "calls_last_hour", "max_calls_per_hour", "calls_last_24h", "max_calls_per_day", "hourly_utilization",
            "daily_utilization", "running_workers", "max_concurrent_workers")} for p, b in budgets.items()},
        "blocked": {
            "circuits": [{"scope": f"{c['scope_type']}:{c['scope_id']}", "state": c["state"],
                          "blocker": c["blocker"], "reason": c["reason"], "retry_at": c["open_until"]}
                         for c in circuits],
            "quota_groups": [{"quota_group": g, "reasons": st.reasons} for g, st in states.items() if st.blocking],
        },
        "notes": ["token totals count only attempts where the provider reported them; costs are never estimated",
                  "local budgets are safety limits, not official subscription limits",
                  "quota percentages come only from live provider queries or operator snapshots"],
    }
