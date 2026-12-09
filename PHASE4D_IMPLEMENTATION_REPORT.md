# Phase 4D implementation report: local MCP integration

Date: 2026-12-09. Scope: Phase 4D only. No real provider inference was run, no paid API was used, no application
repository was modified.

## Result

The existing harness is exposed as a local **stdio MCP server** with eight tools, an operator-controlled
authorization layer (outside the MCP surface), Windows workspace validation, idempotent delegation, a Claude Code
`orchestrate` skill, setup/registration/rollback scripts and protocol-level tests. The server is registered with Claude
Code at **local scope** (operator-approved) and Claude Code's own health check reports it **Connected**.

| | |
|---|---|
| MCP SDK | `mcp==2.3.0` (+ `mcp-types==2.3.0`), full lock in `requirements-mcp.txt` (30 packages) |
| Python runtime | 3.10.0 in the isolated `.venv-mcp` (the only interpreter installed). `mcp 2.3.0` declares `Requires-Python >=3.10`, so the "3.11+/3.12" contingency did not apply and nothing was installed system-wide |
| Claude Code | 2.1.337 |
| Transport | stdio only; no listener, Docker, Redis or cloud |
| Protocol versions | Server negotiated 2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25 in tests and answered an SDK-latest (2026-07-28) client in-memory. **The version Claude Code selected was not directly observable** (see limitations) |

## Tests (actual counts)

| Run | Result |
|---|---|
| Baseline before changes (harness Python 3.10) | **244 passed** |
| After Phase 4D, harness Python 3.10 (`python -m unittest discover -s tests -t .`) | **346 run, OK, 13 skipped** (the protocol tests need the SDK) |
| After Phase 4D, isolated `.venv-mcp` | **346 run, OK, 0 skipped**, includes the 13 protocol tests |

All 244 original tests still pass. 102 tests were added: `test_mcp_service.py` 55, `test_mcp_security.py` 34,
`test_mcp_protocol.py` 13.

What each layer proves (kept distinct on purpose):

| Evidence | Kind |
|---|---|
| `test_mcp_service.py`, execution/fallback/idempotency/budgets/redaction/untrusted output/timeout | **Mocked execution**: fake provider CLIs (`tests/fakes/fake_cli.py`), mocked clock, no quota |
| `test_mcp_protocol.py` | **Protocol integration**: official SDK client against the server in-memory and as a real stdio subprocess started from an unrelated working directory; providers are still fake |
| `test_mcp_security.py` | Path/junction/UNC handling on real Windows file systems (junctions created with `mklink /J`), operator CLI gating, static source checks |
| Verification run (below) | Real server, real config and registry, **real read-only provider commands** (`claude auth status`, `agent status`, `agy usage`, model listings), scratch state; **no inference** |
| **Live provider inference** | **None was performed in Phase 4D** |

## Integration verification sequence

| Step | Outcome |
|---|---|
| A. Start server with isolated runtime | `python scripts\orchestrator_mcp.py` from the isolated interpreter, cwd = temp dir |
| B. Connect with official client | Connected, `ai-orchestrator 4d.1` |
| C. Tools/schemas | 8 tools; strict schemas (unknown fields rejected, enums from the Phase 4B schema, `dry_run` default true) |
| D. Status and quota | All three providers `ok`; Cursor/Antigravity/Claude billing verdict `subscription`; 7 of 9 Cursor and 3 of 4 Antigravity registry models eligible (`auto` and disabled models excluded); quota **unknown** until a read-only refresh, then Antigravity `available`, fresh, 99.61% (five-hour window) via `agy usage`. Operator actions listed: overage protection unconfirmed, no active execution session |
| E. Route realistic backend analysis | Without quota evidence: `NO_ELIGIBLE_PROVIDER` (fail closed). After the read-only refresh: `DELEGATE` to `antigravity/gemini-4-hydrogen-medium`, effort medium, group `antigravity_gemini`, `inference_invoked: false` |
| F. Dry-run delegation | `DELEGATE`, `inference_invoked: false`, `budget_consumed: false`, billing `subscription`, `live_authorization.authorized: false` |
| G. Unauthorized live blocked | `no_execution_session`; nothing reserved or executed |
| H. Operator-authorized analysis against a fake provider | Automated (service + protocol tests): succeeds, provider-bound, untrusted-output framing, attempts consumed/refunded |
| I. Status, telemetry, idempotency | Automated: task status `SUCCESS`, usage counts 1 call, duplicate request returns `idempotent_replay` with one inference call; disconnect mid-run settles and never replays |
| J. Local registration (operator approved) | `claude mcp add --scope local --transport stdio ai-orchestrator -- <venv python> <launcher>` via `scripts\register-mcp.ps1 -Apply`. Backup: `C:\Users\hp\.claude.json.bak-20261209-232155`. A diff of the config shows exactly three keys added under this project's `mcpServers`; nothing else changed |
| K. Claude Code discovers the server | `claude mcp list/get`: `ai-orchestrator ... ✔ Connected` (Claude Code started it and completed the MCP handshake). **Not done here:** viewing the eight tools in `/mcp` or calling one from Claude Code: the running session must be restarted to load a new server, and I did not run `claude -p` (it would consume Claude quota). Tool discovery itself was proven with the official SDK client |

## Registered tools

`orchestrator_status`, `list_models`, `get_quota`, `route_task`, `delegate_task`, `get_task_status`,
`get_usage_summary`, `cancel_task` (unsupported, returns a structured explanation). Operator-only operations
(quota overrides, overage confirmation, circuit reset, policy/eligibility/billing changes, authorization, shell,
credentials) are not exposed; tests assert this on the tool list, the service class and the source.

