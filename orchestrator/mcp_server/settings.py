"""MCP server settings: output limits, routing-decision expiry, session ceilings."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT
from ..errors import ConfigError

SETTINGS_ENV_VAR = "ORCHESTRATOR_MCP_CONFIG"
DEFAULT_PATHS = (PROJECT_ROOT / "config" / "mcp.local.json", PROJECT_ROOT / "config" / "mcp.json")

DEFAULTS: dict[str, Any] = {
    "schema_version": 1,
    "server": {"live_execution_enabled": True, "routing_decision_ttl_seconds": 600, "execution_stale_seconds": 900},
    "limits": {"max_result_chars": 6000, "max_response_chars": 24000, "max_list_items": 25,
               "max_models_page_size": 25, "max_models_offset": 1000, "max_blockers": 20,
               "max_task_status_attempts": 10, "max_status_tasks": 10},
    "authorization": {"default_session_minutes": 30, "max_session_minutes": 120, "max_session_attempts": 4},
    # Phase 4E. live_write_enabled stays false until the operator completes the canary procedure
    # (docs/MULTI_AGENT_EXECUTION.md). Dry-runs, planning, inspection and integration proposals always work.
    "engineering": {"live_write_enabled": False, "max_write_concurrency": 1, "require_head_equals_base": True,
                    "max_plan_subtasks": 32, "max_diff_files": 50, "max_patch_chars": 6000,
                    "envelope_max_chars": 6000, "worktree_root": None, "verification_config": None},
}


@dataclass(frozen=True)
class McpSettings:
    raw: dict[str, Any]
    path: Path | None = None

    @property
    def live_execution_enabled(self) -> bool:
        return bool(self.raw["server"]["live_execution_enabled"])

    @property
    def decision_ttl_s(self) -> float:
        return float(self.raw["server"]["routing_decision_ttl_seconds"])

    @property
    def execution_stale_s(self) -> float:
        return float(self.raw["server"]["execution_stale_seconds"])

    def limit(self, name: str) -> int:
        return int(self.raw["limits"][name])

    def auth(self, name: str) -> int:
        return int(self.raw["authorization"][name])

    def eng(self, name: str):
        return self.raw["engineering"][name]


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def validate(raw: dict[str, Any]) -> None:
    unknown_top = set(raw) - set(DEFAULTS)
    if unknown_top:
        raise ConfigError(f"mcp settings: unknown top-level keys {sorted(unknown_top)}")
    for section, spec in DEFAULTS.items():
        if isinstance(spec, dict):
            if not isinstance(raw.get(section), dict):
                raise ConfigError(f"mcp settings: {section} must be an object")
            unknown = set(raw[section]) - set(spec)
            if unknown:
                raise ConfigError(f"mcp settings: unknown keys in {section}: {sorted(unknown)}")
            for k, default in spec.items():
                v = raw[section][k]
                if isinstance(default, bool):
                    ok = isinstance(v, bool)
                elif default is None:
                    ok = v is None or (isinstance(v, str) and bool(v.strip()))
                else:
                    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
                if not ok:
                    raise ConfigError(f"mcp settings: {section}.{k} has an invalid value {v!r}")
    a = raw["authorization"]
    if a["default_session_minutes"] > a["max_session_minutes"]:
        raise ConfigError("mcp settings: default_session_minutes exceeds max_session_minutes")
    if not 1 <= raw["engineering"]["max_write_concurrency"] <= 2:
        raise ConfigError("mcp settings: engineering.max_write_concurrency must be 1 or 2")
    if raw["limits"]["max_result_chars"] > raw["limits"]["max_response_chars"]:
        raise ConfigError("mcp settings: max_result_chars exceeds max_response_chars")


def load_settings(path: str | os.PathLike[str] | None = None, overrides: dict[str, Any] | None = None) -> McpSettings:
    chosen: Path | None = None
    if path:
        chosen = Path(path)
    elif os.environ.get(SETTINGS_ENV_VAR):
        chosen = Path(os.environ[SETTINGS_ENV_VAR])
    else:
        chosen = next((p for p in DEFAULT_PATHS if p.is_file()), None)
    user: dict[str, Any] = {}
    if chosen is not None:
        if not chosen.is_file():
            raise ConfigError(f"mcp settings file not found: {chosen}")
        try:
            user = json.loads(chosen.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {chosen}: {exc}") from None
        user.pop("_comment", None)
    raw = _merge(DEFAULTS, user)
    if overrides:
        raw = _merge(raw, overrides)
    validate(raw)
    return McpSettings(raw, chosen)
