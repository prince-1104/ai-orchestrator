"""Failure taxonomy used by circuit breakers and the fallback coordinator."""

from __future__ import annotations

from enum import Enum

from .errors import ErrorCategory


class FailureKind(str, Enum):
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    RATE_LIMITED = "RATE_LIMITED"          # temporary throttle: timed cooldown, never a quota latch
    AUTHENTICATION_FAILURE = "AUTHENTICATION_FAILURE"
    BILLING_AMBIGUITY = "BILLING_AMBIGUITY"
    TRANSIENT_NETWORK_FAILURE = "TRANSIENT_NETWORK_FAILURE"
    INVALID_MODEL = "INVALID_MODEL"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    AMBIGUOUS_EXECUTION = "AMBIGUOUS_EXECUTION"
    WORKSPACE_MODIFIED = "WORKSPACE_MODIFIED"
    UNSAFE_REQUEST = "UNSAFE_REQUEST"
    CONFIGURATION = "CONFIGURATION"
    LOCAL_BUSY = "LOCAL_BUSY"
    MISSING_OUTPUT = "MISSING_OUTPUT"      # provider ran but delivered no answer; never replayed


# The only kinds a configuration may ever mark as recoverable-by-fallback. Billing
# ambiguity, permission denial, ambiguous execution, side effects and unsafe requests
# can never be added: config validation rejects them.
FALLBACK_ELIGIBLE_MAX = frozenset({
    FailureKind.QUOTA_EXHAUSTED, FailureKind.TRANSIENT_NETWORK_FAILURE, FailureKind.INVALID_MODEL,
    FailureKind.AUTHENTICATION_FAILURE, FailureKind.RATE_LIMITED,
})
DEFAULT_RECOVERABLE = (FailureKind.QUOTA_EXHAUSTED, FailureKind.RATE_LIMITED,FailureKind.TRANSIENT_NETWORK_FAILURE, FailureKind.INVALID_MODEL)

_MAP = {
    ErrorCategory.QUOTA.value: FailureKind.QUOTA_EXHAUSTED,
    ErrorCategory.RATE_LIMITED.value: FailureKind.RATE_LIMITED,
    ErrorCategory.AUTH.value: FailureKind.AUTHENTICATION_FAILURE,
    ErrorCategory.BILLING_AMBIGUITY.value: FailureKind.BILLING_AMBIGUITY,
    ErrorCategory.INVALID_MODEL.value: FailureKind.INVALID_MODEL,
    ErrorCategory.PERMISSION_DENIED.value: FailureKind.PERMISSION_DENIED,
    ErrorCategory.TRANSIENT_NETWORK.value: FailureKind.TRANSIENT_NETWORK_FAILURE,
    ErrorCategory.TIMEOUT.value: FailureKind.TRANSIENT_NETWORK_FAILURE,
    ErrorCategory.UNSAFE_ARGUMENT.value: FailureKind.UNSAFE_REQUEST,
    ErrorCategory.BUSY.value: FailureKind.LOCAL_BUSY,
    ErrorCategory.NOT_INSTALLED.value: FailureKind.CONFIGURATION,
    ErrorCategory.DISABLED.value: FailureKind.CONFIGURATION,
    ErrorCategory.UNSUPPORTED.value: FailureKind.CONFIGURATION,
    ErrorCategory.CONFIG.value: FailureKind.CONFIGURATION,
    ErrorCategory.INVALID_MODE.value: FailureKind.CONFIGURATION,
    ErrorCategory.MISSING_OUTPUT.value: FailureKind.MISSING_OUTPUT,
    # Output that could not be understood, or an unclassified provider error: we cannot tell
    # whether the provider acted, so it is never replayed automatically.
    ErrorCategory.MALFORMED_OUTPUT.value: FailureKind.AMBIGUOUS_EXECUTION,
    ErrorCategory.PROVIDER_ERROR.value: FailureKind.AMBIGUOUS_EXECUTION,
    ErrorCategory.AMBIGUOUS_EXECUTION.value: FailureKind.AMBIGUOUS_EXECUTION,
}


def kind_from_category(category: str) -> FailureKind:
    return _MAP.get(category, FailureKind.AMBIGUOUS_EXECUTION)
