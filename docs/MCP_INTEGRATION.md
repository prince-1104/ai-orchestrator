# MCP integration (Phase 4D)

A local **stdio** MCP server that exposes the existing orchestration harness to Claude Code in any
repository. It is a thin protocol layer: routing, quota groups, circuit breakers, budgets, task state,
provider execution and fallback are the Phase 4A-4C services, unchanged. No HTTP listener, no Docker,
no Redis, no cloud, no LLM inside the server.

```
Claude Code ──stdio/JSON-RPC──▶ server.py ─ tools.py ─ schemas.py        (protocol; needs `mcp` SDK)
                                         │
                                         ▼
                                  service.py  ◀── authorization.py ◀── store.py (mcp.db: allowlist, sessions)
                                  │   │   │         workspace.py          ▲
                                  │   │   └ response_formatter.py         │ written ONLY by
                                  ▼   ▼                                   │ `python -m orchestrator mcp-auth`
        Router (4B)  Coordinator (4C) ─ quota / circuits / budgets / task state ─ provider adapters (4A)
```

## Runtime and SDK

| Item | Value |
|---|---|
| MCP SDK | `mcp==2.3.0` (stable, official; pulls `mcp-types==2.3.0`) |
| Python | **3.10.0** (the only interpreter installed). `mcp 2.3.0` declares `Requires-Python >=3.10`, so no 3.11/3.12 was needed |
| Environment | `<repo>\.venv-mcp` (isolated). System Python and application environments are untouched |
| Pins | `requirements-mcp.txt` (full transitive lock, 30 packages) |
| Transport | stdio only. stdout carries protocol messages only; logs go to stderr (or `--log-file`) |
| Claude Code | 2.1.337 |
| Protocol versions | The server negotiated `2024-11-05`, `2025-03-26`, `2025-06-18` and `2025-11-25` in tests (`ProtocolTests`/`StdioTransportTests`); the SDK's newest revision is `2026-07-28`. The version Claude Code actually selected is recorded in the Phase 4D report |

