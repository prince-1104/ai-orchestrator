"""Tool input schemas (protocol layer; needs pydantic from the isolated MCP environment).

The task schema mirrors the Phase 4B ``TaskSpec`` (same enums, same limits) and forbids unknown
fields, so a malformed or smuggled field is rejected at the protocol boundary. The service then
re-validates with the authoritative ``TaskSpec.from_dict``: these models are the published contract,
not the source of truth.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from ..routing import schema as ts

TaskType = Literal[ts.TASK_TYPES]               # type: ignore[valid-type]
Complexity = Literal[ts.COMPLEXITIES]           # type: ignore[valid-type]
Risk = Literal[ts.RISK_LEVELS]                  # type: ignore[valid-type]
Effort = Literal[ts.EFFORTS]                    # type: ignore[valid-type]
TaskMode = Literal[ts.TASK_EXECUTION_MODES]     # type: ignore[valid-type]
Sensitive = Literal[ts.SENSITIVE_OPERATIONS]    # type: ignore[valid-type]
Source = Literal[ts.CLASSIFICATION_SOURCES]     # type: ignore[valid-type]
ProviderName = Literal["claude_code", "cursor", "antigravity"]


class TaskInput(BaseModel):
    """Structured task specification (Phase 4B). Provide your own classification; nothing here grants permission."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$", description="Unique id for this logical task")
    objective: str = Field(min_length=1, max_length=ts.MAX_OBJECTIVE_CHARS)
    task_type: TaskType
    complexity: Complexity
    risk_level: Risk
    workspace: str = Field(min_length=1, max_length=1024,
                           description="Absolute local path of an operator-allowlisted workspace")
    required_capabilities: list[str] = Field(default_factory=list, max_length=ts.MAX_LIST_ITEMS)
    recommended_effort: Optional[Effort] = None
    execution_mode: TaskMode = "analysis"
    relevant_files: list[str] = Field(default_factory=list, max_length=ts.MAX_LIST_ITEMS)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=ts.MAX_LIST_ITEMS)
    preferred_provider: Optional[ProviderName] = None
    preferred_model: Optional[str] = Field(default=None, max_length=200)
    sensitive_operations: list[Sensitive] = Field(default_factory=list)
    classification_source: Source = "orchestrator"




# ----------------------------------------------------------------------------- Phase 4E
ExecMode = Literal["analysis", "implementation", "testing", "review"]
_ID = r"^[A-Za-z0-9][A-Za-z0-9_:\-]{0,127}$"


class SubtaskInput(BaseModel):
    """One bounded unit of work. Paths are repository-relative globs; nothing here grants permission."""

    model_config = ConfigDict(extra="forbid")

    subtask_id: str = Field(pattern=_ID, description="Unique within the plan; no dots")
    objective: str = Field(min_length=1, max_length=ts.MAX_OBJECTIVE_CHARS)
    task_type: TaskType
    complexity: Complexity
    risk_level: Risk
    execution_mode: ExecMode = "implementation"
    required_capabilities: list[str] = Field(default_factory=list, max_length=ts.MAX_LIST_ITEMS)
    recommended_effort: Optional[Effort] = None
    dependencies: list[str] = Field(default_factory=list, max_length=64)
    allowed_paths: list[str] = Field(default_factory=list, max_length=100)
    protected_paths: list[str] = Field(default_factory=list, max_length=100)
    expected_artifacts: list[str] = Field(default_factory=list, max_length=100)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=100)
    verification_profile: Optional[str] = Field(default=None, max_length=64)
    base_commit: Optional[str] = Field(default=None, max_length=64)
    max_duration_s: int = Field(default=600, ge=10, le=3600)
    relevant_files: list[str] = Field(default_factory=list, max_length=100)
    allow_deletions: bool = False
    preferred_provider: Optional[Literal["cursor", "antigravity"]] = None
    preferred_model: Optional[str] = Field(default=None, max_length=200)


class PlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: str = Field(pattern=_ID, description="Parent task id; immutable once submitted")
    workspace: str = Field(min_length=1, max_length=1024,
                           description="Absolute path of an operator-allowlisted Git repository root")
    base_commit: Optional[str] = Field(default=None, max_length=64)
    subtasks: list[SubtaskInput] = Field(min_length=1, max_length=32)
    note: Optional[str] = Field(default=None, max_length=300)
