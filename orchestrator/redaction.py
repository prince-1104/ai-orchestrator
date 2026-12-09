"""Credential and personal-data redaction.

Everything that leaves the harness (CLI output, JSONL logs, exception text) passes
through :func:`redact`. Redaction is deliberately aggressive: false positives are
acceptable, leaked secrets are not.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Mapping

REDACTED = "[REDACTED]"

# Environment variable names whose *values* are secrets. Used both to strip child
# environments (see billing.py) and to scrub any literal occurrence of those values.
SECRET_NAME_RE = re.compile(
    r"(API[_-]?KEY|AUTH[_-]?TOKEN|ACCESS[_-]?TOKEN|REFRESH[_-]?TOKEN|OAUTH[_-]?TOKEN|"
    r"SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE[_-]?KEY|_TOKEN$|^TOKEN$|SESSION[_-]?KEY)",
    re.IGNORECASE,
)

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Anthropic / OpenAI style keys
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), REDACTED),
    # Cursor keys
    (re.compile(r"\bkey_[A-Za-z0-9]{20,}"), REDACTED),
    (re.compile(r"\bcrsr_[A-Za-z0-9]{16,}"), REDACTED),
    # Google API keys and OAuth access tokens
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"), REDACTED),
    (re.compile(r"\bya29\.[0-9A-Za-z_\-\.]{10,}"), REDACTED),
    (re.compile(r"\b1//[0-9A-Za-z_\-]{20,}"), REDACTED),
    # AWS access key ids
    (re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), REDACTED),
    # Authorization headers
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9_\-\.=+/]{12,}"), r"\1 " + REDACTED),
    # key=value / "key": "value" pairs with secret-looking names
    (
        re.compile(
            r"(?i)([\"']?[A-Za-z0-9_\-]*(?:api[_-]?key|token|secret|password|passwd|credential)"
            r"[A-Za-z0-9_\-]*[\"']?\s*[:=]\s*)([\"']?)([^\s\"',;}{]{4,})\2"
        ),
        r"\1\2" + REDACTED + r"\2",
    ),
    # e-mail addresses (personal data)
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[EMAIL]"),
]


def _secret_env_values(environ: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    values = []
    for name, value in env.items():
        if value and len(value) >= 8 and SECRET_NAME_RE.search(name):
            values.append(value)
    # Longest first so overlapping values are fully removed.
    return sorted(set(values), key=len, reverse=True)


def redact(text: Any, extra_secrets: Iterable[str] = (), environ: Mapping[str, str] | None = None) -> str:
    """Return ``text`` with credentials, tokens and e-mail addresses removed."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    for secret in list(extra_secrets) + _secret_env_values(environ):
        if secret and len(secret) >= 8:
            text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(obj: Any, environ: Mapping[str, str] | None = None) -> Any:
    """Recursively redact strings inside JSON-like data; drop values of secret-named keys."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if isinstance(key, str) and SECRET_NAME_RE.search(key) and isinstance(value, str) and value:
                out[key] = REDACTED
            else:
                out[key] = redact_obj(value, environ)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, environ) for v in obj]
    if isinstance(obj, str):
        return redact(obj, environ=environ)
    return obj