The harness itself stays standard-library only. Only `server.py`, `tools.py` and `schemas.py` import the SDK;
`service.py`, `authorization.py`, `workspace.py`, `store.py`, `settings.py`, `response_formatter.py` and the
operator CLI run on plain Python 3.10.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-mcp-env.ps1     # creates .venv-mcp, installs the pins, runs a config check
```

## Tools (exactly eight)

| Tool | Read-only | What it does |
|---|---|---|
| `orchestrator_status` | yes | Enabled providers, auth/billing verdicts (no credentials), health, open circuits, execution mode, outstanding operator actions. Runs the providers' read-only status commands, never inference |
| `list_models` | yes | Eligible registry models, compact (capabilities, cost tier, efforts, billing class, quota groups). Filters: `provider`, `capability`. `include_ineligible` shows blocked models with reasons. `include_discovered` (needs `provider`) pages the CLI's full model list (`limit` ≤ 25 per page, `offset` ≤ 1000); the ~350 Cursor ids are never returned in one response |
| `get_quota` | yes | Normalized quota groups: windows, remaining %, freshness, reset, source, blocking reasons, local budgets. Cached by default; `refresh: true` runs the provider's documented read-only usage command (`agy usage`). Cursor/Claude have no programmatic quota command: operator snapshots only. Unknown stays `null` |
| `route_task` | no (stores a decision) | Phase 4B routing for a validated task. Returns `routing_decision_id` (expires), selection, effort, quota groups, reasons, fallbacks, approvals, blockers, rejected candidates. Never invokes inference. Inside an active session it only ranks the session's providers and first runs their read-only usage query; outside one it is a recommendation over cached evidence |
| `delegate_task` | no | Analysis-only execution through the Phase 4C coordinator. **Dry-run by default.** See below |
| `get_task_status` | yes | Persisted logical task state for tasks inside allowlisted workspaces only |
| `get_usage_summary` | yes | Aggregates: tasks, attempts, reported tokens (unreported stays unreported), local budgets, fallback frequency, MCP delegation states |
| `cancel_task` | yes | **Unsupported** (structured explanation). See Limitations |

There is deliberately no tool for quota set/clear/import, `confirm-overage`, circuit reset, policy or model-eligibility
changes, billing configuration, authorization changes, shell/command execution or credential access. A test asserts the
tool list, the service's public methods and that the protocol/service source contains none of those code paths.

### `delegate_task`

Inputs: `task` (strict Phase 4B schema, unknown fields rejected), `execution_request_id` (idempotency key, 8-128 chars),
optional `routing_decision_id`, `dry_run` (default **true**), `refresh_quota` (dry-run only; implied inside an active session, as live execution always refreshes).
There is no `model`, `provider`, `prompt`, `approved` or `permissions` input; the executed provider/model always come
from a fresh coordinator plan.

**Dry run**: workspace authorization → coordinator dry-run (billing verdicts, quota, circuits, budgets) → what *would*
happen, plus `live_authorization` (is an operator session active, which providers, attempts left). No inference, no
reservation, no task state.

**Live** runs these checks in order and stops at the first failure; every one is re-evaluated *now*:

1. A repeat of a known `execution_request_id` never executes: it reports the recorded state (or `IN_PROGRESS` /
   `AMBIGUOUS_EXECUTION`).
2. Server setting `live_execution_enabled`.
3. **Operator execution session** covering the workspace, task id, `analysis` mode, with attempts left and not expired.
4. Routing decision: present, unexpired (default TTL 600 s), issued for this exact task specification, status `DELEGATE`.
5. Task id unused (a `task_id` is delegated at most once; CLI-created ids are refused; an *unattempted blocked* id may be retried).
6. Session attempts reserved atomically (refunded if unused).
7. Coordinator `execute` with `approved=False`, restricted to the session's providers and attempt count: fresh quota
   refresh where a usage command exists, **fresh billing validation** (`subscription` verdict required, per call), circuit
   breakers, local budget reservation (single worker), analysis-only arguments, workspace fingerprint before/after,
   bounded analysis-only fallback. Claude headless stays disabled; no paid fallback; Cursor Auto stays blocked.

A stale routing decision therefore cannot bypass new quota, health or authorization state: the decision is only a
freshness/consistency check, and the plan is recomputed (`route_changed_since_decision` reports a different choice).
Tasks routed as `APPROVAL_REQUIRED` cannot be executed over MCP at all; the operator uses
`python -m orchestrator execute --approve`.

### Responses

Summary first, bounded detail second (limits in `config/mcp.json`):

| Limit | Default |
|---|---|
| `max_result_chars` (worker output) | 6000 |
| `max_response_chars` (whole response) | 24000 |
| `max_list_items` / `max_blockers` | 25 / 20 |
| `max_models_page_size` / `max_models_offset` | 25 / 1000 |

Worker output is returned as `worker_output {trust: "untrusted_worker_output", notice, content, truncated, total_chars}`.
Truncation is always explicit. Blockers, stop reasons, failure kinds and approval reasons are never truncated; if a response
exceeds the budget only worker text and descriptive lists shrink. Everything passes the harness redactor (keys, tokens,
e-mail addresses). Worker output is **not persisted**: a duplicate request returns status without the text.

## Authorization (operator-controlled)

MCP callers can read authorization but nothing in the MCP surface can create or widen it. It lives in `runtime/mcp.db`
and is managed only with the operator CLI:

```powershell
python -m orchestrator mcp-auth status
python -m orchestrator mcp-auth allow-workspace C:\path\to\repo           # interactive: type 'allow'
python -m orchestrator mcp-auth grant --workspace C:\path\to\repo --provider cursor `
       --task-id my-task-1 --max-attempts 1 --minutes 20                  # interactive: type 'grant'
python -m orchestrator mcp-auth revoke [--session es-...]                 # no confirmation needed
python -m orchestrator mcp-auth revoke-workspace C:\path\to\repo
```

A session binds the **workspace**, **providers** (`cursor`, `antigravity`; `claude_code` is rejected), an optional
**task-id scope**, **mode** (`analysis` only), **max attempts** (≤ 4) and **expiry** (≤ 120 min). `allow-workspace` and
`grant` refuse to run without an interactive terminal and the typed confirmation, so a tool-using model with only a
non-interactive shell cannot mint authority.

