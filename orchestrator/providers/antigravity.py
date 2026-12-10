"""Antigravity CLI adapter (``agy``)."""

from __future__ import annotations

import re
from typing import Any

from ..errors import ErrorCategory, MissingOutputError, OrchestratorError
from .base import ProviderAdapter, TaskRequest, TaskResult, classify_failure, parse_choices

_MODEL_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9._\-]*)\t+(.+?)\s*$", re.I)
VALID_MODES_FALLBACK: list[str] = []  # never assumed: agy only *warns* on unknown --mode values


class AntigravityAdapter(ProviderAdapter):
    name = "antigravity"
    display_name = "Antigravity CLI"
    analysis_mode_description = "--mode plan; no --dangerously-skip-permissions; inner --print-timeout"

    def derive_capabilities(self, help_text, flags, subcommands):
        return {
            "headless_print": "--print" in flags,
            "output_formats": parse_choices(help_text, "--output-format"),
            "structured_output": "json" in parse_choices(help_text, "--output-format"),
            "execution_modes": parse_choices(help_text, "--mode"),
            "effort_levels": parse_choices(help_text, "--effort"),
            "model_flag": "--model" in flags,
            "print_timeout_flag": "--print-timeout" in flags,
            "sandbox_flag": "--sandbox" in flags,
            "auth_status_command": False,
            "model_listing_command": "models" in subcommands,
            "usage_command": "usage" in subcommands,
            "note": "agy accepts unknown --mode values with only a warning; harness validates modes itself",
        }

    def _usage_payload(self) -> tuple[Any, Any]:
        return self.run_json(["usage", "--json"])

    def get_usage(self) -> dict[str, Any]:
        if "usage" not in self.discover().get("subcommands", []):
            return {"provider": self.name, "supported": False, "quota": "unknown"}
        data, proc = self._usage_payload()
        if not isinstance(data, dict):
            return {"provider": self.name, "supported": True, "available": False,
                    "error": self._proc_error(proc), "quota": "unknown"}
        groups = []
        for g in ((data.get("command") or {}).get("data") or {}).get("groups") or []:
            buckets = []
            for b in g.get("buckets") or []:
                frac = b.get("remaining_fraction")
                buckets.append({
                    "id": b.get("id"), "window": b.get("window"),
                    "remaining_fraction": frac if isinstance(frac, (int, float)) else "unknown",
                    "remaining_percent": round(frac * 100, 2) if isinstance(frac, (int, float)) else "unknown",
                    "reset_time": b.get("reset_time"),
                })
            groups.append({"name": g.get("name"), "description": g.get("description"), "buckets": buckets})
        exhausted = any(
            isinstance(b["remaining_fraction"], (int, float)) and b["remaining_fraction"] <= 0
            for g in groups for b in g["buckets"])
        return {"provider": self.name, "supported": True, "available": data.get("status") == "SUCCESS",
                "status": data.get("status"), "groups": groups, "quota_exhausted": exhausted,
                "tokens": "not reported by usage command"}

    def health_check(self) -> dict[str, Any]:
        disc = self.discover()
        if not disc.get("installed"):
            return {"provider": self.name, "status": "not_installed", "billing": {"verdict": "unknown"}}
        usage = self.get_usage()
        if not usage.get("supported"):
            billing = {"verdict": "ambiguous", "reason": "no usage command to confirm subscription quota"}
            authenticated = None
        elif not usage.get("available"):
            cat = (usage.get("error") or {}).get("category")
            authenticated = False if cat == ErrorCategory.AUTH.value else None
            billing = {"verdict": "unauthenticated" if authenticated is False else "unknown",
                       "reason": f"usage command failed ({cat})"}
        elif usage.get("quota_exhausted"):
            authenticated = True
            billing = {"verdict": "quota_exhausted", "reason": "a subscription quota bucket is at 0%"}
        elif usage.get("groups"):
            authenticated = True
            billing = {"verdict": "subscription",
                       "reason": "account reports subscription quota buckets (weekly / 5-hour)"}
        else:
            authenticated = True
            billing = {"verdict": "ambiguous", "reason": "usage command returned no quota groups"}
        self._health = {
            "provider": self.name,
            "status": "ok" if billing["verdict"] == "subscription" else "warning",
            "installed": True,
            "version": disc.get("version"),
            "authenticated": authenticated,
            "auth_note": "agy has no auth-status command; inferred from `agy usage --json`",
            "billing": billing,
            "quota": usage,
        }
        return self._health

    def list_models(self) -> dict[str, Any]:
        if self._models is not None:
            return self._models
        proc = self.run(["models"])
        models = []
        if proc.ok:
            for line in proc.stdout.splitlines():
                m = _MODEL_LINE_RE.match(line.strip("\r"))
                if m:
                    models.append({"id": m.group(1), "label": m.group(2)})
        self._models = {
            "provider": self.name, "supported": proc.ok and bool(models), "source": "agy models",
            "models": models, "error": None if proc.ok else self._proc_error(proc),
            "configured_verified_models": list(self.pconf.verified_models),
        }
        return self._models

    def build_execute_args(self, request: TaskRequest, model, effort):
        for flag in ("--print", "--output-format", "--mode"):
            if not self.has_flag(flag):
                raise OrchestratorError(f"installed agy lacks required flag {flag}", ErrorCategory.UNSUPPORTED)
        modes = self.choices("--mode")
        if "plan" not in modes:
            raise OrchestratorError(f"'plan' mode not offered by CLI (modes: {modes})", ErrorCategory.UNSUPPORTED)
        args = ["--output-format", "json", "--mode", "plan"]
        if self.has_flag("--print-timeout"):
            outer = request.timeout_seconds or self.pconf.timeout_seconds
            args += ["--print-timeout", f"{max(1, int(outer) - 10)}s"]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        args += ["--print", request.prompt]
        return args, None, ("--print",)

    def write_capability(self) -> dict[str, Any]:
        d = self.discover()
        flags = set(d.get("flags", []))
        modes = self.choices("--mode")
        missing = sorted({"--print", "--output-format", "--mode", "--sandbox"} - flags)
        ok = not missing and "accept-edits" in modes and "json" in self.choices("--output-format")
        return {
            "provider": self.name, "controlled_write_supported": ok, "status": "candidate" if ok else "analysis_only",
            "verified": False, "missing_flags": missing,
            "mechanism": "agy --mode accept-edits --sandbox, cwd = managed worktree; never --dangerously-skip-permissions "
                         "or --mode auto",
            "headless": "--print" in flags, "structured_output": "json" in self.choices("--output-format"),
            "workspace_selection": "working directory (agy has no --workspace flag); --add-dir is never passed",
            "effort_selection": "--effort" in flags,
            "file_editing": "accept-edits auto-approves file edits (documented mode); no per-path restriction flag",
            "shell_execution": "--sandbox restricts terminal; exact restrictions are not specified in --help",
            "timeout_behavior": "--print-timeout (bounded) plus the harness Job Object timeout and tree kill",
            "noninteractive_permissions": "tool permission requests other than edits are not auto-approved",
            "reason": None if ok else f"missing flags {missing} or accept-edits/json not offered",
            "requires_operator_canary": True,
        }

    def build_write_args(self, request: TaskRequest, model, effort):
        for flag in ("--print", "--output-format", "--mode", "--sandbox"):
            if not self.has_flag(flag):
                raise OrchestratorError(f"installed agy lacks required flag {flag}", ErrorCategory.UNSUPPORTED)
        if "accept-edits" not in self.choices("--mode"):
            raise OrchestratorError("'accept-edits' mode not offered by CLI", ErrorCategory.UNSUPPORTED)
        args = ["--output-format", "json", "--mode", "accept-edits", "--sandbox"]
        if self.has_flag("--print-timeout"):
            outer = request.timeout_seconds or self.pconf.timeout_seconds
            args += ["--print-timeout", f"{max(1, int(outer) - 10)}s"]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        args += ["--print", request.prompt]
        return args, ("--print",), {"--mode": ("accept-edits",)}

    def parse_success_payload(self, payload: Any, result: TaskResult) -> None:
        if not isinstance(payload, dict) or "status" not in payload:
            raise ValueError("unexpected JSON shape")
        self.tokens_from(payload.get("usage"), result)
        actual = payload.get("model")
        if isinstance(actual, str) and actual:
            result.actual_model = actual
        if payload.get("status") != "SUCCESS":
            result.status = "error"
            detail = str(payload.get("error") or payload.get("response") or payload.get("status"))
            result.error_category = classify_failure(detail).value
            result.error_message = f"provider status {payload.get('status')!r}"
            return
        if payload.get("response") is None:
            raise MissingOutputError("no response field")
        if not isinstance(payload["response"], str):
            raise ValueError("missing response text")
        result.response_text = payload["response"]
        result.status = "success"
