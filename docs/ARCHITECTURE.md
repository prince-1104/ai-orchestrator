# Architecture — Phase 4A + 4B

A lightweight, standard-library-only harness that lets Claude Code (the primary
orchestrator) delegate analysis-only work to Cursor Agent CLI and Antigravity CLI
through their **native, subscription-authenticated** sessions.

```
                    ┌──────────────────────────────────────────────┐
  Claude Code  ───▶ │ orchestrator CLI  (doctor/providers/models/  │
 (orchestrator;     │                    usage/smoke-test)         │
  native subagents) └──────────────┬───────────────────────────────┘
                                   │
                    ┌──────────────▼───────────────┐   config.py  (JSON, policy-enforcing)
                    │ ProviderAdapter (base.py)    │◀─ billing.py (env allowlist, auth verdicts)
                    │  discover / health_check /   │   redaction.py
                    │  list_models / get_usage /   │   logstore.py (JSONL, metadata only)
                    │  execute / normalize_response│   workspace.py (disposable, fingerprinted)
                    └──┬────────────┬───────────┬──┘
          ClaudeCode   │   Cursor   │ Antigravity│
          Adapter      │   Adapter  │ Adapter    │
                       ▼            ▼            ▼
                    ┌──────────────────────────────────┐
                    │ execution.py: run_process()      │  argv-only, shell=False, arg policy,
                    │ resolve.py:   resolve_executable │  bounded output, timeout + tree kill,
                    └──────────────────────────────────┘  inter-process lock (1 worker)
                                   │
                claude.exe   node.exe index.js (cursor)   agy.exe
```

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | Loads JSON config, merges defaults, **rejects** policy violations (paid fallback, >1 worker, non-`analysis` modes, credential passthrough, unlisted default model). |
| `billing.py` | Builds an allowlisted child environment (all API-key / token / base-URL / Bedrock / Vertex switches removed); reports parent-env and Claude-settings conflicts by **name only**; interprets `claude auth status`. |
| `redaction.py` | Removes API keys, OAuth/JWT/bearer tokens, secret-named values, live secret env values and e-mail addresses from all output and logs. |
| `resolve.py` | Windows executable resolution. Unwraps npm `.cmd` shims to the native `claude.exe` and Cursor's `agent.cmd` to `versions/<latest>/node.exe index.js`, so prompts never pass through `cmd.exe`. Unknown shims are flagged `via_shell` and get a strict character allowlist. |
| `execution.py` | `run_process()`: list argv, `shell=False`, forbidden-flag/value policy, NUL & leading-dash checks, bounded stdout/stderr readers, timeout → `taskkill /T /F` tree kill, duration, task ids, `ExecutionLock` (msvcrt/fcntl; auto-released if holder dies). |
| `providers/base.py` | Adapter interface + shared policy: mode check, prompt validation, model verification (config **and** live list), billing verdict gate, lock, normalisation, failure classification, logging. |
| `providers/*.py` | Per-CLI discovery parsing, health/billing verdicts, model/usage parsing, analysis-only argument construction, JSON payload parsing. |
| `workspace.py` | Disposable temp workspace with marker file, random verification nonce, before/after SHA-256 fingerprint. |
| `smoke.py` | Dry-run (default) or one live analysis-only run per provider; refuses repeats unless `--allow-repeat`. |
| `logstore.py` | Append-only JSONL; unknown metrics written as `"unknown"`, never estimated. |

## Execution flow (`ProviderAdapter.execute`)

1. Provider enabled? Mode in `allowed_execution_modes` (only `analysis`)? Adapter-specific gate
   (Claude: `headless_execution_enabled` must be true — default false).
2. Prompt validation: non-empty, no NUL, no leading `-`, ≤ `max_prompt_chars`.
3. Workspace exists. Discovery (cached) confirms the CLI is installed.
4. **Billing gate** — `health_check()` verdict must be `subscription`; `unauthenticated`,
   `quota_exhausted`, `api_billing`, `ambiguous`, `unknown` all refuse (policy: stop on ambiguity).
5. Model: must be in `verified_models` **and**, where the CLI can list models, offered live.
6. Effort: passed only if the CLI exposes `--effort` and lists the value.
7. Arguments are built only from flags confirmed present in the installed CLI's `--help`.
8. Acquire the single-worker lock → `run_process()` with sanitised env, bounded output, timeout.
9. `normalize_response()`: launch error → timeout → non-zero exit (classified) → truncated →
   JSON parse (malformed) → provider status/is_error → answer present (analysis; else missing_output) → success. Tokens recorded only if reported.
10. JSONL log entry (metadata only), always written, including refusals.

## Analysis-only modes (verified flags, see capability matrix)