> **Honest limit.** This is an operator speed-bump, not a cryptographic boundary. Any process running as your OS user can
> edit `runtime/mcp.db`. Add `Bash(python -m orchestrator mcp-auth:*)` and `Bash(*mcp-auth*)` to Claude Code's
> **deny** rules (user settings) so the model cannot even attempt it. Registration does not grant tool permissions.

Authorization does not replace the existing protections: billing verification, quota groups and latched exhaustion,
circuit breakers, local budgets, the single-worker limit, and the Cursor Auto block all still apply. Environment
sanitization alone is never treated as proof of subscription billing.

## Workspace security

Every tool that takes a workspace canonicalizes it first, then requires it to sit inside an operator-allowlisted
directory (the allowlist entries are re-resolved on each check):

- Rejected: relative paths, `..` components, UNC/network/device paths (`\\server\share`, `//host`, `\\?\...`), alternate data
  streams, reserved device names, trailing dots/spaces, drive roots, missing directories, files.
- Symlinks and directory junctions are followed *before* authorization; a link out of the allowlist is refused and a link
  into it resolves to its real location. A target that resolves to UNC is refused.
- Comparison is case-insensitive on Windows and uses path-component containment (`ws-10` is not inside `ws-1`).
- `relevant_files` must stay inside the workspace lexically **and** after resolving links.
- Use disposable workspaces for integration tests and the canary (tests use temp directories; the canary uses a marker-file workspace).

**Provider ask/plan modes and the post-execution file check are not a security sandbox.** They are
defense-in-depth: the provider CLI is *asked* to be read-only; the harness only *detects* modification (by size/mtime
fingerprint) afterwards, flags `REQUIRES_REVIEW` and blocks fallback. A worker that misbehaves can still read anything the
OS user can read inside the CLI's reach. Treat all worker output as untrusted data.

## Lifecycle, idempotency, failure handling

| Situation | Behavior |
|---|---|
| Duplicate call, same `execution_request_id` | Never re-executes. Returns the recorded final status (`response_retained: false`), `IN_PROGRESS`, or `AMBIGUOUS_EXECUTION` |
| Same task id, new request id | `task_already_delegated` |
| Request id reused for another task spec | `request_id_reuse_mismatch` |
| Concurrent duplicates / different tasks | One claim per request; the existing atomic reservation + execution lock keep a single worker; surplus calls are blocked, not queued |
| Client disconnect / request cancel mid-run | The tool thread runs to completion or timeout; the reservation is released and the outcome recorded. A retry with the same id reports it |
| Server killed mid-run | Claim becomes `ambiguous` (dead owner or older than `execution_stale_seconds`), the reservation expires, the task is `INTERRUPTED`; **never replayed automatically** |
| Timeout | Existing engine kills the whole process tree (`taskkill /T /F`), attempt is `failed`, reservation closed |
| Blocked before any provider started | The claim is released so the same task id can be retried later; session attempts are refunded |
| Workspace changed during analysis | `REQUIRES_REVIEW`, no fallback |

Tasks run one at a time (`max_concurrent_workers=1`), synchronously, with no background or autonomous execution.

## Registering with Claude Code (Windows PowerShell)

`scripts\register-mcp.ps1` uses `claude mcp add/remove/get`, verifies that the installed CLI supports the flags it needs,
uses absolute paths to `.venv-mcp\Scripts\python.exe` and `scripts\orchestrator_mcp.py` (no dependence on the working
directory), refuses to overwrite an existing server of that name, never edits other MCP servers or settings, and copies
`~\.claude.json` to `~\.claude.json.bak-<timestamp>` before changing anything. **It is a dry run unless `-Apply`.**

```powershell
.\scripts\register-mcp.ps1                                    # show the command (local scope)
.\scripts\register-mcp.ps1 -Apply                             # local scope for this repo (validation)
.\scripts\register-mcp.ps1 -Apply -ProjectDir C:\work\myapp   # local scope for another project
.\scripts\register-mcp.ps1 -Apply -Scope user                 # all projects (only after you approve)
```

