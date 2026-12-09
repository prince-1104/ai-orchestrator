"""Validated task specification for routing.

The master orchestrator (Claude Code) classifies a task semantically and hands the
router a :class:`TaskSpec`. Validation is strict: unknown fields, unknown enum values
and malformed paths are rejected rather than coerced, so a typo can never quietly
select a weaker routing policy.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import PurePath, PurePosixPath, PureWindowsPath
from typing import Any, Iterable

TASK_TYPES = (
    "exploration", "documentation", "backend", "frontend", "refactoring", "testing",
    "debugging", "architecture", "security_review", "code_review", "shell_operation",
)
COMPLEXITIES = ("trivial", "simple", "moderate", "complex", "critical")
RISK_LEVELS = ("low", "medium", "high", "critical")
EFFORTS = ("low", "medium", "high", "maximum")
# What the task needs from whoever executes it. "edit" is never auto-routable in
# Phase 4B: the harness only permits read-only "analysis" delegation.
TASK_EXECUTION_MODES = ("analysis", "edit")
SENSITIVE_OPERATIONS = (
    "production_infrastructure", "destructive_operation", "database_migration",
    "security_sensitive_change", "credential_handling",
)
# Who produced the classification. Keyword suggestions are never authoritative.
CLASSIFICATION_SOURCES = ("orchestrator", "user", "keyword_suggestion")

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")
MAX_OBJECTIVE_CHARS = 4000
MAX_LIST_ITEMS = 200
MAX_ITEM_CHARS = 1024

FIELDS = (
    "task_id", "objective", "task_type", "complexity", "risk_level", "required_capabilities",
    "recommended_effort", "execution_mode", "relevant_files", "acceptance_criteria", "workspace",
    "preferred_provider", "preferred_model", "sensitive_operations", "classification_source",
)
REQUIRED_FIELDS = ("task_id", "objective", "task_type", "complexity", "risk_level", "workspace")


def rank(scale: tuple[str, ...], value: str) -> int:
    return scale.index(value)


class TaskValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    objective: str
    task_type: str
    complexity: str
    risk_level: str
    workspace: str
    required_capabilities: tuple[str, ...] = ()
    recommended_effort: str | None = None
    execution_mode: str = "analysis"
    relevant_files: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    preferred_provider: str | None = None
    preferred_model: str | None = None
    sensitive_operations: tuple[str, ...] = ()
    classification_source: str = "orchestrator"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k, v in d.items():
            if isinstance(v, tuple):
                d[k] = list(v)
        return d

    @classmethod
    def from_dict(cls, data: Any, capability_vocabulary: Iterable[str] | None = None,
                  provider_names: Iterable[str] | None = None) -> "TaskSpec":
        errors: list[str] = []
        if not isinstance(data, dict):
            raise TaskValidationError(["task must be a JSON object"])
        data = {k: v for k, v in data.items() if k != "_comment"}
        unknown = sorted(set(data) - set(FIELDS))
        if unknown:
            errors.append(f"unknown task fields: {unknown}")
        for name in REQUIRED_FIELDS:
            if data.get(name) in (None, ""):
                errors.append(f"{name} is required")

        def text(name: str, max_chars: int = MAX_ITEM_CHARS, optional: bool = False) -> str | None:
            value = data.get(name)
            if value is None:
                return None
            if not isinstance(value, str) or (not value.strip() and not optional):
                errors.append(f"{name} must be a non-empty string")
                return None
            if "\x00" in value:
                errors.append(f"{name} contains a NUL character")
                return None
            if len(value) > max_chars:
                errors.append(f"{name} exceeds {max_chars} characters")
                return None
            return value

        def enum(name: str, allowed: tuple[str, ...], default: str | None = None) -> str | None:
            value = data.get(name, default)
            if value is None:
                return None
            if value not in allowed:
                errors.append(f"{name} {value!r} is not one of {list(allowed)}")
                return None
            return value

        def str_list(name: str, allowed: Iterable[str] | None = None) -> tuple[str, ...]:
            value = data.get(name, [])
            if value is None:
                return ()
            if not isinstance(value, list):
                errors.append(f"{name} must be a list")
                return ()
            if len(value) > MAX_LIST_ITEMS:
                errors.append(f"{name} has more than {MAX_LIST_ITEMS} items")
                return ()
            out = []
            allowed_set = set(allowed) if allowed is not None else None
            for item in value:
                if not isinstance(item, str) or not item.strip() or "\x00" in item or len(item) > MAX_ITEM_CHARS:
                    errors.append(f"{name} entries must be non-empty strings without NUL (<= {MAX_ITEM_CHARS} chars)")
                    return ()
                if allowed_set is not None and item not in allowed_set:
                    errors.append(f"{name} entry {item!r} is not one of {sorted(allowed_set)}")
                    continue
                out.append(item)
            # Order-independent, duplicate-free: keeps routing deterministic.
            return tuple(sorted(set(out))) if allowed_set is not None else tuple(dict.fromkeys(out))

        task_id = text("task_id", 128)
        if task_id is not None and not TASK_ID_RE.match(task_id):
            errors.append("task_id must match [A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
        objective = text("objective", MAX_OBJECTIVE_CHARS)
        workspace = text("workspace")
        task_type = enum("task_type", TASK_TYPES)
        complexity = enum("complexity", COMPLEXITIES)
        risk = enum("risk_level", RISK_LEVELS)
        effort = enum("recommended_effort", EFFORTS)
        mode = enum("execution_mode", TASK_EXECUTION_MODES, "analysis")
        source = enum("classification_source", CLASSIFICATION_SOURCES, "orchestrator")
        caps = str_list("required_capabilities", capability_vocabulary)
        sensitive = str_list("sensitive_operations", SENSITIVE_OPERATIONS)
        files = str_list("relevant_files")
        criteria = str_list("acceptance_criteria")
        preferred_provider = text("preferred_provider", 64)
        if preferred_provider is not None and provider_names is not None and preferred_provider not in set(provider_names):
            errors.append(f"preferred_provider {preferred_provider!r} is not one of {sorted(provider_names)}")
        preferred_model = text("preferred_model", 200)

        if workspace and files:
            errors.extend(_check_relevant_files(workspace, files))

        if errors:
            raise TaskValidationError(errors)
        return cls(
            task_id=task_id, objective=objective, task_type=task_type, complexity=complexity,
            risk_level=risk, workspace=workspace, required_capabilities=caps,
            recommended_effort=effort, execution_mode=mode, relevant_files=files,
            acceptance_criteria=criteria, preferred_provider=preferred_provider,
            preferred_model=preferred_model, sensitive_operations=sensitive,
            classification_source=source,
        )


def _pure(path: str) -> PurePath:
    return PureWindowsPath(path) if ("\\" in path or re.match(r"^[A-Za-z]:", path)) else PurePosixPath(path)


def _check_relevant_files(workspace: str, files: Iterable[str]) -> list[str]:
    """Relevant files must stay inside the workspace (checked lexically; nothing is read)."""
    errors = []
    ws = _pure(workspace)
    for f in files:
        p = _pure(f)
        if p.is_absolute():
            try:
                p.relative_to(ws)
            except ValueError:
                errors.append(f"relevant_files entry {f!r} is outside the workspace")
            continue
        depth = 0
        for part in p.parts:
            depth += -1 if part == ".." else (0 if part == "." else 1)
            if depth < 0:
                errors.append(f"relevant_files entry {f!r} escapes the workspace")
                break
    return errors
