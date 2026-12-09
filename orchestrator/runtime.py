"""Builds the Phase 4C runtime services (state DB, quota, circuits, budgets, task state) from config."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .budget import BudgetManager, BudgetSettings
from .circuit import CircuitSettings, CircuitStore
from .clock import Clock, SystemClock
from .config import Config
from .quota.config import QuotaConfig, load_quota_config
from .quota.manager import QuotaManager
from .state import StateDB
from .taskstate import TaskStateStore


@dataclass
class Runtime:
    config: Config
    clock: Clock
    db: StateDB
    quota_config: QuotaConfig
    quota: QuotaManager
    circuits: CircuitStore
    budgets: BudgetManager
    tasks: TaskStateStore

    def fetchers(self, adapter_factory: Callable[[str], Any]) -> None:
        """Wire live quota fetchers to the adapters' read-only usage commands (never a model call)."""
        for provider in {g.provider for g in self.quota_config.groups.values() if g.source_kind == "live"}:
            self.quota.fetchers[provider] = (lambda p=provider: adapter_factory(p).get_usage())


def build_runtime(config: Config, clock: Clock | None = None,
                  adapter_factory: Callable[[str], Any] | None = None) -> Runtime:
    clock = clock or SystemClock()
    db = StateDB(config.state_dir / "state.db")
    qc = load_quota_config(config.quota_config_path)
    quota = QuotaManager(qc, db, clock)
    cb = config.raw["circuit_breaker"]
    circuits = CircuitStore(db, clock, CircuitSettings(
        failure_threshold=int(cb["failure_threshold"]), transient_cooldown_s=float(cb["transient_cooldown_seconds"]),
        observation_window_s=float(cb["observation_window_seconds"])), quota=quota)
    b = config.raw["budgets"]
    budgets = BudgetManager(db, clock, BudgetSettings(
        max_concurrent_workers=int(config.execution["max_concurrent_workers"]),
        max_attempts_per_task=int(b["max_attempts_per_task"]),
        max_calls_per_provider_per_hour=int(b["max_calls_per_provider_per_hour"]),
        max_calls_per_provider_per_day=int(b["max_calls_per_provider_per_day"]),
        max_attempt_seconds=float(b["max_attempt_seconds"]), max_task_seconds=float(b["max_task_seconds"]),
        unknown_quota_calls_per_hour=int(b["unknown_quota_calls_per_hour"]),
        unknown_quota_calls_per_day=int(b["unknown_quota_calls_per_day"]),
        stale_reservation_grace_seconds=float(b["stale_reservation_grace_seconds"])))
    rt = Runtime(config, clock, db, qc, quota, circuits, budgets, TaskStateStore(db, clock))
    if adapter_factory is None:
        from .providers import get_adapter

        adapter_factory = lambda name: get_adapter(name, config)  # noqa: E731
    rt.fetchers(adapter_factory)
    return rt
