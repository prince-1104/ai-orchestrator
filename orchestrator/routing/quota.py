"""Quota information for routing, plus Phase 4C extension points.

Rules:
* Unknown quota stays ``"unknown"``. Nothing here estimates a remaining balance.
* Only providers that actually report quota (Antigravity via ``agy usage --json``)
  can produce ``status: "known"``. Querying it is opt-in (``--live-quota``) and uses
  the usage command only, never a model.
* Token counts from the Phase 4A execution log are *consumption history*, reported
  as such, and never converted into a remaining balance.

Phase 4C extension points (interfaces only; nothing here falls back automatically):
* :class:`QuotaSource` – implement ``ManualSnapshotQuotaSource`` with reset timestamps.
* :class:`ProviderStateGate` – implement cooldowns and circuit breakers.
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol

UNKNOWN = "unknown"


def unknown_quota(provider: str, reason: str) -> dict[str, Any]:
    return {"provider": provider, "status": UNKNOWN, "remaining": UNKNOWN, "source": "none", "reason": reason}


def normalize_known(provider: str, buckets: list[dict[str, Any]], source: str,
                    observed_at: str | None = None) -> dict[str, Any]:
    """Build a 'known' snapshot. Buckets without a numeric remaining_fraction stay unknown."""
    numeric = [b["remaining_fraction"] for b in buckets
               if isinstance(b.get("remaining_fraction"), (int, float)) and not isinstance(b["remaining_fraction"], bool)]
    if not numeric:
        return unknown_quota(provider, f"{source} returned no numeric remaining fraction")
    resets = sorted(b["reset_time"] for b in buckets if isinstance(b.get("reset_time"), str))
    return {
        "provider": provider,
        "status": "known",
        "source": source,
        "observed_at": observed_at,
        "min_remaining_fraction": min(numeric),
        "exhausted": min(numeric) <= 0,
        "buckets": [{k: b.get(k, UNKNOWN) for k in ("group", "id", "window", "remaining_fraction", "reset_time")}
                    for b in buckets],
        "next_reset": resets[0] if resets else UNKNOWN,
    }


class QuotaSource(Protocol):
    def snapshot(self, provider: str) -> dict[str, Any]: ...


class ProviderStateGate(Protocol):
    """Phase 4C hook: return a blocking reason (cooldown / open circuit) or None."""

    def blocked_reason(self, provider: str, model_id: str) -> str | None: ...


class NoProviderStateGate:
    """Phase 4B: no cooldowns or circuit breakers are tracked."""

    def blocked_reason(self, provider: str, model_id: str) -> str | None:
        return None


_NO_QUERY_REASONS = {
    "antigravity": "live quota not queried (pass --live-quota to read `agy usage --json`; no model is invoked)",
    "cursor": "Cursor Agent CLI exposes no usage/quota command",
    "claude_code": "Claude Code exposes no non-interactive usage/quota command",
}


def attach_logged_usage(snap: dict[str, Any], provider: str, log_summary: dict[str, Any] | None) -> dict[str, Any]:
    """Add Phase 4A execution-log consumption history (reported tokens only)."""
    logged = ((log_summary or {}).get("providers") or {}).get(provider)
    if logged:
        snap = dict(snap)
        snap["harness_logged_usage"] = {
            "tasks": logged.get("tasks"),
            "input_tokens_reported": logged.get("input_tokens_reported"),
            "output_tokens_reported": logged.get("output_tokens_reported"),
            "tasks_with_unknown_tokens": logged.get("tasks_with_unknown_tokens"),
            "note": "consumption history from the harness log; not a remaining balance",
        }
    return snap


class UnknownQuotaSource:
    """Default: no live queries. Every provider's remaining quota is unknown."""

    def __init__(self, usage_log_summary: dict[str, Any] | None = None):
        self._log = usage_log_summary

    def snapshot(self, provider: str) -> dict[str, Any]:
        snap = unknown_quota(provider, _NO_QUERY_REASONS.get(provider, "no quota source"))
        return attach_logged_usage(snap, provider, self._log)


class StaticQuotaSource:
    """Fixed snapshots (mocked data in tests). Missing providers are unknown.

    Phase 4C can build a manual-snapshot source on top of this by adding
    staleness checks against ``observed_at`` and ``reset_time``.
    """

    def __init__(self, snapshots: Mapping[str, dict[str, Any]], source: str = "static snapshot"):
        self._snapshots = dict(snapshots)
        self._source = source

    def snapshot(self, provider: str) -> dict[str, Any]:
        snap = self._snapshots.get(provider)
        if snap is None:
            return unknown_quota(provider, f"no {self._source} for this provider")
        if snap.get("status") == UNKNOWN:
            return {**unknown_quota(provider, snap.get("reason", "reported unknown")), **snap}
        return normalize_known(provider, list(snap.get("buckets", [])), snap.get("source", self._source),
                               snap.get("observed_at"))


class LiveAdapterQuotaSource:
    """Reads quota through the Phase 4A adapters' ``get_usage()`` (no model invocation)."""

    def __init__(self, adapters: Mapping[str, Any], usage_log_summary: dict[str, Any] | None = None):
        self._adapters = dict(adapters)
        self._log = usage_log_summary or {}
        self._cache: dict[str, dict[str, Any]] = {}

    def snapshot(self, provider: str) -> dict[str, Any]:
        if provider in self._cache:
            return self._cache[provider]
        adapter = self._adapters.get(provider)
        if adapter is None:
            snap = unknown_quota(provider, "provider not queried")
        else:
            usage = adapter.get_usage()
            if usage.get("supported") and usage.get("available") and usage.get("groups"):
                buckets = [{**b, "group": g.get("name")} for g in usage["groups"] for b in g.get("buckets", [])]
                snap = normalize_known(provider, buckets, "live: provider usage command")
            else:
                reason = usage.get("detail") or (f"usage command failed: {usage.get('error')}"
                                                 if usage.get("supported") else "no usage command")
                snap = unknown_quota(provider, reason)
        snap = attach_logged_usage(snap, provider, self._log)
        self._cache[provider] = snap
        return snap