Equivalent native command: `claude mcp add --scope local --transport stdio ai-orchestrator -- <repo>\.venv-mcp\Scripts\python.exe <repo>\scripts\orchestrator_mcp.py`

**Rollback / unregister**

```powershell
.\scripts\register-mcp.ps1 -Apply -Unregister -Scope local [-ProjectDir C:\work\myapp]
.\scripts\register-mcp.ps1 -Apply -Unregister -Scope user
# or natively:  claude mcp remove ai-orchestrator --scope local
# or restore:   Copy-Item ~\.claude.json.bak-<timestamp> ~\.claude.json   (with Claude Code closed)
```

Registration does **not** enable any MCP permission. Claude Code will prompt for each tool. Reasonable allow rules are the
read-only tools (`mcp__ai-orchestrator__orchestrator_status`, `list_models`, `get_quota`, `get_task_status`,
`get_usage_summary`, `route_task`); keep `delegate_task` on "ask". Deny `mcp-auth` shell commands (see above).


For session-based operation without per-call prompts, see [AUTONOMOUS_MODE.md](AUTONOMOUS_MODE.md); the server-side session is then the control.
### The `orchestrate` skill

`skills\orchestrate\SKILL.md` is a short decision procedure: handle trivial work directly, classify, route, dry-run first,
treat output as evidence, keep final architectural/security judgement, never re-delegate, stop on blockers. It is guidance
only and enforces nothing (the server and operator do). Install it with `scripts\install-skill.ps1 -Apply` (copies to
`~\.claude\skills\orchestrate`, never overwrites) or copy it into a project's `.claude\skills\`. No external skill pack is installed.

## Operating it

1. `scripts\setup-mcp-env.ps1` (once).
2. Register at local scope; confirm `claude mcp get ai-orchestrator` shows it and `/mcp` lists the eight tools.
3. Operator: `mcp-auth allow-workspace <repo>`. Dry-runs and routing now work for that repo.
4. When live analysis is wanted: `mcp-auth grant ...` with the smallest scope that works; `mcp-auth revoke` afterwards.
5. Keep quota evidence current (`quota set` for Cursor; `agy usage` refresh is automatic for Antigravity).

### Prepared live canary (not run)

`scripts\mcp_canary.py` performs one real attempt through the real server and the official client against a disposable
workspace: `prepare` (creates it, prints the operator commands), `dry` (no inference), `live --i-approve-quota-use`
(one attempt, read-only; checks the random verification word comes back). It was **not** executed in Phase 4D.

## Limitations (stated plainly)

- **No cancellation.** The execution engine runs a provider attempt as a blocking child process and exposes no handle to the
  MCP layer, so a race-free cancel (tree kill + task state + reservation release) cannot be guaranteed. `cancel_task` returns
  `supported: false`. Every attempt is bounded by `budgets.max_attempt_seconds`; on timeout the tree is killed.
- If the MCP server process is killed during an attempt, the provider child process is not job-object-bound and may run
  until its own timeout; the task becomes `INTERRUPTED`/ambiguous and is never replayed.
- Authorization is operator-trust, not cryptography (see above). Ask/plan modes are not a sandbox.
- Worker output is not retained; if a response is lost, the same `task_id` cannot be re-delegated (use a new one).
- Cursor and Claude quota is operator-snapshot only; local budgets are safety limits, not official subscription limits.
- `route_task` runs no billing/budget checks (those happen at dry-run/execute); a `DELEGATE` decision is a recommendation.
- The MCP SDK 2.x line is new. It is pinned; upgrade deliberately and re-run `tests.test_mcp_protocol`.

## Tests

`tests/test_mcp_service.py` (service behavior with fake provider CLIs), `tests/test_mcp_security.py` (Windows paths, junctions,
operator CLI gating, settings, formatter, static surface checks) run on any interpreter. `tests/test_mcp_protocol.py` uses
the official SDK client in-memory and against a real stdio subprocess from another working directory; it needs `.venv-mcp`
and is skipped elsewhere:

```powershell
python -m unittest discover -s tests -t .                              # harness interpreter (protocol tests skipped)
.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -t .      # full, including protocol tests
```
