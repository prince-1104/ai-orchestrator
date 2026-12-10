"""Common provider adapter interface and shared behaviour.

Subclasses implement discovery parsing and argument construction; the base class
owns policy enforcement (mode, model, billing, prompt safety), locking, logging and
result normalisation so every provider is held to identical rules.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..billing import build_child_env
from ..config import Config, ProviderConfig
from ..errors import ErrorCategory, MissingOutputError, OrchestratorError
from ..execution import ExecutionLock, ProcessResult, new_task_id, run_process, validate_prompt
from ..logstore import UsageLog
from ..redaction import redact, redact_obj
from ..resolve import ResolvedCommand, override_command, resolve_executable

Runner = Callable[..., ProcessResult]
DIAGNOSTIC_CHARS = 600

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class TaskRequest:
    prompt: str
    workspace: str
    mode: str = "analysis"
    model: str | None = None
    effort: str | None = None
    timeout_seconds: float | None = None
    task_id: str | None = None
    kind: str = "task"  # "task" | "smoke-test"
    trust_workspace: bool = False   # Phase 4E: set only for orchestrator-managed worktrees


@dataclass
class TaskResult:
    task_id: str
    provider: str
    mode: str
    requested_model: str | None
    actual_model: str | None = None
    status: str = "pending"  # success | error | timeout | refused
    error_category: str = ErrorCategory.NONE.value
    error_message: str | None = None
    exit_code: int | None = None
    duration_s: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    response_text: str | None = None
    output_bytes: int | None = None
    output_truncated: bool = False
    effort_applied: str | None = None
    notes: list[str] = field(default_factory=list)
    argv: list[str] | None = None
    retry_after_s: float | None = None
    retry_at: str | None = None
    diagnostic: str | None = None   # bounded stderr notice for a missing answer; returned to the caller, never logged

    def to_dict(self, include_response: bool = False) -> dict[str, Any]:
        d = asdict(self)
        if not include_response:
            d.pop("response_text", None)
        d.pop("diagnostic", None)
        for key in ("actual_model", "input_tokens", "output_tokens"):
            if d.get(key) is None:
                d[key] = "unknown"
        return redact_obj(d)


# ---------------------------------------------------------------------------
# Help-text parsing helpers (discovery is driven by the installed CLI, not assumptions)
# ---------------------------------------------------------------------------

_FLAG_RE = re.compile(r"(?<![\w-])(--[A-Za-z][A-Za-z0-9-]*|-[A-Za-z])(?![\w-])")


_OPTION_LINE_RE = re.compile(r"^\s{0,6}-")


def _is_option_line(line: str) -> bool:
    """Option rows are lightly indented; wrapped description lines are deeply indented."""
    return bool(_OPTION_LINE_RE.match(line))


def parse_flags(help_text: str) -> list[str]:
    flags = set()
    for line in help_text.splitlines():
        stripped = line.strip()
        if _is_option_line(line):
            # Only the option-name column, e.g. "-p, --print  Print ..." or "--add-dir  ..."
            head = re.split(r"\s{2,}|\t", stripped, maxsplit=1)[0]
            flags.update(_FLAG_RE.findall(head))
    return sorted(flags)


def flag_block(help_text: str, flag: str) -> str:
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not _is_option_line(line):
            continue
        head = re.split(r"\s{2,}|\t", stripped, maxsplit=1)[0]
        if flag in _FLAG_RE.findall(head):
            block = [line]
            for nxt in lines[i + 1:]:
                if _is_option_line(nxt) or not nxt.strip():
                    break
                block.append(nxt)
            # Two-space join keeps the name/description boundary detectable even when
            # the description starts on the following line.
            return "  ".join(s.strip() for s in block)
    return ""


def parse_choices(help_text: str, flag: str) -> list[str]:
    """Extract enumerated values for ``flag`` from its help description, if any."""
    block = flag_block(help_text, flag)
    # Drop the option-name column so "--flag <value>" placeholders are not parsed.
    desc = re.split(r"\s{2,}|\t", block.strip(), maxsplit=1)
    desc = desc[1] if len(desc) > 1 else ""
    # 1. Commander style: (choices: "a", "b")
    m = re.search(r"\(choices:\s*([^)]*)\)", desc)
    if m:
        return re.findall(r'"([^"]+)"', m.group(1))
    # 2. Pipe lists: none|low|high  or  text | json | stream-json
    m = re.search(r"\b([A-Za-z][\w-]*(?:\s*\|\s*[A-Za-z][\w-]*)+)\b", desc)
    if m:
        return [t.strip() for t in m.group(1).split("|")]
    # 3. Quoted alternatives: "text" (default), "json" ..., or "stream-json"
    quoted = re.findall(r'"([A-Za-z][\w-]*)"', desc)
    if len(quoted) >= 2:
        return list(dict.fromkeys(quoted))
    # 4. Parenthesised single-word comma lists: (low, medium, high)
    for group in re.findall(r"\(([^()]*)\)", desc):
        items = [i.strip() for i in re.split(r",|\bor\b", group) if i.strip()]
        if len(items) >= 2 and all(re.fullmatch(r"[A-Za-z][\w-]*", i) for i in items):
            return items
    return []


def parse_subcommands(help_text: str) -> list[str]:
    subs, in_section = [], False
    for line in help_text.splitlines():
        low = line.strip().lower()
        if low in ("commands:", "available subcommands:"):
            in_section = True
            continue
        if in_section:
            if not line.strip():
                if subs:
                    in_section = False
                continue
            m = re.match(r"^\s{2}([a-z][\w-]*)(\|[a-z][\w-]*)?\b", line)
            if m:
                subs.append(m.group(1))
    return subs


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------

_CLASSIFIERS: list[tuple[ErrorCategory, re.Pattern[str]]] = [
    (ErrorCategory.QUOTA, re.compile(
        r"quota|rate[ -]?limit|usage limit|limit (reached|exceeded)|too many requests|\b429\b|"
        r"resource[_ ]exhausted|exhausted|out of (credits|requests)|credit balance", re.I)),
    (ErrorCategory.AUTH, re.compile(
        r"not (logged|signed) in|log ?in required|please (log|sign) ?in|unauthori[sz]ed|\b401\b|\b403\b|"
        r"authentication (failed|required|error)|invalid (api key|token|credentials)|session expired|"
        r"run `?(agent|claude|agy) (auth )?login", re.I)),
    (ErrorCategory.INVALID_MODEL, re.compile(
        r"(unknown|invalid|unsupported|unrecognized) model|model .{0,40}(not (found|available|supported))|"
        r"cannot use this model", re.I)),
    (ErrorCategory.BILLING_AMBIGUITY, re.compile(r"billing|payment required|\b402\b|usage[- ]based", re.I)),
    # Phase 4C categories (evaluated last so every earlier classification is unchanged).
    (ErrorCategory.PERMISSION_DENIED, re.compile(
        r"permission denied|\bEACCES\b|\bEPERM\b|operation not permitted|not permitted to|access is denied", re.I)),
    (ErrorCategory.TRANSIENT_NETWORK, re.compile(
        r"ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|network (error|unreachable)|connection "
        r"(reset|refused|closed|timed out)|socket hang up|temporarily unavailable|service unavailable|"
        r"bad gateway|gateway timeout|overloaded|\b50[234]\b", re.I)),
]


# A throttle is temporary; only wording about an allowance running out latches a quota group.
_RATE_RE = re.compile(r"rate[ -]?limit|too many requests|\b429\b", re.I)
_ALLOWANCE_RE = re.compile(r"quota|usage limit|(?<!resource[_ ])exhausted|out of (credits|requests)|credit balance|"
                           r"(weekly|monthly|daily|five[- ]hour|5h) limit", re.I)
_RETRY_AFTER_RE = re.compile(r"(?:retry[- _]?after|retry in|try again in)[\"']?\s*[:=]?\s*(\d{1,6}(?:\.\d+)?)\s*"
                             r"(ms\b|s\b|sec|second|m\b|min|h\b|hour)?", re.I)
_RETRY_AT_RE = re.compile(r"(?:retry[- _]?after|retry at|resets? at|try again (?:at|after))[\"']?\s*[:=]?\s*[\"']?"
                          r"(\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d))", re.I)


def parse_retry_hint(text: str) -> tuple[float | None, str | None]:
    """(seconds, ISO timestamp) as stated by the provider; (None, None) when it states neither.
    A bare number is seconds, as in the HTTP Retry-After header."""
    at = _RETRY_AT_RE.search(text or "")
    if at:
        return None, at.group(1)
    m = _RETRY_AFTER_RE.search(text or "")
    if not m:
        return None, None
    unit = (m.group(2) or "s").lower()
    scale = 0.001 if unit == "ms" else 3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1
    return float(m.group(1)) * scale, None


def classify_failure(text: str) -> ErrorCategory:
    if _RATE_RE.search(text or "") and not _ALLOWANCE_RE.search(text or ""):
        return ErrorCategory.RATE_LIMITED
    for category, pattern in _CLASSIFIERS:
        if pattern.search(text or ""):
            return category
    return ErrorCategory.PROVIDER_ERROR


def parse_json_output(text: str) -> Any:
    """Parse a JSON document, tolerating leading/trailing noise lines. Raises ValueError."""
    text = (text or "").strip()
    if not text:
        raise ValueError("empty output")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Fall back to the last line that is a complete JSON object.
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise ValueError("output is not valid JSON")


def mask_prompt(argv: list[str], prompt: str) -> list[str]:
    shown = prompt if len(prompt) <= 80 else prompt[:77] + "..."
    return ["<prompt>" if a in (prompt, shown) else a for a in argv]


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# ---------------------------------------------------------------------------
# Adapter base
# ---------------------------------------------------------------------------


class ProviderAdapter(ABC):
    name: str = ""
    display_name: str = ""
    analysis_mode_description: str = ""

    def __init__(self, config: Config, runner: Runner = run_process, log: UsageLog | None = None):
        self.config = config
        self.pconf: ProviderConfig = config.providers[self.name]
        self.runner = runner
        self.log = log or UsageLog(config.log_path)
        self._command: ResolvedCommand | None = None
        self._discovery: dict[str, Any] | None = None
        self._models: dict[str, Any] | None = None
        self._health: dict[str, Any] | None = None

    # -- process helpers ---------------------------------------------------

    def command(self) -> ResolvedCommand:
        if self._command is None:
            if self.pconf.command_override:
                self._command = override_command(self.pconf.command_override)
            else:
                self._command = resolve_executable(self.pconf.executable, provider=self.name)
        return self._command

    def child_env(self) -> dict[str, str]:
        return build_child_env(passthrough=self.config.execution.get("env_passthrough", []))

    def run(self, args: list[str], *, cwd: str | None = None, timeout: float | None = None,
            stdin_text: str | None = None, value_flags: tuple[str, ...] = ()) -> ProcessResult:
        return self.runner(
            self.command(), args,
            cwd=cwd or str(Path.home()),
            env=self.child_env(),
            timeout=timeout or self.pconf.discovery_timeout_seconds,
            max_output_bytes=self.config.execution["max_output_bytes"],
            stdin_text=stdin_text,
            value_flags=value_flags,
        )

    def run_json(self, args: list[str], **kw: Any) -> tuple[Any, ProcessResult]:
        proc = self.run(args, **kw)
        if not proc.ok:
            return None, proc
        try:
            return parse_json_output(proc.stdout), proc
        except ValueError:
            return None, proc

    # -- discovery ---------------------------------------------------------

    def discover(self, refresh: bool = False) -> dict[str, Any]:
        if self._discovery is not None and not refresh:
            return self._discovery
        info: dict[str, Any] = {"provider": self.name, "display_name": self.display_name,
                                "enabled": self.pconf.enabled}
        try:
            cmd = self.command()
        except OrchestratorError as exc:
            info.update(installed=False, error=str(exc), error_category=exc.category.value)
            self._discovery = info
            return info
        info.update(installed=True, executable=cmd.describe())

        version = self.run(["--version"])
        info["version"] = version.stdout.strip().splitlines()[0] if version.ok and version.stdout.strip() else None
        if not version.ok:
            info["version_error"] = self._proc_error(version)

        help_proc = self.run(["--help"])
        help_text = (help_proc.stdout or "") + "\n" + (help_proc.stderr or "")
        info["help_available"] = bool(help_text.strip())
        info["flags"] = parse_flags(help_text)
        info["subcommands"] = parse_subcommands(help_text)
        info["_help_text"] = help_text
        info["capabilities"] = self.derive_capabilities(help_text, info["flags"], info["subcommands"])
        self._discovery = info
        return info

    def public_discovery(self) -> dict[str, Any]:
        d = dict(self.discover())
        d.pop("_help_text", None)
        return redact_obj(d)

    def has_flag(self, flag: str) -> bool:
        return flag in self.discover().get("flags", [])

    def choices(self, flag: str) -> list[str]:
        return parse_choices(self.discover().get("_help_text", ""), flag)

    @staticmethod
    def _proc_error(proc: ProcessResult) -> dict[str, Any]:
        if proc.launch_error:
            return {"category": ErrorCategory.NOT_INSTALLED.value, "detail": redact(proc.launch_error)}
        if proc.timed_out:
            return {"category": ErrorCategory.TIMEOUT.value, "detail": f"timed out after {proc.duration_s}s"}
        return {"category": classify_failure(proc.stderr + "\n" + proc.stdout).value,
                "exit_code": proc.exit_code}

    # -- provider-specific hooks --------------------------------------------

    @abstractmethod
    def derive_capabilities(self, help_text: str, flags: list[str], subcommands: list[str]) -> dict[str, Any]:
        ...

    @abstractmethod
    def health_check(self) -> dict[str, Any]:
        """Installed/auth/billing verdict. Must not consume model quota."""

    @abstractmethod
    def list_models(self) -> dict[str, Any]:
        ...

    @abstractmethod
    def get_usage(self) -> dict[str, Any]:
        ...

    @abstractmethod
    def build_execute_args(self, request: TaskRequest, model: str | None,
                           effort: str | None) -> tuple[list[str], str | None, tuple[str, ...]]:
        """Return (args, stdin_text, value_flags) for an analysis-only execution."""

    @abstractmethod
    def parse_success_payload(self, payload: Any, result: TaskResult) -> None:
        """Fill result fields from parsed JSON output; raise ValueError if malformed."""

    def execution_allowed(self) -> tuple[bool, str | None]:
        return True, None

    # -- Phase 4E controlled writing ----------------------------------------------------------
    # Default: a provider is analysis-only until its adapter documents and implements a controlled writing mode.
    def write_capability(self) -> dict[str, Any]:
        return {"provider": self.name, "controlled_write_supported": False, "status": "analysis_only",
                "verified": False, "reason": "no documented controlled writing mode is implemented for this provider"}

    def build_write_args(self, request: TaskRequest, model: str | None, effort: str | None
                         ) -> tuple[list[str], tuple[str, ...], dict[str, tuple[str, ...]]]:
        """Return (args, value_flags, allow_flag_values) for a writing run in ``request.workspace`` (a managed
        worktree). Must never use force/yolo/bypass flags."""
        raise OrchestratorError(f"{self.name} has no controlled writing mode", ErrorCategory.UNSUPPORTED)

    def prepare_write(self, request: TaskRequest) -> dict[str, Any]:
        """All pre-start policy checks for a writing run (billing, model, effort, capability, prompt safety).
        Raises OrchestratorError (provider never started) or returns what the lifecycle runner needs."""
        self._precheck(request, check_mode=False)
        cap = self.write_capability()
        if not cap.get("controlled_write_supported"):
            raise OrchestratorError(f"{self.name} writing is not supported: {cap.get('reason') or cap.get('missing_flags')}",
                                    ErrorCategory.UNSUPPORTED)
        model = self.validate_model(request.model)
        effort, note = self.resolve_effort(request.effort)
        args, value_flags, allow = self.build_write_args(request, model, effort)
        return {"args": args, "value_flags": value_flags, "allow_flag_values": allow, "model": model,
                "effort": effort, "effort_note": note, "command": self.command(), "env": self.child_env(),
                "max_output_bytes": self.config.execution["max_output_bytes"]}

    # -- shared policy checks ------------------------------------------------

    def billing_verdict(self) -> dict[str, Any]:
        if self._health is None:
            self._health = self.health_check()
        return self._health.get("billing", {"verdict": "unknown"})

    def validate_model(self, model: str | None) -> str | None:
        model = model or self.pconf.default_model
        if model is None:
            return None
        if model not in self.pconf.verified_models:
            raise OrchestratorError(
                f"model {model!r} is not in providers.{self.name}.verified_models", ErrorCategory.INVALID_MODEL)
        live = self.list_models()
        if live.get("supported") and live.get("models"):
            ids = {m["id"] for m in live["models"]}
            if model not in ids:
                raise OrchestratorError(
                    f"model {model!r} is configured but not offered by the installed CLI",
                    ErrorCategory.INVALID_MODEL)
        return model

    def resolve_effort(self, effort: str | None) -> tuple[str | None, str | None]:
        effort = effort or self.config.execution["default_effort"]
        if not self.has_flag("--effort"):
            return None, "effort not supported by this CLI; ignored"
        allowed = self.choices("--effort")
        if allowed and effort not in allowed:
            return None, f"effort {effort!r} not offered by CLI ({allowed}); ignored"
        return effort, None

    def _precheck(self, request: TaskRequest, check_mode: bool = True) -> None:
        if not self.pconf.enabled:
            raise OrchestratorError(f"provider {self.name} is disabled in config", ErrorCategory.DISABLED)
        allowed_modes = self.config.execution["allowed_execution_modes"]
        if check_mode and request.mode not in allowed_modes:
            raise OrchestratorError(f"mode {request.mode!r} not allowed (allowed: {allowed_modes})",
                                    ErrorCategory.INVALID_MODE)
        ok, reason = self.execution_allowed()
        if not ok:
            raise OrchestratorError(reason or "execution disabled", ErrorCategory.DISABLED)
        validate_prompt(request.prompt, self.config.execution["max_prompt_chars"])
        ws = Path(request.workspace)
        if not ws.is_dir():
            raise OrchestratorError(f"workspace does not exist: {ws}", ErrorCategory.CONFIG)
        disc = self.discover()
        if not disc.get("installed"):
            raise OrchestratorError(disc.get("error", "not installed"), ErrorCategory.NOT_INSTALLED)
        verdict = self.billing_verdict()
        if verdict.get("verdict") != "subscription":
            if verdict.get("verdict") == "unauthenticated":
                raise OrchestratorError("provider is not authenticated", ErrorCategory.AUTH)
            if verdict.get("verdict") == "quota_exhausted":
                raise OrchestratorError("provider reports no remaining quota", ErrorCategory.QUOTA)
            raise OrchestratorError(
                f"subscription-only billing not verified ({verdict.get('verdict')}: {verdict.get('reason', '')}); "
                "stopping per policy", ErrorCategory.BILLING_AMBIGUITY)

    # -- execution ------------------------------------------------------------

    def execute(self, request: TaskRequest) -> TaskResult:
        task_id = request.task_id or new_task_id()
        result = TaskResult(task_id=task_id, provider=self.name, mode=request.mode,
                            requested_model=request.model or self.pconf.default_model)
        try:
            self._precheck(request)
            model = self.validate_model(request.model)
            result.requested_model = model
            effort, note = self.resolve_effort(request.effort)
            result.effort_applied = effort
            if note:
                result.notes.append(note)
            args, stdin_text, value_flags = self.build_execute_args(request, model, effort)
            lock_path = self.config.log_path.parent / ".execution.lock"
            with ExecutionLock(lock_path):
                proc = self.runner(
                    self.command(), args, cwd=request.workspace, env=self.child_env(),
                    timeout=request.timeout_seconds or self.pconf.timeout_seconds,
                    max_output_bytes=self.config.execution["max_output_bytes"],
                    stdin_text=stdin_text, value_flags=value_flags)
            self.normalize_response(proc, result)
            result.argv = mask_prompt(proc.argv_display, request.prompt)
        except OrchestratorError as exc:
            result.status = "refused"
            result.error_category = exc.category.value
            result.error_message = redact(str(exc))
        finally:
            self.log.record({**result.to_dict(), "prompt_chars": len(request.prompt or ""),
                             "kind": request.kind})
        return result

    def normalize_response(self, proc: ProcessResult, result: TaskResult) -> TaskResult:
        result.exit_code = proc.exit_code
        result.duration_s = proc.duration_s
        result.output_bytes = proc.stdout_bytes
        result.output_truncated = proc.stdout_truncated
        combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
        if proc.exit_code != 0 or '"is_error": true' in combined or '"status": "ERROR"' in combined:
            result.retry_after_s, result.retry_at = parse_retry_hint(combined)

        if proc.launch_error:
            result.status, result.error_category = "error", ErrorCategory.NOT_INSTALLED.value
            result.error_message = redact(proc.launch_error)
            return result
        if proc.timed_out:
            result.status, result.error_category = "timeout", ErrorCategory.TIMEOUT.value
            result.error_message = f"timed out after {proc.duration_s}s; process tree terminated"
            return result
        if proc.exit_code != 0:
            result.status = "error"
            result.error_category = classify_failure(combined).value
            result.error_message = f"exit code {proc.exit_code}"
            self._try_parse_error_payload(proc, result)
            return result
        if proc.stdout_truncated:
            result.status, result.error_category = "error", ErrorCategory.MALFORMED_OUTPUT.value
            result.error_message = "output exceeded max_output_bytes; JSON incomplete"
            return result
        try:
            payload = parse_json_output(proc.stdout)
            self.parse_success_payload(payload, result)
        except MissingOutputError:
            return self._missing_output(proc, result)
        except ValueError as exc:
            result.status, result.error_category = "error", ErrorCategory.MALFORMED_OUTPUT.value
            result.error_message = redact(f"could not parse provider output: {exc}")
            result.response_text = None
            return result
        # An analysis run exists to produce an answer. A writing run's product is its worktree diff instead.
        if result.mode == "analysis" and result.status == "success" and not (result.response_text or "").strip():
            return self._missing_output(proc, result)
        return result

    @staticmethod
    def _missing_output(proc: ProcessResult, result: TaskResult) -> TaskResult:
        result.status, result.error_category = "error", ErrorCategory.MISSING_OUTPUT.value
        result.error_message = "provider reported success but returned no answer text"
        result.response_text = None
        result.diagnostic = redact((proc.stderr or "").strip())[-DIAGNOSTIC_CHARS:] or None
        return result

    def _try_parse_error_payload(self, proc: ProcessResult, result: TaskResult) -> None:
        try:
            payload = parse_json_output(proc.stdout)
        except ValueError:
            return
        if isinstance(payload, dict):
            text = json.dumps(payload)
            cat = classify_failure(text)
            if cat != ErrorCategory.PROVIDER_ERROR:
                result.error_category = cat.value

    @staticmethod
    def tokens_from(usage: Any, result: TaskResult) -> None:
        if not isinstance(usage, dict):
            return
        it = _int_or_none(usage.get("input_tokens", usage.get("inputTokens")))
        ot = _int_or_none(usage.get("output_tokens", usage.get("outputTokens")))
        # Treat an all-zero report as "not reported" rather than a real measurement.
        if it == 0 and ot == 0:
            return
        result.input_tokens, result.output_tokens = it, ot