| Provider | Mode used | Notes |
|---|---|---|
| Cursor | `--print --mode ask --output-format json [--trust]` | `ask` documented as read-only. `--trust` added **only** for harness-created disposable workspaces (marker file). No `--force/--yolo`. |
| Antigravity | `--print <prompt> --mode plan --output-format json --print-timeout Ns` | agy only *warns* on unknown `--mode` values, so the harness hard-codes and validates the mode. |
| Claude Code | `--print --permission-mode plan --tools Read,Grep,Glob --permission-prompts none --no-session-persistence --output-format json`, prompt via **stdin** | Disabled by default; never executed live in Phase 4A. |

## Error categories

`auth_failure, quota_exhausted, billing_ambiguity, invalid_model, invalid_mode, unsafe_argument,
timeout, malformed_output, missing_output, not_installed, unsupported, disabled, concurrency_limit, config_error,
provider_error`.

---

## Phase 4B — task classification and model routing

Phase 4B adds a deterministic **recommendation** layer above the Phase 4A adapters. It never
executes a task or calls a model. Its output tells the master orchestrator one of three
things: do the task directly, delegate it to a specific provider/model/effort, or stop
(approval required, or no safe route). Usage: [ROUTING.md](ROUTING.md).

```
 Claude Code (master orchestrator: semantic classification)
        │ TaskSpec (JSON)                  optional: `classify` = keyword suggestion
        ▼                                            (never authoritative)
 ┌──────────────────────────── orchestrator/routing ─────────────────────────────┐
 │ schema.py   TaskSpec validation (strict enums, workspace-bound file paths)    │
 │ policy.py   routing_policies.json: fixed global guarantees, policies,         │
 │             approval + direct-execution rules, tighten-only project override  │
 │ registry.py model_registry.json: configured vs discovered fields per model    │
 │ quota.py    Unknown / Static / LiveAdapter quota sources; 4C hooks            │
 │ engine.py   Router.route() → RoutingDecision (10 ordered steps)               │
 │ context.py  wiring to Phase 4A Config/adapters; validate-config cross-checks  │
 └───────────────┬───────────────────────────────────────────────┬───────────────┘
                 │ reads (no execution)                          │ opt-in, no model calls
                 ▼                                               ▼
   Phase 4A Config (enabled, verified_models,     adapters: list_models(), --help effort
   allowed_execution_modes, Claude headless flag)  choices, get_usage() (agy only),
                                                    UsageLog summary (reported tokens)
```

### Module responsibilities

| Module | Responsibility |
|---|---|
| `routing/schema.py` | `TaskSpec` with the 15 fields; rejects unknown fields and values; normalises set-like lists so results are order-independent; checks lexically that `relevant_files` stay inside the workspace. |
| `routing/policy.py` | Parses `config/routing_policies.json` and rejects any change to the five fixed guarantees. Evaluates policies first-match in strictest-first order, with a mandatory catch-all. `apply_project_override` only tightens; forbidden keys raise `ConfigError`. |
| `routing/registry.py` | `ModelRecord` keeps the **configured** assessment (tags, cost tier, eligibility and evidence, efforts, enabled) separate from **discovered** facts (listed by CLI, label, accepted effort values). `apply_discovery` overlays live listings and never touches configured fields. Claude Code is validated as non-routable. |
| `routing/quota.py` | `UnknownQuotaSource` (default; no processes), `StaticQuotaSource` (mocks, and the basis for 4C manual snapshots), `LiveAdapterQuotaSource` (`agy usage --json` via the 4A adapter). Phase 4A log usage is attached as history. Extension protocols: `QuotaSource`, `ProviderStateGate`. |
| `routing/engine.py` | `Router` and `RoutingDecision`. Pure function of its inputs: fixed candidate order, total-order ranking keys, and no timestamps or randomness in the decision. |
| `routing/classifier.py` | Keyword suggestion. Errs towards higher risk; always `authoritative: false`. |
| `routing/context.py` | Builds a router from `Config` (`--discover`, `--live-quota`, `--project-config`). `validate_routing_config` cross-checks the registry against the harness `verified_models` and checks each policy is satisfiable. |

### Routing steps (`Router.route`)

1. Validate `TaskSpec` → `INVALID_TASK` on failure. Select the policy. Compute the effective
   requirements: task capabilities ∪ task-type requirements ∪ policy minimums. Effort is
   the task's value, else the policy default. Collect approval reasons: critical risk,
   sensitive operations, `edit` mode, `requires_approval`, or keyword classification above
   low/simple.
2. Delegation necessity → `DIRECT_EXECUTION` (or `APPROVAL_REQUIRED` with mode `direct`).
3. Evaluate every registry model and record **all** failing reasons per stage:
   * provider routable and enabled; Claude is always rejected
   * model enabled and allowed (project / policy)
   * `available`
   * in the harness `verified_models`
   * state gate (4C)
