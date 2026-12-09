"""Phase 4B: deterministic, capability-aware task routing (recommendations only).

Nothing in this package invokes a model or executes a task.
"""

from .classifier import classify
from .engine import (APPROVAL_REQUIRED, DECISION_STATUSES, DELEGATE, DIRECT_EXECUTION, INVALID_TASK,
                     NO_ELIGIBLE_PROVIDER, HarnessView, Router, RoutingDecision, explain)
from .policy import RoutingPolicies, apply_project_override, load_policies, parse_policies
from .quota import LiveAdapterQuotaSource, StaticQuotaSource, UnknownQuotaSource
from .registry import ModelRecord, ModelRegistry, apply_discovery, load_registry, parse_registry
from .schema import TaskSpec, TaskValidationError

__all__ = [
    "APPROVAL_REQUIRED", "DECISION_STATUSES", "DELEGATE", "DIRECT_EXECUTION", "INVALID_TASK",
    "NO_ELIGIBLE_PROVIDER", "HarnessView", "Router", "RoutingDecision", "explain", "classify",
    "RoutingPolicies", "apply_project_override", "load_policies", "parse_policies",
    "LiveAdapterQuotaSource", "StaticQuotaSource", "UnknownQuotaSource",
    "ModelRecord", "ModelRegistry", "apply_discovery", "load_registry", "parse_registry",
    "TaskSpec", "TaskValidationError",
]