## Security model as implemented

- **Authorization is operator state**, written only by `python -m orchestrator mcp-auth`; `allow-workspace` and `grant`
  need an interactive terminal and a typed word. A session binds workspace, providers (`cursor`/`antigravity` only),
  optional task ids, `analysis` mode, max attempts (≤ 4) and expiry (≤ 120 min).
- `delegate_task` is dry-run by default. Live needs: session, unexpired routing decision for the *identical* task spec,
  unused task id, unique request id, then the unchanged Phase 4C coordinator re-checks quota, fresh billing verdict,
  circuits, budgets, single worker, analysis-only arguments and bounded fallback. `approved` is hard-wired false; the
  caller cannot choose model, provider, prompt or permissions.
- Preserved: Claude headless disabled, no paid fallback, Cursor Auto blocked, quota-group restrictions and latched
  exhaustion, single worker, no edit mode.
- Workspaces are canonicalized (junctions/symlinks followed, UNC/device/ADS/traversal/relative/missing/root rejected,
  case-insensitive, component-wise containment) before the allowlist check; `relevant_files` cannot escape via links.
- Responses are redacted and size-bounded with explicit truncation; worker output is framed `untrusted_worker_output` and
  never persisted; safety fields are never truncated.

## Files

**New (26):** `orchestrator/mcp_server/{__init__,__main__,server,tools,schemas,service,authorization,workspace,store,settings,response_formatter}.py`,
`orchestrator/cli_mcp.py`, `config/mcp.json`, `requirements-mcp.txt`,
`scripts/{orchestrator_mcp.py,setup-mcp-env.ps1,register-mcp.ps1,install-skill.ps1,mcp_canary.py}`,
`skills/orchestrate/SKILL.md`, `docs/MCP_INTEGRATION.md`, `PHASE4D_IMPLEMENTATION_REPORT.md`,
`tests/{mcp_fixtures,test_mcp_service,test_mcp_security,test_mcp_protocol}.py`.

**Modified (6):** `orchestrator/coordinator.py` (additive `allowed_providers` / `max_attempts` that can only narrow behaviour;
defaults unchanged), `orchestrator/cli.py` (registers `mcp-auth`), `tests/fakes/fake_cli.py` (+3 scenarios: `inject`,
`long_text`, `slow`), `README.md`, `docs/ARCHITECTURE.md`, `.gitignore` (`.venv-mcp/`, `config/mcp.local.json`).

Not committed: the working tree is uncommitted for your review. `.venv-mcp/` and `runtime/` are git-ignored. Side effects
outside the repo: the Claude config backup and the local-scope entry above. `runtime/mcp.db` (empty tables) was created by
the operator CLI check.

## Limitations

1. **`cancel_task` is unsupported.** The execution engine runs an attempt as a blocking child process with no handle shared
   with the MCP layer; a race-free cancel (tree kill, task state, reservation release) could not be guaranteed. Timeouts
   are bounded and tree-killed (tested). Disconnect/cancel of the *request* lets the attempt finish and records it.
2. If the server process itself is killed mid-attempt the provider child is not job-object-bound and runs to its own
   timeout; the task becomes `INTERRUPTED`/ambiguous and is never replayed (tested via dead-owner and stale-claim cases;
   a real mid-attempt kill of the server was not exercised).
3. Authorization is a speed-bump against an automated shell, not a cryptographic boundary; anything running as your OS user
   can edit `runtime/mcp.db`. Add deny rules for `mcp-auth` (below).
4. Provider ask/plan modes and the post-run fingerprint are defense-in-depth, **not a sandbox**.
5. Worker output is not retained: a lost response cannot be re-fetched, and the same `task_id` cannot be re-delegated.
6. `route_task` does not run billing/budget checks (they run at dry-run/execute); `DELEGATE` is a recommendation.
7. The protocol version Claude Code negotiated and its in-session tool list were not observed (see K).
8. MCP SDK 2.x is new; it is pinned. Re-run `tests.test_mcp_protocol` before upgrading.
9. Each call rebuilds runtime services and `orchestrator_status`/dry-run run provider status commands, so those calls take
   seconds, by design (no stale billing/quota state).
10. A few revalidation tests assert outcomes ("no inference happened") rather than exact blocker codes where the Phase 4C
    planner chooses among several rejection reasons.

## Outstanding operator actions

1. **Restart Claude Code** in the project and run `/mcp` to confirm the eight tools appear (step K, in-session).
2. Add Claude Code deny rules for `mcp-auth` and keep `delegate_task` on "ask"; allow only read-only tools if desired
   (registration grants no permissions).
3. `python -m orchestrator mcp-auth allow-workspace <repo>` for each repo you want served; `mcp-auth grant ...` only when
   live analysis is wanted; `mcp-auth revoke` afterwards.
4. Record quota evidence the harness cannot fetch (`quota set` for Cursor) and decide on `quota confirm-overage` per provider
   (status lists both as unconfirmed).
5. Optional: `scripts\install-skill.ps1 -Apply` for the `orchestrate` skill; `register-mcp.ps1 -Apply -Scope user` for all projects.
6. Optional canary (prepared, **not run**): `scripts\mcp_canary.py prepare | dry | live --i-approve-quota-use`.
7. Rollback if desired: `.\scripts\register-mcp.ps1 -Apply -Unregister -Scope local`, or restore
   `C:\Users\hp\.claude.json.bak-20261209-232155`.
8. Review and commit the working tree when satisfied.
