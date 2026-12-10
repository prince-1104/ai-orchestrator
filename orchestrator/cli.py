"""Command-line interface.

Phase 4A: doctor, providers, models, usage, smoke-test.
Phase 4B (routing; never invokes a model): classify, route, explain-route,
routing-policy, validate-config.

Phase 4C (see cli_phase4c.py): quota, health, circuit, execute, usage summary, task-state.

All output is JSON on stdout, redacted. Exit codes: 0 ok, 1 warnings/failures (for
routing: APPROVAL_REQUIRED or NO_ELIGIBLE_PROVIDER), 2 configuration error or
invalid task.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .billing import claude_settings_conflicts, env_conflicts
from .config import PROVIDER_NAMES, load_config
from .errors import ConfigError
from .logstore import UsageLog
from .providers import get_adapter
from .redaction import redact_obj
from .smoke import DRY_RUN_RESULT, run_smoke_test


def _emit(data: Any) -> None:
    text = json.dumps(redact_obj(data), indent=2, ensure_ascii=False, default=str)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _selected(config, provider: str | None) -> list[str]:
    if provider:
        return [provider]
    return [n for n in PROVIDER_NAMES if config.providers[n].enabled]


def cmd_doctor(config, args) -> int:
    checks: dict[str, Any] = {
        "harness_version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "config": config.summary(),
        "billing_environment": env_conflicts(),
        "claude_settings": claude_settings_conflicts(),
        "providers": {},
    }
    if sys.version_info < (3, 10):
        checks["python_error"] = "Python 3.10+ required"
    try:
        config.log_path.parent.mkdir(parents=True, exist_ok=True)
        checks["log_dir_writable"] = True
    except OSError as exc:
        checks["log_dir_writable"] = f"no: {exc}"
    worst = "ok"
    for name in _selected(config, args.provider):
        adapter = get_adapter(name, config)
        health = adapter.health_check()
        checks["providers"][name] = health
        if health.get("status") != "ok":
            worst = "warning"
    if checks["billing_environment"] or any(c["severity"] == "error" for c in checks["claude_settings"]):
        worst = "warning"
    checks["overall"] = worst
    checks["reminders"] = [
        "Disable usage-based / overage / extra-usage billing in each provider's account settings; "
        "this harness can only control local configuration.",
        "Claude headless execution stays disabled until you set providers.claude_code."
        "headless_execution_enabled=true after verifying subscription auth.",
    ]
    _emit(checks)
    return 0 if worst == "ok" else 1


def cmd_providers(config, args) -> int:
    out = {}
    for name in _selected(config, args.provider):
        out[name] = get_adapter(name, config).public_discovery()
    _emit({"providers": out})
    return 0 if all(p.get("installed") for p in out.values()) else 1


def cmd_models(config, args) -> int:
    out = {}
    for name in _selected(config, args.provider):
        listing = get_adapter(name, config).list_models()
        ids = {m["id"] for m in listing.get("models", [])}
        configured = listing.get("configured_verified_models", [])
        listing["configured_but_unavailable"] = (
            sorted(m for m in configured if m not in ids) if listing.get("supported") else "cannot verify")
        listing["model_count"] = len(listing.get("models", []))
        if not args.full:
            listing["models"] = [m["id"] for m in listing.get("models", [])]
        out[name] = listing
    _emit({"models": out})
    drift = any(isinstance(v["configured_but_unavailable"], list) and v["configured_but_unavailable"]
                for v in out.values())
    return 1 if drift else 0


def cmd_usage(config, args) -> int:
    if getattr(args, "view", None) == "summary":
        from .cli_phase4c import cmd_usage_summary

        return cmd_usage_summary(config, args)
    data: dict[str, Any] = {"log": UsageLog(config.log_path).summary()}
    if not args.no_live:
        data["live_quota"] = {n: get_adapter(n, config).get_usage() for n in _selected(config, args.provider)}
    _emit(data)
    return 0


def cmd_smoke(config, args) -> int:
    adapter = get_adapter(args.provider, config)
    report = run_smoke_test(adapter, live=args.live, keep_workspace=args.keep_workspace,
                            allow_repeat=args.allow_repeat, model=args.model)
    _emit(report)
    return 0 if report.get("result") in ("pass", DRY_RUN_RESULT) else 1


# ---------------------------------------------------------------------------
# Phase 4B routing commands (no model invocation, no quota consumption)
# ---------------------------------------------------------------------------

ROUTE_EXIT = {"DIRECT_EXECUTION": 0, "DELEGATE": 0, "APPROVAL_REQUIRED": 1, "NO_ELIGIBLE_PROVIDER": 1,
              "INVALID_TASK": 2}


def _task_input(args) -> Any:
    """Task from --task FILE / --task - (stdin), or from inline flags."""
    if args.task:
        text = sys.stdin.read() if args.task == "-" else Path(args.task).read_text(encoding="utf-8")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            return {"_invalid_json": str(exc)}
    task: dict[str, Any] = {
        "objective": args.objective,
        "task_type": args.type,
        "complexity": args.complexity,
        "risk_level": args.risk,
        "workspace": args.workspace or str(Path.cwd()),
        "execution_mode": args.mode,
        "required_capabilities": args.capability or [],
        "relevant_files": args.file or [],
        "acceptance_criteria": args.criterion or [],
        "sensitive_operations": args.sensitive or [],
        "classification_source": args.classification_source,
    }
    if args.effort:
        task["recommended_effort"] = args.effort
    if args.prefer_provider:
        task["preferred_provider"] = args.prefer_provider
    if args.prefer_model:
        task["preferred_model"] = args.prefer_model
    if args.task_id:
        task["task_id"] = args.task_id
    elif isinstance(args.objective, str):
        digest = hashlib.sha256(json.dumps(task, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        task["task_id"] = f"task-{digest}"
    return {k: v for k, v in task.items() if v is not None}


def _decide(config, args):
    from .routing.context import build_router

    router = build_router(config, project_override=args.project_config, discover=args.discover,
                          live_quota=args.live_quota)
    task = _task_input(args)
    if isinstance(task, dict) and "_invalid_json" in task:
        from .routing.engine import INVALID_TASK, RoutingDecision

        return RoutingDecision(task_id=None, decision_status=INVALID_TASK,
                               validation_errors=[f"task file is not valid JSON: {task['_invalid_json']}"])
    return router.route(task)


def _routing_guard(func):
    def wrapper(config, args) -> int:
        try:
            return func(config, args)
        except ConfigError as exc:
            _emit({"error": "config_error", "detail": str(exc)})
            return 2
        except OSError as exc:
            _emit({"error": "input_error", "detail": str(exc)})
            return 2
    return wrapper


def cmd_classify(config, args) -> int:
    from .routing.classifier import classify

    try:
        _emit(classify(args.objective, workspace=args.workspace, task_id=args.task_id))
    except ValueError as exc:
        _emit({"error": "invalid_input", "detail": str(exc)})
        return 2
    return 0


@_routing_guard
def cmd_route(config, args) -> int:
    decision = _decide(config, args)
    _emit(decision.to_dict(include_trace=args.trace))
    return ROUTE_EXIT[decision.decision_status]


@_routing_guard
def cmd_explain_route(config, args) -> int:
    from .routing.engine import explain

    decision = _decide(config, args)
    lines = explain(decision)
    if args.text:
        sys.stdout.write("\n".join(lines) + "\n")
    else:
        _emit({"explanation": lines, "decision": decision.to_dict(include_trace=True)})
    return ROUTE_EXIT[decision.decision_status]


@_routing_guard
def cmd_routing_policy(config, args) -> int:
    from .routing.context import load_routing

    policies, registry = load_routing(config, args.project_config)
    data = policies.to_dict()
    if args.policy:
        if args.policy not in policies.policies:
            _emit({"error": "unknown_policy", "detail": f"choose from {list(policies.policies)}"})
            return 2
        data = {"policy": policies.policies[args.policy].to_dict(), "source": policies.source,
                "project_override": policies.project_override}
    out = {"routing_policies": data,
           "model_registry": registry.to_dict() if args.full else registry.summary()}
    _emit(out)
    return 0


def cmd_validate_config(config, args) -> int:
    from .routing.context import validate_routing_config

    report = validate_routing_config(config, args.project_config)
    _emit(report)
    return 0 if report.get("valid") else 2


def _add_task_args(p: argparse.ArgumentParser) -> None:
    from .routing.schema import (CLASSIFICATION_SOURCES, COMPLEXITIES, EFFORTS, RISK_LEVELS, SENSITIVE_OPERATIONS,
                                 TASK_EXECUTION_MODES, TASK_TYPES)

    p.add_argument("--task", help="task spec JSON file, or '-' for stdin (overrides inline flags)")
    p.add_argument("--task-id")
    p.add_argument("--objective")
    p.add_argument("--type", choices=TASK_TYPES)
    p.add_argument("--complexity", choices=COMPLEXITIES)
    p.add_argument("--risk", choices=RISK_LEVELS)
    p.add_argument("--effort", choices=EFFORTS, help="recommended effort (default: the policy's default)")
    p.add_argument("--mode", choices=TASK_EXECUTION_MODES, default="analysis")
    p.add_argument("--capability", action="append", help="required capability (repeatable)")
    p.add_argument("--file", action="append", help="relevant file (repeatable)")
    p.add_argument("--criterion", action="append", help="acceptance criterion (repeatable)")
    p.add_argument("--sensitive", action="append", choices=SENSITIVE_OPERATIONS, help="sensitive operation (repeatable)")
    p.add_argument("--workspace")
    p.add_argument("--prefer-provider", choices=PROVIDER_NAMES)
    p.add_argument("--prefer-model")
    p.add_argument("--classification-source", choices=CLASSIFICATION_SOURCES, default="orchestrator")
    p.add_argument("--project-config", help="project-level routing override JSON (may only tighten policy)")
    p.add_argument("--discover", action="store_true",
                   help="refresh model availability from the CLIs' listing commands (no model invoked)")
    p.add_argument("--live-quota", action="store_true",
                   help="read Antigravity quota via `agy usage --json` (no model invoked)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestrator", description="Phase 4A/4B/4C AI orchestration harness")
    parser.add_argument("--config", help="path to JSON config (default: config/orchestrator.json)")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="environment, auth and billing-safety checks")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("providers", help="discover installed CLIs, versions, flags and capabilities")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.set_defaults(func=cmd_providers)

    p = sub.add_parser("models", help="list models reported by each CLI and check configured ids")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.add_argument("--full", action="store_true", help="include model labels")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("usage", help="summarise the execution log and live quota where supported "
                                     "(`usage summary`: Phase 4C attempts, budgets, quotas, blocked scopes)")
    p.add_argument("view", nargs="?", choices=["summary"], help="`summary` for the Phase 4C usage summary")
    p.add_argument("--format", choices=("json", "text"), default="json")
    p.add_argument("--provider", choices=PROVIDER_NAMES)
    p.add_argument("--no-live", action="store_true", help="do not query providers")
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("smoke-test", help="dry-run (default) or one live analysis-only smoke test")
    p.add_argument("--provider", choices=PROVIDER_NAMES, required=True)
    p.add_argument("--live", action="store_true", help="actually execute (consumes a small amount of quota)")
    p.add_argument("--model", help="verified model id (default: provider default)")
    p.add_argument("--keep-workspace", action="store_true")
    p.add_argument("--allow-repeat", action="store_true", help="permit another live run for this provider")
    p.set_defaults(func=cmd_smoke)

    p = sub.add_parser("classify", help="keyword-based, low-confidence task classification suggestion")
    p.add_argument("objective")
    p.add_argument("--workspace")
    p.add_argument("--task-id")
    p.set_defaults(func=cmd_classify)

    p = sub.add_parser("route", help="deterministic routing decision for a task (executes nothing)")
    _add_task_args(p)
    p.add_argument("--trace", action="store_true", help="include the step-by-step routing trace")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("explain-route", help="routing decision with a step-by-step explanation")
    _add_task_args(p)
    p.add_argument("--text", action="store_true", help="plain-text explanation instead of JSON")
    p.set_defaults(func=cmd_explain_route)

    p = sub.add_parser("routing-policy", help="show effective routing policies and the model registry")
    p.add_argument("--policy", help="show a single policy")
    p.add_argument("--project-config", help="apply a project-level override")
    p.add_argument("--full", action="store_true", help="full registry records (configured vs discovered)")
    p.set_defaults(func=cmd_routing_policy)

    p = sub.add_parser("validate-config", help="validate harness config, routing policies, registry and override")
    p.add_argument("--project-config", help="project-level routing override JSON to validate")
    p.set_defaults(func=cmd_validate_config)

    from .cli_phase4c import register

    register(sub, _add_task_args)
    from .cli_mcp import register as register_mcp

    register_mcp(sub)
    from .cli_eng import register as register_eng

    register_eng(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        _emit({"error": "config_error", "detail": str(exc)})
        return 2
    return args.func(config, args)
