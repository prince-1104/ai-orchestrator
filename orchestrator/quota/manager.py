"""Unified quota management: snapshots, freshness, shared groups, exhaustion latch, live refresh.

Safety rules implemented here:

* Unknown stays unknown. Stale evidence is never treated as unlimited quota.
* Known exhaustion is *latched*: it blocks until a snapshot observed **after** the latch
  records remaining quota above zero. Passing a reset date, clearing a snapshot or waiting
  out a cooldown never releases it.
* Effective capacity is the most restrictive fresh window of a group.
* Nothing is inferred from token usage.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Iterable

from ..clock import Clock, SystemClock, iso, parse_ts
from ..errors import ConfigError
from ..state import StateDB
from .config import LIVE_WINDOW_MAP, GroupConfig, QuotaConfig
from .reset import PASSED, POSSIBLE, monthly_reset_date_after, reset_bounds, reset_state, resolve_tz

FRESH, STALE, UNKNOWN = "fresh", "stale", "unknown"
AVAILABLE, EXHAUSTED = "available", "exhausted"

BAND_NORMAL, BAND_ECONOMICAL, BAND_SHIFT, BAND_RESERVE = "normal", "economical", "shift_routine", "reserve_important"
BAND_BLOCK_ROUTINE, BAND_BLOCKED = "block_routine", "blocked"


def band_for(remaining: float | None, th: dict[str, float]) -> str | None:
    """Initial thresholds: >70% normal, 40-70% economical, 20-40% shift, 5-20% reserve,
    (0, 5%] block routine delegation, 0 block everything."""
    if remaining is None:
        return None
    if remaining <= 0:
        return BAND_BLOCKED
    if remaining <= th["reserve_above"]:
        return BAND_BLOCK_ROUTINE
    if remaining <= th["shift_above"]:
        return BAND_RESERVE
    if remaining <= th["economical_above"]:
        return BAND_SHIFT
    if remaining <= th["normal_above"]:
        return BAND_ECONOMICAL
    return BAND_NORMAL


@dataclass
class WindowState:
    window_type: str
    snapshot_id: int | None = None
    provider: str | None = None
    quota_group: str | None = None
    used_percentage: float | None = None
    remaining_percentage: float | None = None
    observed_at: str | None = None
    reset_at: str | None = None
    reset_date: str | None = None
    reset_date_source: str | None = None
    reset_timezone: str | None = None
    source: str | None = None
    source_kind: str | None = None
    evidence_reference: str | None = None
    freshness_status: str = UNKNOWN
    availability_status: str = UNKNOWN
    reset_status: str | None = None
    age_seconds: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def remaining_fraction(self) -> float | None:
        return None if self.remaining_percentage is None else self.remaining_percentage / 100.0

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in (
            "provider", "quota_group", "window_type", "used_percentage", "remaining_percentage", "observed_at",
            "reset_at", "reset_date", "reset_date_source", "reset_timezone", "source", "source_kind",
            "freshness_status", "availability_status", "evidence_reference", "reset_status", "age_seconds",
            "snapshot_id", "notes")}


@dataclass
class GroupState:
    group: str
    provider: str
    label: str
    kind: str
    windows: list[WindowState]
    availability_status: str = UNKNOWN          # available | exhausted | stale | unknown
    freshness_status: str = UNKNOWN
    effective_remaining: float | None = None   # most restrictive FRESH window, as a fraction
    effective_window: str | None = None
    band: str | None = None
    blocking: bool = False
    latched: bool = False
    latch: dict[str, Any] | None = None
    refresh_required: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def agent_capacity(self) -> bool:
        return self.kind == "agent_capacity"

    @property
    def snapshot_refs(self) -> list[int]:
        return [w.snapshot_id for w in self.windows if w.snapshot_id is not None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "quota_group": self.group, "provider": self.provider, "label": self.label, "kind": self.kind,
            "capacity_use": {"agent_capacity": "agent CLI inference capacity",
                             "monitoring_only": "monitoring only - not agent CLI inference capacity",
                             "native_orchestrator": "native orchestrator quota - outside the external "
                                                    "execution coordinator"}[self.kind],
            "availability_status": self.availability_status, "freshness_status": self.freshness_status,
            "effective_remaining_percentage": (None if self.effective_remaining is None
                                               else round(self.effective_remaining * 100, 2)),
            "effective_constraint_window": self.effective_window, "routing_band": self.band,
            "blocking": self.blocking, "exhaustion_latched": self.latched, "latch": self.latch,
            "fresh_snapshot_required": self.refresh_required, "reasons": self.reasons,
            "windows": [w.to_dict() for w in self.windows],
        }


Fetcher = Callable[[], dict[str, Any]]


class QuotaManager:
    def __init__(self, config: QuotaConfig, db: StateDB, clock: Clock | None = None,
                 fetchers: dict[str, Fetcher] | None = None):
        self.config = config
        self.db = db
        self.clock = clock or SystemClock()
        self.fetchers = dict(fetchers or {})

    # ------------------------------------------------------------------ recording
    def _group(self, gid: str) -> GroupConfig:
        g = self.config.groups.get(gid)
        if g is None:
            raise ConfigError(f"unknown quota group {gid!r}; known: {sorted(self.config.groups)}")
        return g

    def record_snapshot(self, *, quota_group: str, window_type: str, observed_at: str | datetime | None = None,
                        used_percentage: float | None = None, remaining_percentage: float | None = None,
                        reset_at: str | None = None, reset_date: str | None = None,
                        reset_timezone: str | None = None, source: str, source_kind: str,
                        evidence_reference: str | None = None) -> int:
        g = self._group(quota_group)
        if window_type not in g.windows:
            raise ConfigError(f"quota group {quota_group} has windows {list(g.windows)}, not {window_type!r}")
        if source_kind not in ("live", "manual"):
            raise ConfigError("source_kind must be 'live' or 'manual'")
        for name, v in (("used_percentage", used_percentage), ("remaining_percentage", remaining_percentage)):
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100):
                raise ConfigError(f"{name} must be a number between 0 and 100")
        if used_percentage is None and remaining_percentage is None:
            raise ConfigError("a snapshot needs used_percentage or remaining_percentage (never inferred)")
        if used_percentage is not None and remaining_percentage is not None \
                and abs(used_percentage + remaining_percentage - 100) > 0.51:
            raise ConfigError("used_percentage and remaining_percentage are inconsistent (must sum to 100)")
        if remaining_percentage is None:
            remaining_percentage = round(100 - used_percentage, 4)
        if used_percentage is None:
            used_percentage = round(100 - remaining_percentage, 4)
        now = self.clock.now()
        if observed_at is None:
            obs = now
        else:
            try:
                obs = parse_ts(observed_at) if isinstance(observed_at, str) else observed_at
            except ValueError as exc:
                raise ConfigError(f"observed_at: {exc}") from None
        if (obs - now).total_seconds() > self.config.clock_skew_s:
            raise ConfigError("observed_at is in the future; refusing to record it")
        ra = iso(parse_ts(reset_at)) if reset_at else None
        rd = None
        if reset_date:
            try:
                rd = date.fromisoformat(reset_date).isoformat()
            except ValueError:
                raise ConfigError("reset_date must be YYYY-MM-DD") from None
        if reset_timezone and resolve_tz(reset_timezone) is None:
            raise ConfigError(f"reset_timezone {reset_timezone!r} cannot be resolved; "
                              "omit it unless it is verified and resolvable")
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO quota_snapshots(provider, quota_group, window_type, used_percentage, "
                "remaining_percentage, observed_at, recorded_at, reset_at, reset_date, reset_timezone, source, "
                "source_kind, evidence_reference) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (g.provider, g.id, window_type, used_percentage, remaining_percentage, iso(obs), iso(now), ra, rd,
                 reset_timezone, source, source_kind, evidence_reference))
            sid = cur.lastrowid
            self._update_latch(c, g.id, window_type, obs, remaining_percentage, rd)
        return sid

    def _update_latch(self, c, gid: str, window: str, obs: datetime, remaining: float, reset_date: str | None) -> None:
        if remaining <= 0:
            row = c.execute("SELECT latched_at FROM quota_latch WHERE quota_group=? AND window_type=?",
                            (gid, window)).fetchone()
            when = iso(obs)
            if row is None or row["latched_at"] < when:
                c.execute("INSERT OR REPLACE INTO quota_latch(quota_group, window_type, latched_at, reason, "
                          "scope_ambiguous, evidence, reset_date) VALUES (?,?,?,?,0,?,?)",
                          (gid, window, when, "snapshot reports 0% remaining", "snapshot", reset_date))
            return
        for row in c.execute("SELECT window_type, latched_at FROM quota_latch WHERE quota_group=?", (gid,)).fetchall():
            if row["window_type"] in (window, "*") and parse_ts(row["latched_at"]) < obs:
                c.execute("DELETE FROM quota_latch WHERE quota_group=? AND window_type=?",
                          (gid, row["window_type"]))

    def latch_group(self, gid: str, reason: str, scope_ambiguous: bool = False, window: str = "*",
                    evidence: str | None = None) -> None:
        """Mark a group exhausted from a provider failure. Released only by a newer snapshot > 0%."""
        self._group(gid)
        now = iso(self.clock.now())
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO quota_latch(quota_group, window_type, latched_at, reason, "
                      "scope_ambiguous, evidence, reset_date) VALUES (?,?,?,?,?,?,NULL)",
                      (gid, window, now, reason, 1 if scope_ambiguous else 0, evidence))

    def clear(self, quota_group: str | None = None, window_type: str | None = None,
              provider: str | None = None) -> dict[str, Any]:
        """Forget stored snapshot values (they become *unknown*). Exhaustion latches are NOT cleared."""
        gids = [g.id for g in self.config.groups.values()
                if (quota_group is None or g.id == quota_group) and (provider is None or g.provider == provider)]
        if quota_group and not gids:
            raise ConfigError(f"unknown quota group {quota_group!r}")
        now = iso(self.clock.now())
        cleared, retained = [], []
        with self.db.tx() as c:
            for gid in gids:
                g = self.config.groups[gid]
                for w in g.windows:
                    if window_type and w != window_type:
                        continue
                    c.execute(
                        "INSERT INTO quota_snapshots(provider, quota_group, window_type, observed_at, recorded_at, "
                        "source, source_kind, record_kind) VALUES (?,?,?,?,?,?,?,'cleared')",
                        (g.provider, gid, w, now, now, "operator clear", "manual"))
                    cleared.append(f"{gid}/{w}")
                for row in c.execute("SELECT window_type FROM quota_latch WHERE quota_group=?", (gid,)).fetchall():
                    retained.append(f"{gid}/{row['window_type']}")
        return {"cleared": cleared, "exhaustion_latches_retained": retained,
                "note": "a latched exhaustion keeps blocking until a fresh snapshot with remaining quota above 0%"}

    # ------------------------------------------------------------------ history
    def history(self, quota_group: str | None = None, window_type: str | None = None,
                provider: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM quota_snapshots WHERE 1=1", []
        for col, v in (("quota_group", quota_group), ("window_type", window_type), ("provider", provider)):
            if v:
                q += f" AND {col}=?"
                args.append(v)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        with self.db.read() as c:
            return [dict(r) for r in c.execute(q, args).fetchall()]

    # ------------------------------------------------------------------ evaluation
    def _latest(self, c, gid: str, window: str):
        return c.execute("SELECT * FROM quota_snapshots WHERE quota_group=? AND window_type=? "
                         "ORDER BY observed_at DESC, id DESC LIMIT 1", (gid, window)).fetchone()

    def evaluate_window(self, g: GroupConfig, window: str, row) -> WindowState:
        now = self.clock.now()
        w = WindowState(window_type=window, provider=g.provider, quota_group=g.id)
        if row is None or row["record_kind"] == "cleared":
            w.notes.append("no snapshot recorded" if row is None else "snapshot cleared by operator")
            return w
        w.snapshot_id = row["id"]
        for k in ("used_percentage", "remaining_percentage", "observed_at", "reset_at", "reset_date",
                  "reset_timezone", "source", "source_kind", "evidence_reference"):
            setattr(w, k, row[k])
        obs = parse_ts(row["observed_at"])
        w.age_seconds = round((now - obs).total_seconds(), 1)
        ttl = self.config.freshness_seconds(g, row["source_kind"])
        # Reset bookkeeping: explicit instant > explicit date > calendar schedule (derived).
        rd = date.fromisoformat(row["reset_date"]) if row["reset_date"] else None
        ra = parse_ts(row["reset_at"]) if row["reset_at"] else None
        if rd is None and ra is None and g.reset.get("type") == "monthly_day":
            rd = monthly_reset_date_after(g.reset["day"], obs.date())
            w.reset_date, w.reset_date_source = rd.isoformat(), "derived from calendar schedule"
        elif rd is not None:
            w.reset_date_source = "snapshot"
        bounds = reset_bounds(ra, rd, row["reset_timezone"])
        w.reset_status = reset_state(now, bounds)
        crossed = bounds is not None and w.reset_status in (POSSIBLE, PASSED) and obs < bounds[0]

        if w.age_seconds < -self.config.clock_skew_s:
            w.freshness_status = UNKNOWN
            w.notes.append("observed_at is in the future")
        elif w.age_seconds <= ttl and not crossed:
            w.freshness_status = FRESH
        else:
            w.freshness_status = STALE
            if crossed:
                w.notes.append("a reset may have occurred since this snapshot; a fresh snapshot is required")
            else:
                w.notes.append(f"snapshot is older than the {int(ttl)}s freshness limit")
        if w.remaining_percentage is not None and w.remaining_percentage <= 0:
            w.availability_status = EXHAUSTED       # known exhaustion is never aged out
        elif w.freshness_status == FRESH:
            w.availability_status = AVAILABLE
        else:
            w.availability_status = UNKNOWN
        return w

    def evaluate_group(self, gid: str) -> GroupState:
        g = self._group(gid)
        th = self.config.thresholds
        with self.db.read() as c:
            windows = [self.evaluate_window(g, w, self._latest(c, gid, w)) for w in g.windows]
            latches = [dict(r) for r in c.execute("SELECT * FROM quota_latch WHERE quota_group=?", (gid,)).fetchall()]
        gs = GroupState(group=gid, provider=g.provider, label=g.label, kind=g.kind, windows=windows)
        if latches:
            gs.latched, gs.latch = True, {"windows": [lt["window_type"] for lt in latches],
                                           "since": min(lt["latched_at"] for lt in latches),
                                           "reasons": sorted({lt["reason"] for lt in latches}),
                                           "scope_ambiguous": any(lt["scope_ambiguous"] for lt in latches)}
        fresh = [w for w in windows if w.freshness_status == FRESH and w.remaining_percentage is not None]
        if fresh:
            low = min(fresh, key=lambda w: (w.remaining_percentage, w.window_type))
            gs.effective_remaining, gs.effective_window = low.remaining_fraction, low.window_type
        exhausted = [w for w in windows if w.availability_status == EXHAUSTED]
        if exhausted or latches:
            gs.availability_status, gs.blocking = EXHAUSTED, True
            gs.freshness_status = FRESH if exhausted and all(w.freshness_status == FRESH for w in exhausted) \
                else (STALE if exhausted else UNKNOWN)
            gs.band = BAND_BLOCKED
            gs.effective_remaining = 0.0 if gs.effective_remaining is None else min(gs.effective_remaining, 0.0)
            for w in exhausted:
                gs.reasons.append(f"{w.window_type} window reported 0% remaining at {w.observed_at}")
                if w.reset_status in (POSSIBLE, PASSED):
                    gs.refresh_required = True
                    gs.reasons.append(f"reset date {w.reset_date or w.reset_at} "
                                      f"({'has passed' if w.reset_status == PASSED else 'may have passed'}); "
                                      "exhaustion stays blocking until a fresh snapshot shows remaining quota")
            for lt in latches:
                if lt["evidence"] != "snapshot":
                    gs.refresh_required = True
                    gs.reasons.append(f"latched by provider failure ({lt['reason']}"
                                      f"{'; scope ambiguous' if lt['scope_ambiguous'] else ''})")
            if not gs.refresh_required and any(w.freshness_status != FRESH for w in exhausted):
                gs.refresh_required = True
                gs.reasons.append("exhaustion evidence is stale; blocking until fresh evidence confirms availability")
            return gs
        missing = [w for w in windows if w.freshness_status != FRESH]
        if not missing:
            gs.availability_status, gs.freshness_status = AVAILABLE, FRESH
            gs.band = band_for(gs.effective_remaining, th)
            return gs
        stale = any(w.freshness_status == STALE for w in windows)
        gs.availability_status = STALE if stale else UNKNOWN
        gs.freshness_status = STALE if stale else UNKNOWN
        gs.band = None
        gs.refresh_required = stale
        for w in missing:
            gs.reasons.append(f"{w.window_type}: {'; '.join(w.notes) or w.freshness_status}")
        return gs

    def evaluate_all(self) -> dict[str, GroupState]:
        return {gid: self.evaluate_group(gid) for gid in sorted(self.config.groups)}

    # ------------------------------------------------------------------ live refresh
    def live_groups(self, provider: str) -> list[GroupConfig]:
        return [g for g in self.config.groups.values() if g.provider == provider and g.source_kind == "live"]

    def refresh_live(self, provider: str, force: bool = False) -> dict[str, Any]:
        """Read the provider's own usage command (never a model). Honours the live cache TTL."""
        groups = self.live_groups(provider)
        if not groups:
            return {"provider": provider, "supported": False,
                    "detail": "no verified programmatic quota command; use `quota set` with an operator snapshot"}
        if not force:
            states = [self.evaluate_group(g.id) for g in groups]
            if all(w.freshness_status == FRESH and w.source_kind == "live" for s in states for w in s.windows):
                return {"provider": provider, "supported": True, "refreshed": False,
                        "detail": f"live snapshot is within the {int(self.config.freshness_live_s)}s cache window"}
        fetch = self.fetchers.get(provider)
        if fetch is None:
            return {"provider": provider, "supported": True, "refreshed": False, "error": "no fetcher configured"}
        usage = fetch()
        if not (usage.get("supported") and usage.get("available") and usage.get("groups")):
            return {"provider": provider, "supported": True, "refreshed": False,
                    "error": usage.get("error") or usage.get("detail") or "usage command returned no groups"}
        recorded, unmapped = [], []
        stamp = iso(self.clock.now())
        for ug in usage["groups"]:
            g = self.config.group_for_live(provider, ug.get("name") or "")
            if g is None:
                unmapped.append(ug.get("name"))
                continue
            for b in ug.get("buckets", []):
                window = LIVE_WINDOW_MAP.get(str(b.get("window")))
                frac = b.get("remaining_fraction")
                if window not in g.windows or isinstance(frac, bool) or not isinstance(frac, (int, float)):
                    unmapped.append(f"{ug.get('name')}/{b.get('window')}")
                    continue
                reset = b.get("reset_time") if isinstance(b.get("reset_time"), str) else None
                try:
                    sid = self.record_snapshot(
                        quota_group=g.id, window_type=window, observed_at=stamp,
                        remaining_percentage=round(max(0.0, min(1.0, frac)) * 100, 4), reset_at=reset,
                        source=f"live: {provider} usage command", source_kind="live",
                        evidence_reference=f"{provider} usage --json at {stamp}")
                    recorded.append({"quota_group": g.id, "window": window, "snapshot_id": sid})
                except ConfigError as exc:
                    unmapped.append(f"{ug.get('name')}/{b.get('window')}: {exc}")
        return {"provider": provider, "supported": True, "refreshed": True, "recorded": recorded,
                "unmapped": unmapped}

    # ------------------------------------------------------------------ operator facts
    def set_fact(self, key: str, value: str, source: str) -> None:
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO facts(key, value, observed_at, source) VALUES (?,?,?,?)",
                      (key, value, iso(self.clock.now()), source))

    def get_fact(self, key: str) -> dict[str, Any] | None:
        with self.db.read() as c:
            r = c.execute("SELECT * FROM facts WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    def delete_fact(self, key: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM facts WHERE key=?", (key,))

    def overage_confirmed(self, provider: str) -> bool:
        f = self.get_fact(f"overage_protection:{provider}")
        return bool(f and f["value"] == "confirmed")

    def trial_status(self, provider: str) -> dict[str, Any]:
        f = self.get_fact(f"trial_expiry:{provider}")
        if not f:
            return {"recorded": False}
        expiry = date.fromisoformat(f["value"])
        today = self.clock.now().date()
        return {"recorded": True, "expiry_date": f["value"], "expired": today >= expiry,
                "days_remaining": (expiry - today).days, "source": f["source"]}
