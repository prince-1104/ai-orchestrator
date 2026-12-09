"""JSON configuration loading and validation.

Phase 4A policy is enforced here, not merely defaulted: a config that enables paid
API fallback, disables the subscription-only policy, raises concurrency above one
or allows any execution mode other than ``analysis`` is rejected outright.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATHS = (
    PROJECT_ROOT / "config" / "orchestrator.local.json",
    PROJECT_ROOT / "config" / "orchestrator.json",
)
CONFIG_ENV_VAR = "ORCHESTRATOR_CONFIG"

PROVIDER_NAMES = ("claude_code", "cursor", "antigravity")
PHASE_4A_ALLOWED_MODES = frozenset({"analysis"})
EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")

DEFAULTS: dict[str, Any] = {
    "schema_version": 1,
    "policy": {
        "subscription_only": True,
        "allow_paid_api_fallback": False,
        "stop_on_billing_ambiguity": True,
    },
    "execution": {
        "max_concurrent_workers": 1,
        "allowed_execution_modes": ["analysis"],
        "default_effort": "medium",
        "max_output_bytes": 1_048_576,
        "max_prompt_chars": 16_000,
        "env_passthrough": [],
    },
    "logging": {"path": "logs/usage.jsonl"},
    "workspace": {"root": None},
    "routing": {
        "registry_path": "config/model_registry.json",
        "policies_path": "config/routing_policies.json",
    },
    # Phase 4C. Runtime state (quota snapshots, circuits, budgets, attempts, task state) is kept
    # outside version control; ``dir: null`` means <project>/runtime next to the log directory.
    "state": {"dir": None},
    "quota": {"config_path": "config/quota.json"},
    "budgets": {
        "max_attempts_per_task": 2,
        "max_calls_per_provider_per_hour": 6,
        "max_calls_per_provider_per_day": 20,
        "max_attempt_seconds": 300,
        "max_task_seconds": 600,
        "unknown_quota_calls_per_hour": 2,
        "unknown_quota_calls_per_day": 5,
        "stale_reservation_grace_seconds": 120,
    },
    "circuit_breaker": {
        "failure_threshold": 3,
        "transient_cooldown_seconds": 300,
        "observation_window_seconds": 900,
        "half_open_probes": 1,
    },
    "coordinator": {
        "fallback": {
            "enabled": True,
            "execution_modes": ["analysis"],
            "recoverable_failures": ["QUOTA_EXHAUSTED", "TRANSIENT_NETWORK_FAILURE", "INVALID_MODEL"],
            "require_unchanged_workspace": True,
        },
    },
    "providers": {
        "claude_code": {
            "enabled": True,
            "executable": "claude",
            "headless_execution_enabled": False,
            "timeout_seconds": 300,
            "discovery_timeout_seconds": 60,
            "verified_models": [],
            "default_model": None,
        },
        "cursor": {
            "enabled": True,
            "executable": "agent",
            "timeout_seconds": 300,
            "discovery_timeout_seconds": 60,
            "bedrock_check_timeout_seconds": 15,
            "verified_models": [],
            "default_model": None,
        },
        "antigravity": {
            "enabled": True,
            "executable": "agy",
            "timeout_seconds": 300,
            "discovery_timeout_seconds": 60,
            "verified_models": [],
            "default_model": None,
        },
    },
}


@dataclass
class ProviderConfig:
    name: str
    enabled: bool
    executable: str
    timeout_seconds: float
    discovery_timeout_seconds: float
    verified_models: list[str]
    default_model: str | None
    extra: dict[str, Any] = field(default_factory=dict)
    # Test hook: run this argv prefix instead of resolving ``executable``.
    command_override: list[str] | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return self.extra.get(key, default)


@dataclass
class Config:
    raw: dict[str, Any]
    path: Path | None
    providers: dict[str, ProviderConfig]

    @property
    def policy(self) -> dict[str, Any]:
        return self.raw["policy"]

    @property
    def execution(self) -> dict[str, Any]:
        return self.raw["execution"]

    @property
    def log_path(self) -> Path:
        p = Path(self.raw["logging"]["path"])
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def state_dir(self) -> Path:
        explicit = self.raw["state"].get("dir")
        if explicit:
            p = Path(explicit)
            return p if p.is_absolute() else PROJECT_ROOT / p
        return self.log_path.parent.parent / "runtime"

    @property
    def quota_config_path(self) -> Path:
        p = Path(self.raw["quota"]["config_path"])
        return p if p.is_absolute() else PROJECT_ROOT / p

    @property
    def workspace_root(self) -> Path | None:
        root = self.raw["workspace"].get("root")
        return Path(root) if root else None

    def summary(self) -> dict[str, Any]:
        return {
            "path": str(self.path) if self.path else None,
            "policy": self.policy,
            "execution": {k: v for k, v in self.execution.items() if k != "env_passthrough"},
            "enabled_providers": [n for n, p in self.providers.items() if p.enabled],
            "log_path": str(self.log_path),
        }


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def validate(raw: dict[str, Any]) -> None:
    _require(raw.get("schema_version") == 1, "schema_version must be 1")

    policy = raw["policy"]
    _require(policy.get("subscription_only") is True, "policy.subscription_only must be true in Phase 4A")
    _require(policy.get("allow_paid_api_fallback") is False, "policy.allow_paid_api_fallback must be false")
    _require(policy.get("stop_on_billing_ambiguity") is True, "policy.stop_on_billing_ambiguity must be true")

    ex = raw["execution"]
    _require(ex.get("max_concurrent_workers") == 1, "execution.max_concurrent_workers must be 1 in Phase 4A")
    modes = ex.get("allowed_execution_modes")
    _require(isinstance(modes, list) and modes, "execution.allowed_execution_modes must be a non-empty list")
    bad = set(modes) - PHASE_4A_ALLOWED_MODES
    _require(not bad, f"execution modes not allowed in Phase 4A: {sorted(bad)}")
    _require(ex.get("default_effort") in EFFORT_LEVELS, f"execution.default_effort must be one of {EFFORT_LEVELS}")
    for key in ("max_output_bytes", "max_prompt_chars"):
        _require(isinstance(ex.get(key), int) and ex[key] > 0, f"execution.{key} must be a positive integer")
    _require(isinstance(ex.get("env_passthrough"), list), "execution.env_passthrough must be a list")
    from .billing import is_forbidden_env_name  # local import avoids a cycle

    for name in ex["env_passthrough"]:
        _require(isinstance(name, str), "env_passthrough entries must be strings")
        _require(not is_forbidden_env_name(name), f"env_passthrough may not include credential/gateway variable {name!r}")

    routing = raw.get("routing")
    _require(isinstance(routing, dict), "routing must be an object")
    _require(not (set(routing) - {"registry_path", "policies_path"}),
             f"routing has unknown keys {sorted(set(routing) - {'registry_path', 'policies_path'})}")
    for key in ("registry_path", "policies_path"):
        _require(isinstance(routing.get(key), str) and routing[key].endswith(".json"),
                 f"routing.{key} must be a path to a .json file")

    _validate_phase4c(raw)

    providers = raw.get("providers", {})
    unknown = set(providers) - set(PROVIDER_NAMES)
    _require(not unknown, f"unknown providers: {sorted(unknown)}")
    for name in PROVIDER_NAMES:
        p = providers[name]
        _require(isinstance(p.get("enabled"), bool), f"providers.{name}.enabled must be boolean")
        _require(isinstance(p.get("executable"), str) and p["executable"], f"providers.{name}.executable required")
        for key in ("timeout_seconds", "discovery_timeout_seconds"):
            v = p.get(key)
            _require(isinstance(v, (int, float)) and 0 < v <= 3600, f"providers.{name}.{key} must be in (0, 3600]")
        models = p.get("verified_models")
        _require(isinstance(models, list) and all(isinstance(m, str) and m for m in models),
                 f"providers.{name}.verified_models must be a list of strings")
        dm = p.get("default_model")
        _require(dm is None or dm in models, f"providers.{name}.default_model must be null or listed in verified_models")


def _validate_phase4c(raw: dict[str, Any]) -> None:
    from .failures import FALLBACK_ELIGIBLE_MAX

    st = raw["state"]
    _require(isinstance(st, dict) and set(st) <= {"dir"} and (st.get("dir") is None or isinstance(st["dir"], str)),
             "state must be {dir: string|null}")
    q = raw["quota"]
    _require(isinstance(q, dict) and set(q) <= {"config_path"} and isinstance(q.get("config_path"), str)
             and q["config_path"].endswith(".json"), "quota.config_path must be a path to a .json file")

    b = raw["budgets"]
    keys = {"max_attempts_per_task", "max_calls_per_provider_per_hour", "max_calls_per_provider_per_day",
            "max_attempt_seconds", "max_task_seconds", "unknown_quota_calls_per_hour",
            "unknown_quota_calls_per_day", "stale_reservation_grace_seconds"}
    _require(isinstance(b, dict) and set(b) <= keys, f"budgets has unknown keys {sorted(set(b) - keys)}")
    for k in keys:
        v = b.get(k)
        _require(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0, f"budgets.{k} must be positive")
    _require(1 <= b["max_attempts_per_task"] <= 3 and isinstance(b["max_attempts_per_task"], int),
             "budgets.max_attempts_per_task must be an integer 1..3 (hard ceiling)")
    _require(b["max_attempt_seconds"] <= b["max_task_seconds"],
             "budgets.max_attempt_seconds may not exceed budgets.max_task_seconds")
    _require(b["max_calls_per_provider_per_hour"] <= b["max_calls_per_provider_per_day"],
             "hourly call budget may not exceed the daily call budget")

    cb = raw["circuit_breaker"]
    _require(isinstance(cb, dict) and set(cb) <= {"failure_threshold", "transient_cooldown_seconds",
                                                   "observation_window_seconds", "half_open_probes"},
             "circuit_breaker has unknown keys")
    for k in ("failure_threshold", "transient_cooldown_seconds", "observation_window_seconds"):
        _require(isinstance(cb.get(k), (int, float)) and cb[k] > 0, f"circuit_breaker.{k} must be positive")
    _require(cb.get("half_open_probes") == 1, "circuit_breaker.half_open_probes must be 1")

    co = raw["coordinator"]
    _require(isinstance(co, dict) and set(co) <= {"fallback"}, "coordinator has unknown keys")
    fb = co["fallback"]
    _require(isinstance(fb, dict) and set(fb) <= {"enabled", "execution_modes", "recoverable_failures",
                                                   "require_unchanged_workspace"}, "coordinator.fallback has unknown keys")
    _require(isinstance(fb.get("enabled"), bool), "coordinator.fallback.enabled must be boolean")
    _require(fb.get("execution_modes") == ["analysis"] or fb.get("execution_modes") == [],
             "coordinator.fallback.execution_modes may only be ['analysis'] (analysis-only fallback policy)")
    _require(fb.get("require_unchanged_workspace") is True,
             "coordinator.fallback.require_unchanged_workspace must be true")
    allowed = {k.value for k in FALLBACK_ELIGIBLE_MAX}
    rec = fb.get("recoverable_failures")
    _require(isinstance(rec, list) and set(rec) <= allowed,
             f"coordinator.fallback.recoverable_failures may only contain {sorted(allowed)}; billing ambiguity, "
             "permission denial, ambiguous execution, side effects and unsafe requests never permit fallback")


def load_config(path: str | os.PathLike[str] | None = None, overrides: dict[str, Any] | None = None) -> Config:
    """Load config from ``path``, $ORCHESTRATOR_CONFIG, or the default locations."""
    chosen: Path | None = None
    if path:
        chosen = Path(path)
        if not chosen.is_file():
            raise ConfigError(f"config file not found: {chosen}")
    elif os.environ.get(CONFIG_ENV_VAR):
        chosen = Path(os.environ[CONFIG_ENV_VAR])
        if not chosen.is_file():
            raise ConfigError(f"{CONFIG_ENV_VAR} points to a missing file: {chosen}")
    else:
        chosen = next((p for p in DEFAULT_CONFIG_PATHS if p.is_file()), None)

    user: dict[str, Any] = {}
    if chosen is not None:
        try:
            user = json.loads(chosen.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON in {chosen}: {exc}") from None
        _require(isinstance(user, dict), "config root must be a JSON object")
    user.pop("_comment", None)

    raw = _merge(DEFAULTS, user)
    if overrides:
        raw = _merge(raw, overrides)
    validate(raw)

    providers = {}
    known = {"enabled", "executable", "timeout_seconds", "discovery_timeout_seconds", "verified_models",
             "default_model", "command_override"}
    for name in PROVIDER_NAMES:
        p = raw["providers"][name]
        providers[name] = ProviderConfig(
            name=name,
            enabled=p["enabled"],
            executable=p["executable"],
            timeout_seconds=float(p["timeout_seconds"]),
            discovery_timeout_seconds=float(p["discovery_timeout_seconds"]),
            verified_models=list(p["verified_models"]),
            default_model=p["default_model"],
            extra={k: v for k, v in p.items() if k not in known},
            command_override=p.get("command_override"),
        )
    return Config(raw=raw, path=chosen, providers=providers)
