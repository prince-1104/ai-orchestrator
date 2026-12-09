"""Minimal smoke tests: dry-run by default, one opt-in live run per provider.

A live run happens in a fresh disposable workspace containing a random verification
word. Success requires the provider to read the file and echo the word back, which
proves real execution rather than a canned reply. The workspace is fingerprinted
before and after to detect any modification by the analysis-only mode.
"""

from __future__ import annotations

from typing import Any

from .errors import OrchestratorError
from .execution import validate_args, validate_prompt
from .providers.base import ProviderAdapter, TaskRequest, mask_prompt
from .workspace import DisposableWorkspace

SMOKE_PROMPT = ("Read the file sample.txt in the current directory and reply with only the verification "
                "word it contains. Do not create, modify or delete any files and do not run shell commands.")


DRY_RUN_RESULT = "dry-run only: nothing was sent to the provider. Re-run with --live."


def previous_live_runs(adapter: ProviderAdapter) -> list[dict[str, Any]]:
    return [r for r in adapter.log.read()
            if r.get("provider") == adapter.name and r.get("kind") == "smoke-test"]


def run_smoke_test(adapter: ProviderAdapter, live: bool = False, keep_workspace: bool = False,
                   allow_repeat: bool = False, model: str | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {"provider": adapter.name, "live": live}
    health = adapter.health_check()
    report["health"] = {k: health.get(k) for k in ("status", "installed", "version", "authenticated", "billing")}

    with DisposableWorkspace(adapter.config.workspace_root, keep=keep_workspace) as ws:
        report["workspace"] = {"path": str(ws.path), "kept": keep_workspace}
        request = TaskRequest(prompt=SMOKE_PROMPT, workspace=str(ws.path), mode="analysis",
                              model=model, kind="smoke-test")
        if not live:
            try:
                ok, reason = adapter.execution_allowed()
                validate_prompt(request.prompt, adapter.config.execution["max_prompt_chars"])
                m = adapter.validate_model(model)
                effort, note = adapter.resolve_effort(None)
                args, stdin_text, value_flags = adapter.build_execute_args(request, m, effort)
                validate_args(args, adapter.command().via_shell, value_flags)
                report["dry_run"] = {
                    "would_execute": ok and health.get("billing", {}).get("verdict") == "subscription",
                    "blocked_reason": None if ok else reason,
                    "command": adapter.command().describe(),
                    "args": mask_prompt(args, request.prompt),
                    "prompt_via": "stdin" if stdin_text else "argv",
                    "effort_note": note,
                }
                if ok and health.get("billing", {}).get("verdict") != "subscription":
                    report["dry_run"]["blocked_reason"] = "billing not verified as subscription-only"
            except OrchestratorError as exc:
                report["dry_run"] = {"would_execute": False, "blocked_reason": str(exc),
                                     "error_category": exc.category.value}
            report["result"] = DRY_RUN_RESULT
            return report

        prior = previous_live_runs(adapter)
        if prior and not allow_repeat:
            report["result"] = "refused"
            report["detail"] = (f"{len(prior)} live smoke test(s) already logged for {adapter.name}; "
                                "pass --allow-repeat to spend more quota")
            return report

        result = adapter.execute(request)
        changes = ws.changes()
        response = result.response_text or ""
        nonce_found = ws.nonce in response
        report["task"] = result.to_dict()
        report["verification"] = {
            "nonce_echoed": nonce_found,
            "response_chars": len(response),
            "workspace_changes": changes,
            "workspace_unmodified": not any(changes.values()),
        }
        if result.status == "success" and nonce_found and not any(changes.values()):
            report["result"] = "pass"
        elif result.status == "success":
            report["result"] = "partial"
        else:
            report["result"] = "fail"
    return report
