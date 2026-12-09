"""Claude Code adapter.

Claude Code is the *orchestrator* in this design; native subagents are the preferred
way for it to delegate. Headless ``claude -p`` execution is therefore disabled by
default (``headless_execution_enabled: false``) and, even when enabled, refuses to run
unless sanitised ``claude auth status`` confirms claude.ai subscription auth.
"""

from __future__ import annotations

import re
from typing import Any

from ..billing import assess_claude_auth, claude_settings_conflicts
from ..errors import ErrorCategory, OrchestratorError
from .base import ProviderAdapter, TaskRequest, TaskResult, classify_failure, parse_choices

_SAFE_AUTH_KEYS = ("loggedIn", "authMethod", "apiProvider", "apiKeySource", "subscriptionType", "planTier",
                   "loginExpiresAt")


class ClaudeCodeAdapter(ProviderAdapter):
    name = "claude_code"
    display_name = "Claude Code"
    analysis_mode_description = "--permission-mode plan, --tools Read,Grep,Glob, --permission-prompts none"

    def derive_capabilities(self, help_text, flags, subcommands):
        return {
            "headless_print": "--print" in flags,
            "structured_output": "json" in self.choices_from(help_text, "--output-format"),
            "output_formats": self.choices_from(help_text, "--output-format"),
            "permission_modes": self.choices_from(help_text, "--permission-mode"),
            "effort_levels": self.choices_from(help_text, "--effort"),
            "tool_restriction": "--tools" in flags,
            "auth_status_command": "auth" in subcommands,
            "model_listing_command": False,
            "usage_command": False,
            "native_subagents": "--agents" in flags,
        }

    @staticmethod
    def choices_from(help_text: str, flag: str) -> list[str]:
        return parse_choices(help_text, flag)

    def auth_status(self) -> dict[str, Any]:
        data, proc = self.run_json(["auth", "status"])
        if not isinstance(data, dict):
            return {"available": False, "error": self._proc_error(proc)}
        return {"available": True, **{k: data.get(k) for k in _SAFE_AUTH_KEYS if k in data}}

    def health_check(self) -> dict[str, Any]:
        disc = self.discover()
        if not disc.get("installed"):
            return {"provider": self.name, "status": "not_installed", "billing": {"verdict": "unknown"}}
        auth = self.auth_status()
        billing = assess_claude_auth(auth if auth.get("available") else None)
        conflicts = claude_settings_conflicts()
        if any(c["severity"] == "error" for c in conflicts) and billing["verdict"] == "subscription":
            billing = {**billing, "verdict": "ambiguous", "reason": "settings override detected"}
        status = "ok" if billing["verdict"] == "subscription" else "warning"
        self._health = {
            "provider": self.name,
            "status": status,
            "installed": True,
            "version": disc.get("version"),
            "authenticated": bool(auth.get("loggedIn")),
            "auth": auth,
            "billing": billing,
            "settings_conflicts": conflicts,
            "headless_execution_enabled": bool(self.pconf.get("headless_execution_enabled", False)),
            "preferred_delegation": "native Claude Code subagents (headless -p disabled by default)",
        }
        return self._health

    def list_models(self) -> dict[str, Any]:
        if self._models is None:
            help_text = self.discover().get("_help_text", "")
            block = re.search(r"--model <model>(.*?)(?:\n\s+--|\Z)", help_text, re.S)
            aliases = re.findall(r"'([a-z][a-z0-9-]*)'", block.group(1)) if block else []
            self._models = {
                "provider": self.name,
                "supported": False,
                "source": "none: Claude Code has no model-listing command",
                "documented_aliases": aliases,
                "documented_aliases_note": "aliases quoted in `claude --help`; not validated against the account",
                "configured_verified_models": list(self.pconf.verified_models),
                "models": [],
            }
        return self._models

    def get_usage(self) -> dict[str, Any]:
        return {"provider": self.name, "supported": False,
                "detail": "no non-interactive usage/quota command; remaining quota is unknown",
                "quota": "unknown"}

    def execution_allowed(self):
        if not self.pconf.get("headless_execution_enabled", False):
            return False, ("Claude headless execution is disabled (providers.claude_code."
                           "headless_execution_enabled=false); use native Claude Code subagents")
        return True, None

    def build_execute_args(self, request: TaskRequest, model, effort):
        for flag in ("--print", "--output-format", "--permission-mode", "--tools"):
            if not self.has_flag(flag):
                raise OrchestratorError(f"installed claude lacks required flag {flag}", ErrorCategory.UNSUPPORTED)
        args = ["--print", "--output-format", "json", "--permission-mode", "plan",
                "--tools", "Read,Grep,Glob"]
        if self.has_flag("--permission-prompts"):
            args += ["--permission-prompts", "none"]
        if self.has_flag("--no-session-persistence"):
            args.append("--no-session-persistence")
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        # Prompt goes via stdin: never on the command line.
        return args, request.prompt, ()

    def parse_success_payload(self, payload: Any, result: TaskResult) -> None:
        if not isinstance(payload, dict) or "result" not in payload and "is_error" not in payload:
            raise ValueError("unexpected JSON shape")
        self.tokens_from(payload.get("usage"), result)
        model_usage = payload.get("modelUsage")
        if isinstance(model_usage, dict) and model_usage:
            result.actual_model = ",".join(sorted(model_usage))
        if payload.get("is_error") or payload.get("subtype") not in (None, "success"):
            result.status = "error"
            result.error_category = classify_failure(str(payload.get("result", ""))).value
            result.error_message = f"provider reported {payload.get('subtype') or 'error'}"
            return
        if not isinstance(payload.get("result"), str):
            raise ValueError("missing result text")
        result.response_text = payload["result"]
        result.status = "success"
        if "total_cost_usd" in payload:
            result.notes.append("total_cost_usd reported by CLI ignored: not meaningful for subscription billing")
