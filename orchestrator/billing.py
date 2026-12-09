"""Billing protection: child-environment sanitisation and auth-conflict detection.

Child processes receive an *allowlisted* environment. Every API-key, auth-token,
gateway/base-URL and cloud-provider switch is removed, so a provider CLI can only
authenticate through its own stored, subscription-backed login. Nothing here reads,
copies or modifies stored credentials; only variable *names* are ever reported.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from .redaction import SECRET_NAME_RE

# Variables required for Windows/POSIX programs and Node.js to run normally.
BASE_ENV_ALLOWLIST = frozenset(
    name.upper()
    for name in (
        "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
        "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "ALLUSERSPROFILE", "PUBLIC", "USERNAME",
        "USERDOMAIN", "COMPUTERNAME", "OS", "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER",
        "PROCESSOR_LEVEL", "PROCESSOR_REVISION", "NUMBER_OF_PROCESSORS", "DRIVERDATA", "LANG", "LANGUAGE",
        "LC_ALL", "LC_CTYPE", "TERM", "NO_COLOR", "TZ", "SHELL", "USER", "LOGNAME", "XDG_CONFIG_HOME",
        "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
        # Network plumbing (not billing-relevant; reported by doctor for visibility)
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
    )
)

# Explicit credential / gateway / alternate-billing switches, per provider.
PROVIDER_BILLING_ENV: dict[str, tuple[str, ...]] = {
    "claude_code": (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_FOUNDRY_API_KEY", "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_API_KEY_HELPER_TTL_MS", "AWS_BEARER_TOKEN_BEDROCK",
    ),
    "cursor": ("CURSOR_API_KEY", "CURSOR_API_ENDPOINT", "GROK_BUILD_API_KEY", "CURSOR_AUTH_TOKEN"),
    "antigravity": (
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "VERTEXAI_PROJECT",
        "VERTEXAI_LOCATION", "GEMINI_BASE_URL",
    ),
    "generic": ("OPENAI_API_KEY", "OPENAI_BASE_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN", "AWS_PROFILE", "AZURE_OPENAI_API_KEY"),
}
ALL_BILLING_ENV = frozenset(n for names in PROVIDER_BILLING_ENV.values() for n in names)

_GATEWAY_NAME_RE = re.compile(r"(BASE_URL|_ENDPOINT$|GATEWAY|_USE_(BEDROCK|VERTEX|FOUNDRY|VERTEXAI)$)", re.I)


def is_forbidden_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in ALL_BILLING_ENV or bool(SECRET_NAME_RE.search(upper)) or bool(_GATEWAY_NAME_RE.search(upper))


def build_child_env(
    extra: Mapping[str, str] | None = None,
    passthrough: Iterable[str] = (),
    parent: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a minimal, credential-free environment for a provider subprocess."""
    parent = os.environ if parent is None else parent
    allowed = BASE_ENV_ALLOWLIST | {p.upper() for p in passthrough if not is_forbidden_env_name(p)}
    env = {k: v for k, v in parent.items() if k.upper() in allowed and not is_forbidden_env_name(k)}
    for key, value in (extra or {}).items():
        if is_forbidden_env_name(key):
            raise ValueError(f"refusing to inject credential/gateway variable {key!r} into child env")
        env[key] = value
    # Defence in depth: assert nothing forbidden survived.
    leaked = [k for k in env if is_forbidden_env_name(k)]
    if leaked:  # pragma: no cover - guarded above
        raise AssertionError(f"forbidden variables leaked into child env: {leaked}")
    return env


def env_conflicts(parent: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """Report billing-relevant variables present in the *parent* environment (names only)."""
    parent = os.environ if parent is None else parent
    findings = []
    for provider, names in PROVIDER_BILLING_ENV.items():
        for name in names:
            if parent.get(name):
                findings.append({
                    "provider": provider,
                    "variable": name,
                    "severity": "warning",
                    "detail": "present in parent environment; stripped from all child processes",
                })
    return findings


def claude_settings_conflicts(home: Path | None = None) -> list[dict[str, Any]]:
    """Read-only inspection of user-level Claude settings for auth overrides (key names only)."""
    home = home or Path.home()
    findings = []
    for path in (home / ".claude" / "settings.json", home / ".claude" / "settings.local.json"):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            findings.append({"provider": "claude_code", "source": str(path), "severity": "warning",
                             "detail": "settings file unreadable or invalid JSON"})
            continue
        if not isinstance(data, dict):
            continue
        if data.get("apiKeyHelper"):
            findings.append({"provider": "claude_code", "source": str(path), "severity": "error",
                             "detail": "apiKeyHelper is configured: Claude may authenticate with an API key"})
        env_block = data.get("env") if isinstance(data.get("env"), dict) else {}
        for key in env_block:
            if is_forbidden_env_name(key):
                findings.append({"provider": "claude_code", "source": str(path), "severity": "error",
                                 "detail": f"settings env block sets {key}; this overrides subscription auth"})
    return findings


SUBSCRIPTION_PLANS_CLAUDE = frozenset({"pro", "max", "team", "enterprise"})


def assess_claude_auth(status: Mapping[str, Any] | None) -> dict[str, Any]:
    """Interpret sanitised ``claude auth status`` JSON. Returns a verdict without personal data."""
    if not status:
        return {"verdict": "unknown", "reason": "auth status unavailable"}
    method = status.get("authMethod")
    plan = (status.get("subscriptionType") or status.get("planTier") or "").lower() or None
    if not status.get("loggedIn"):
        return {"verdict": "unauthenticated", "auth_method": method, "plan": plan}
    if status.get("apiKeySource") or method in ("api_key", "apiKey"):
        return {"verdict": "api_billing", "auth_method": method, "plan": plan,
                "reason": f"API key in use (source: {status.get('apiKeySource')})"}
    if status.get("apiProvider") not in (None, "firstParty"):
        return {"verdict": "api_billing", "auth_method": method, "plan": plan,
                "reason": f"third-party API provider {status.get('apiProvider')!r}"}
    if method == "claude.ai" and plan in SUBSCRIPTION_PLANS_CLAUDE:
        return {"verdict": "subscription", "auth_method": method, "plan": plan}
    return {"verdict": "ambiguous", "auth_method": method, "plan": plan,
            "reason": "could not confirm subscription-only authentication"}
