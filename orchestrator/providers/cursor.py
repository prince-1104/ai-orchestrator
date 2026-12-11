"""Cursor Agent CLI adapter (``agent`` / ``cursor-agent``)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from ..errors import ErrorCategory, MissingOutputError, OrchestratorError
from ..workspace import DisposableWorkspace
from .base import ProviderAdapter, TaskRequest, TaskResult, classify_failure, parse_choices

_MODEL_LINE_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._\-]*)\s+-\s+(.+?)\s*$")
_INVISIBLE_RE = re.compile("[\u200b-\u200f\u2060\ufeff]")
FREE_TIERS = {"free", "hobby", "none", ""}


class CursorAdapter(ProviderAdapter):
    name = "cursor"
    display_name = "Cursor Agent CLI"
    analysis_mode_description = "--mode ask (documented read-only Q&A mode); no --force/--yolo"

    def derive_capabilities(self, help_text, flags, subcommands):
        return {
            "headless_print": "--print" in flags,
            "output_formats": parse_choices(help_text, "--output-format"),
            "structured_output": "json" in parse_choices(help_text, "--output-format"),
            "execution_modes": parse_choices(help_text, "--mode"),
            "read_only_modes_documented": [m for m in ("plan", "ask") if m in parse_choices(help_text, "--mode")],
            "model_flag": "--model" in flags,
            "effort_flag": "--effort" in flags,
            "effort_note": "effort is encoded in model ids (e.g. *-low/-high)" if "--effort" not in flags else None,
            "auth_status_command": "status" in subcommands,
            "model_listing_command": "models" in subcommands,
            "usage_command": False,
            "workspace_trust_flag": "--trust" in flags,
        }

    def health_check(self) -> dict[str, Any]:
        disc = self.discover()
        if not disc.get("installed"):
            return {"provider": self.name, "status": "not_installed", "billing": {"verdict": "unknown"}}
        status, sproc = self.run_json(["status", "--format", "json"])
        about, aproc = self.run_json(["about", "--format", "json"])
        authenticated = bool(isinstance(status, dict) and status.get("isAuthenticated"))
        tier = about.get("subscriptionTier") if isinstance(about, dict) else None
        bedrock = self.bedrock_status()

        if not isinstance(status, dict):
            billing = {"verdict": "unknown", "reason": "status command failed"}
        elif not authenticated:
            billing = {"verdict": "unauthenticated"}
        elif bedrock.get("enabled") is True:
            billing = {"verdict": "api_billing", "reason": "AWS Bedrock mode is enabled"}
        elif bedrock.get("enabled") is None:
            billing = {"verdict": "ambiguous", "reason": "could not determine Bedrock mode"}
        elif tier is None or str(tier).strip().lower() in FREE_TIERS:
            billing = {"verdict": "ambiguous", "reason": f"subscription tier not confirmed ({tier!r})"}
        else:
            billing = {"verdict": "subscription", "plan": tier}

        self._health = {
            "provider": self.name,
            "status": "ok" if billing["verdict"] == "subscription" else "warning",
            "installed": True,
            "version": disc.get("version"),
            "authenticated": authenticated,
            "auth": {"status": status.get("status") if isinstance(status, dict) else None,
                     "error": None if isinstance(status, dict) else self._proc_error(sproc)},
            "subscription_tier": tier,
            "bedrock": bedrock,
            "billing": billing,
            "about_error": None if isinstance(about, dict) else self._proc_error(aproc),
        }
        return self._health

    def bedrock_status(self) -> dict[str, Any]:
        """`agent bedrock status` prints its report then does not exit (observed on
        2026.12.04); we bound it with a short timeout and parse the partial output."""
        if "bedrock" not in self.discover().get("subcommands", []):
            return {"checked": False, "enabled": False, "detail": "no bedrock subcommand"}
        proc = self.run(["bedrock", "status"], timeout=float(self.pconf.get("bedrock_check_timeout_seconds", 15)))
        m = re.search(r"^\s*Enabled:\s*(yes|no|true|false)\b", proc.stdout or "", re.I | re.M)
        enabled = None if not m else m.group(1).lower() in ("yes", "true")
        return {"checked": True, "enabled": enabled, "timed_out_after_report": proc.timed_out and m is not None}

    def list_models(self) -> dict[str, Any]:
        if self._models is not None:
            return self._models
        proc = self.run(["models"])
        models = []
        if proc.ok:
            for line in proc.stdout.splitlines():
                line = _INVISIBLE_RE.sub("", line).strip()
                m = _MODEL_LINE_RE.match(line)
                if m and not line.lower().startswith("tip"):
                    models.append({"id": m.group(1), "label": m.group(2).strip()})
        self._models = {
            "provider": self.name,
            "supported": proc.ok and bool(models),
            "source": "agent models",
            "models": models,
            "error": None if proc.ok else self._proc_error(proc),
            "configured_verified_models": list(self.pconf.verified_models),
        }
        return self._models

    def get_usage(self) -> dict[str, Any]:
        return {"provider": self.name, "supported": False,
                "detail": "Cursor Agent CLI exposes no usage/quota command; remaining quota is unknown",
                "quota": "unknown"}

    def build_execute_args(self, request: TaskRequest, model, effort):
        for flag in ("--print", "--output-format", "--mode"):
            if not self.has_flag(flag):
                raise OrchestratorError(f"installed agent lacks required flag {flag}", ErrorCategory.UNSUPPORTED)
        modes = self.choices("--mode")
        if "ask" not in modes:
            raise OrchestratorError(f"read-only 'ask' mode not offered by CLI (modes: {modes})",
                                    ErrorCategory.UNSUPPORTED)
        args = ["--print", "--output-format", "json", "--mode", "ask"]
        if self.has_flag("--workspace"):
            args += ["--workspace", request.workspace]
        # Workspace trust is only granted to harness-created disposable directories.
        if DisposableWorkspace.is_disposable(request.workspace) and self.has_flag("--trust"):
            args.append("--trust")
        if model:
            args += ["--model", model]
        args.append(request.prompt)
        return args, None, ()

    def write_capability(self) -> dict[str, Any]:
        """Derived from the installed CLI's own help. ``verified`` is always False: whether `--print` honours the
        workspace boundary and sandbox cannot be established without a live run, so a writing run additionally
        needs an operator-recorded canary (see docs/MULTI_AGENT_EXECUTION.md)."""
        d = self.discover()
        flags = set(d.get("flags", []))
        missing = sorted({"--print", "--output-format", "--workspace", "--sandbox"} - flags)
        sandbox = self.choices("--sandbox")
        mode = "enabled" if self.os_sandbox_available() else "disabled"
        ok = not missing and mode in sandbox and "json" in self.choices("--output-format")
        return {
            "provider": self.name, "controlled_write_supported": ok, "status": "candidate" if ok else "analysis_only",
            "verified": False, "missing_flags": missing,
            "mechanism": (f"agent --print in default agent mode, --sandbox {mode}, --workspace <managed worktree>; "
                          "never --force/--yolo/--auto-review"
                          + ("" if mode == "enabled" else
                             "; no OS sandbox on Windows: Cursor's allowlist mode, refused if any allowlist "
                             "permits wildcard shell commands")),
            "headless": "--print" in flags, "structured_output": "json" in self.choices("--output-format"),
            "workspace_selection": "--workspace" in flags, "effort_selection": "encoded in the model id",
            "file_editing": "help states --print has access to all tools including write and shell; no per-path "
                            "permission flag is documented in --help",
            "shell_execution": "not enabled without --force per help; headless approval behaviour unverified",
            "timeout_behavior": "no CLI timeout flag; the harness enforces a Job Object timeout and tree kill",
            "noninteractive_permissions": "no permission-prompt flag; unapproved tools cannot be approved headlessly",
            "reason": None if ok else f"missing flags {missing} or sandbox/json choices not offered",
            "requires_operator_canary": True,
        }

    def build_write_args(self, request: TaskRequest, model, effort):
        for flag in ("--print", "--output-format", "--workspace", "--sandbox"):
            if not self.has_flag(flag):
                raise OrchestratorError(f"installed agent lacks required flag {flag}", ErrorCategory.UNSUPPORTED)
        allow: dict[str, tuple[str, ...]] = {}
        mode = "enabled"
        if not self.os_sandbox_available():
            # Cursor's sandbox exists only on macOS/Linux. Its Windows fallback is allowlist mode, which is only as
            # narrow as the allowlists it reads, so refuse unless they grant no wildcard shell access.
            broad = self.broad_shell_permissions(request.workspace)
            if broad:
                raise OrchestratorError("Cursor allowlist permits wildcard shell commands, refusing allowlist-mode "
                                        f"writing: {broad[:3]}", ErrorCategory.CONFIG)
            mode, allow = "disabled", {"--sandbox": ("disabled",)}
        args = ["--print", "--output-format", "json", "--sandbox", mode, "--workspace", request.workspace]
        if request.trust_workspace and self.has_flag("--trust"):
            args.append("--trust")          # only ever set for orchestrator-created worktrees
        if model:
            args += ["--model", model]
        args.append(request.prompt)
        return args, (), allow

    @staticmethod
    def os_sandbox_available() -> bool:
        """`agent --sandbox enabled` fails on Windows: 'Sandbox requires macOS or Linux' (observed 2026-12-11)."""
        return sys.platform != "win32"

    @staticmethod
    def broad_shell_permissions(workspace: str) -> list[str]:
        """Shell allowlist entries that are wildcards, from the user config and the worktree's project config.
        An unreadable config counts as broad (fail closed); a missing one adds nothing."""
        found: list[str] = []
        for path in (Path.home() / ".cursor" / "cli-config.json", Path(workspace) / ".cursor" / "cli.json"):
            if not path.exists():
                continue
            try:
                allow = (json.loads(path.read_text(encoding="utf-8")).get("permissions") or {}).get("allow") or []
            except (OSError, ValueError, AttributeError):
                found.append(f"{path.name}: unreadable")
                continue
            for entry in allow:
                text = str(entry).replace(" ", "")
                if not isinstance(entry, str) or text in ("*", "Shell", "Shell()") or (
                        text.startswith("Shell(") and "*" in text):
                    found.append(f"{path.name}: {entry}")
        return found

    def parse_success_payload(self, payload: Any, result: TaskResult) -> None:
        if not isinstance(payload, dict) or not ({"result", "is_error", "type"} & set(payload)):
            raise ValueError("unexpected JSON shape")
        self.tokens_from(payload.get("usage"), result)
        actual = payload.get("model") or payload.get("model_id")
        if isinstance(actual, str):
            result.actual_model = actual
        if payload.get("is_error") or payload.get("subtype") not in (None, "success"):
            result.status = "error"
            result.error_category = classify_failure(str(payload.get("result", ""))).value
            result.error_message = f"provider reported {payload.get('subtype') or 'error'}"
            return
        if payload.get("result") is None:
            raise MissingOutputError("no result field")
        if not isinstance(payload["result"], str):
            raise ValueError("missing result text")
        result.response_text = payload["result"]
        result.status = "success"