4. Capabilities ⊇ requirements.
5. `subscription_eligibility == "confirmed"`.
6. Execution mode allowed by the harness and the provider. Effort is supported, or explicitly
   not applicable (no effort control); with `--discover`, it must also be accepted by the CLI.
7–8. Rank eligible candidates by: task preferred model → task preferred provider → cost tier
   → provider preference → `provider:model_id`.
9. Known quota below the threshold skips a candidate. Under `no_quota_downgrade` this turns
   into `APPROVAL_REQUIRED`. Unknown quota is reported, never estimated.
10. `DELEGATE` / `APPROVAL_REQUIRED` / `NO_ELIGIBLE_PROVIDER` (with a structured blocker and
    `fallback: none`).

### Invariants enforced in code and tests

* No model invocation and no process launch in `route`/`explain-route`/`classify`/`routing-policy`/
  `validate-config` by default (tests patch `subprocess.Popen` to fail).
* Unconfirmed or unknown subscription eligibility is never routable. Unknown cost tier is never
  routable.
* User preferences only re-rank candidates that already passed every filter.
* High-risk and critical policies never substitute a model because of quota without approval.
* Claude headless is never routed, even if the 4A `headless_execution_enabled` flag is turned on.
* Project overrides cannot weaken global restrictions.
* The router itself never falls back and never edits (Phase 4C: fallback exists only in the coordinator, below).

## Phase 4C - quota, resilience and safe execution

```
 CLI (cli_phase4c.py) -> Coordinator -> Router(+QuotaGate, CircuitGate) -> adapters (Phase 4A)
                              |              |-> QuotaManager -> StateDB (SQLite, runtime/)
                              |-> BudgetManager (atomic reservations)   CircuitStore (persistent)
                              |-> TaskStateStore (resumable task state) usage.py (summaries)
```

| Module | Responsibility |
| --- | --- |
| `clock.py` | injectable clock (`SystemClock`, `FakeClock`) |
| `state.py` | SQLite state (`BEGIN IMMEDIATE` writers, WAL): snapshots, latches, circuits, reservations, attempts, task state, facts |
| `quota/config.py`, `quota/reset.py`, `quota/manager.py` | group/window structure, calendar reset math, snapshots, freshness, exhaustion latch, live refresh |
| `routing/quota_gate.py` | per-model assessment across *all* its quota groups; bands; unknown/stale/ambiguous-Auto handling |
| `failures.py`, `circuit.py` | failure taxonomy; CLOSED/OPEN/HALF_OPEN breakers at provider, group and model scope |
| `budget.py` | local budgets, atomic reservations, stale-reservation/crash recovery |
| `coordinator.py` | plan (dry-run) and execute: validate -> workspace -> quota -> billing -> budgets -> candidates -> reserve -> execute -> record -> health -> fallback |
| `taskstate.py`, `usage.py` | resumable task state (references only); usage summaries |

Invariants: stale/unknown quota is never unlimited; exhaustion is latched until newer evidence; cooldown, reset date and
manual reset never override billing, quota or authorisation; fallback is analysis-only, recoverable-failure-only, max two
attempts, unchanged-workspace-only; no paid API; no file editing; Claude headless disabled. See
[QUOTA_MANAGEMENT.md](QUOTA_MANAGEMENT.md).


---

## Phase 4D — local MCP interface

The harness is exposed to Claude Code over a stdio MCP server (`orchestrator/mcp_server`). The server owns
no domain logic: it composes the existing Router, Coordinator, QuotaManager, CircuitStore, BudgetManager and
TaskStateStore, rebuilding them per request so no quota/health/billing/authorization state is cached. Full
description, threat model and limits: [MCP_INTEGRATION.md](MCP_INTEGRATION.md).

| Module | Responsibility |
|---|---|
| `server.py`, `tools.py`, `schemas.py` | Protocol only (official `mcp` SDK, isolated environment): eight tools, strict input schemas, stdout reserved for JSON-RPC, logs to stderr |
| `service.py` | Tool logic: status, models, quota, routing, dry-run/live delegation, task status, usage, cancel (unsupported). Standard-library only |
| `authorization.py`, `store.py` | Operator-written allowlist and execution sessions (`mcp.db`); routing-decision records; idempotent delegation claims. Readable by tools, writable only by `mcp-auth` |
| `workspace.py` | Windows-aware canonicalization (junctions, symlinks, UNC, traversal, case) and allowlist containment |
| `response_formatter.py` | Redaction, explicit truncation, untrusted-worker-output framing, response budget |
| `settings.py` + `config/mcp.json` | Output limits, decision TTL, session ceilings |
| `cli_mcp.py` | Operator CLI `mcp-auth` (interactive confirmation for anything that widens authority) |

Additive change to Phase 4C: `Coordinator.execute/plan/dry_run` accept optional `allowed_providers` and `max_attempts`
that can only *narrow* the configured behaviour (used to bind an execution session). Defaults leave Phase 4C unchanged.
