"""Quota configuration (version-controlled): groups, windows, reset schedules, freshness, thresholds.

This file describes *structure only*. Observed values (percentages, reset dates) are runtime
snapshots stored in SQLite and are never part of configuration or routing logic.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError

WINDOW_TYPES = ("session", "five_hour", "daily", "weekly", "monthly")
RESET_TYPES = ("monthly_day", "none")
GROUP_KINDS = ("agent_capacity", "monitoring_only", "native_orchestrator")
SOURCE_KINDS = ("live", "manual")
PROVIDERS = ("claude_code", "cursor", "antigravity")
# Bucket window ids reported by `agy usage --json` -> normalised window types.
LIVE_WINDOW_MAP = {"weekly": "weekly", "5h": "five_hour", "five_hour": "five_hour", "daily": "daily",
                   "monthly": "monthly", "session": "session"}


@dataclass(frozen=True)
class GroupConfig:
    id: str
    provider: str
    label: str
    kind: str
    windows: tuple[str, ...]
    source_kind: str
    reset: dict[str, Any]
    live_group_names: tuple[str, ...] = ()
    notes: str = ""

    @property
    def agent_capacity(self) -> bool:
        return self.kind == "agent_capacity"


@dataclass(frozen=True)
class QuotaConfig:
    groups: dict[str, GroupConfig]
    freshness_live_s: float
    freshness_manual_s: dict[str, float]
    thresholds: dict[str, float]
    unknown_quota: dict[str, Any]
    clock_skew_s: float = 300.0
    source: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def freshness_seconds(self, group: GroupConfig, source_kind: str) -> float:
        if source_kind == "live":
            return self.freshness_live_s
        return self.freshness_manual_s.get(group.provider, self.freshness_manual_s["default"])

    def group_for_live(self, provider: str, reported_name: str) -> GroupConfig | None:
        for g in self.groups.values():
            if g.provider == provider and reported_name in g.live_group_names:
                return g
        return None


def _req(cond: bool, msg: str) -> None:
    if not cond:
        raise ConfigError(msg)


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def parse_quota_config(raw: Any, source: str | None = None) -> QuotaConfig:
    _req(isinstance(raw, dict), "quota config root must be a JSON object")
    _req(raw.get("schema_version") == 1, "quota config schema_version must be 1")
    bad = sorted(set(raw) - {"schema_version", "_comment", "freshness_seconds", "thresholds", "unknown_quota",
                              "groups", "clock_skew_seconds"})
    _req(not bad, f"quota config has unknown keys {bad}")

    fr = raw.get("freshness_seconds")
    _req(isinstance(fr, dict) and _num(fr.get("antigravity_live")) and fr["antigravity_live"] > 0,
         "freshness_seconds.antigravity_live must be a positive number")
    manual = fr.get("manual")
    _req(isinstance(manual, dict) and _num(manual.get("default")) and manual["default"] > 0,
         "freshness_seconds.manual.default must be a positive number")
    for k, v in manual.items():
        _req(k == "default" or k in PROVIDERS, f"freshness_seconds.manual.{k} is not a provider")
        _req(_num(v) and v > 0, f"freshness_seconds.manual.{k} must be a positive number")

    th = raw.get("thresholds")
    keys = ("normal_above", "economical_above", "shift_above", "reserve_above")
    _req(isinstance(th, dict) and set(th) == set(keys), f"thresholds must define exactly {list(keys)}")
    vals = [th[k] for k in keys]
    _req(all(_num(v) and 0 < v < 1 for v in vals) and vals == sorted(vals, reverse=True)
         and len(set(vals)) == 4, "thresholds must be strictly decreasing fractions in (0, 1)")

    uq = raw.get("unknown_quota")
    _req(isinstance(uq, dict) and set(uq) == {"require_overage_protection_confirmation"}
         and uq["require_overage_protection_confirmation"] is True,
         "unknown_quota.require_overage_protection_confirmation must be true (fixed safety guarantee)")

    graw = raw.get("groups")
    _req(isinstance(graw, dict) and graw, "groups must be a non-empty object")
    groups: dict[str, GroupConfig] = {}
    for gid, g in graw.items():
        where = f"groups.{gid}"
        _req(isinstance(g, dict), f"{where} must be an object")
        bad = sorted(set(g) - {"provider", "label", "kind", "windows", "source_kind", "reset", "live_group_names",
                                "notes"})
        _req(not bad, f"{where} has unknown keys {bad}")
        _req(g.get("provider") in PROVIDERS, f"{where}.provider must be one of {PROVIDERS}")
        _req(g.get("kind") in GROUP_KINDS, f"{where}.kind must be one of {GROUP_KINDS}")
        w = g.get("windows")
        _req(isinstance(w, list) and w and set(w) <= set(WINDOW_TYPES) and len(set(w)) == len(w),
             f"{where}.windows must be a non-empty list within {WINDOW_TYPES}")
        _req(g.get("source_kind") in SOURCE_KINDS, f"{where}.source_kind must be one of {SOURCE_KINDS}")
        reset = g.get("reset", {"type": "none"})
        _req(isinstance(reset, dict) and reset.get("type") in RESET_TYPES,
             f"{where}.reset.type must be one of {RESET_TYPES}")
        if reset["type"] == "monthly_day":
            _req(isinstance(reset.get("day"), int) and 1 <= reset["day"] <= 31,
                 f"{where}.reset.day must be an integer 1..31 (calendar day of month)")
        lg = g.get("live_group_names", [])
        _req(isinstance(lg, list) and all(isinstance(x, str) for x in lg), f"{where}.live_group_names must be a list")
        _req(bool(lg) == (g["source_kind"] == "live"),
             f"{where}: live_group_names is required exactly when source_kind is 'live'")
        groups[gid] = GroupConfig(id=gid, provider=g["provider"], label=str(g.get("label", gid)), kind=g["kind"],
                                  windows=tuple(w), source_kind=g["source_kind"], reset=dict(reset),
                                  live_group_names=tuple(lg), notes=str(g.get("notes", "")))
    skew = raw.get("clock_skew_seconds", 300)
    _req(_num(skew) and 0 <= skew <= 3600, "clock_skew_seconds must be in [0, 3600]")
    return QuotaConfig(groups=groups, freshness_live_s=float(fr["antigravity_live"]),
                       freshness_manual_s={k: float(v) for k, v in manual.items()}, thresholds=dict(th),
                       unknown_quota=dict(uq), clock_skew_s=float(skew), source=source, raw=raw)


def load_quota_config(path: str | Path) -> QuotaConfig:
    path = Path(path)
    _req(path.is_file(), f"quota config not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from None
    return parse_quota_config(raw, source=str(path))
