"""Error taxonomy shared by every layer of the harness."""

from __future__ import annotations

from enum import Enum


class ErrorCategory(str, Enum):
    NONE = "none"
    AUTH = "auth_failure"
    QUOTA = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    BILLING_AMBIGUITY = "billing_ambiguity"
    INVALID_MODEL = "invalid_model"
    INVALID_MODE = "invalid_mode"
    UNSAFE_ARGUMENT = "unsafe_argument"
    TIMEOUT = "timeout"
    MALFORMED_OUTPUT = "malformed_output"
    MISSING_OUTPUT = "missing_output"          # the run reported success but returned no answer
    NOT_INSTALLED = "not_installed"
    UNSUPPORTED = "unsupported"
    DISABLED = "disabled"
    BUSY = "concurrency_limit"
    CONFIG = "config_error"
    PROVIDER_ERROR = "provider_error"
    # Phase 4C
    TRANSIENT_NETWORK = "transient_network_failure"
    PERMISSION_DENIED = "permission_denied"
    AMBIGUOUS_EXECUTION = "ambiguous_execution"
    WORKSPACE_MODIFIED = "workspace_modified"


class OrchestratorError(Exception):
    """Base error. ``category`` is always safe to log; ``message`` is redacted by callers."""

    category = ErrorCategory.PROVIDER_ERROR

    def __init__(self, message: str, category: ErrorCategory | None = None):
        super().__init__(message)
        if category is not None:
            self.category = category


class MissingOutputError(ValueError):
    """A provider payload that is well formed but carries no answer field."""


class ConfigError(OrchestratorError):
    category = ErrorCategory.CONFIG


class UnsafeArgumentError(OrchestratorError):
    category = ErrorCategory.UNSAFE_ARGUMENT


class ExecutableNotFoundError(OrchestratorError):
    category = ErrorCategory.NOT_INSTALLED


class ConcurrencyLimitError(OrchestratorError):
    category = ErrorCategory.BUSY
