# Phase 4A Implementation Report

Date: 2026-12-09 · Host: Windows 11 (10.0.26300), Python 3.10.0, Node 22.20.0
Scope: Phase 4A only. This phase does not do routing, MCP registration, OmniRoute, edit modes or paid fallback.

## 1. Outcome

| Area | Status | Evidence |
|---|---|---|
| Provider adapters (common interface + 3 adapters) | Done | `orchestrator/providers/` |
| Discovery from installed CLIs | Done, verified live | `python -m orchestrator providers` (exit 0) |
| Execution engine | Done | 68 automated tests; 2 live runs |
| Billing protection | Done, **one finding requires your action** (§4) | `doctor`; tests |
| JSON configuration | Done; policy enforced | `config/`; `ConfigPolicyTests` |
| JSONL usage logging | Done | `logs/usage.jsonl` (2 live entries) |
| Automated tests | **68/68 pass** in ~30 s, no quota used | `python -m unittest discover -s tests -t .` |
| CLI (doctor, providers, models, usage, smoke-test) | Done, all run against real CLIs | below |
| Live smoke test, Cursor | **PASS** | §3 |
| Live smoke test, Antigravity | **PASS** | §3 |
| Live execution, Claude headless | **Not run** (disabled by policy) | dry run only |

## 2. Verification results

### Discovery and health (real CLIs, no model quota consumed)

* `providers`: all three installed. The harness resolved each to a launcher that avoids `cmd.exe`:
  * Claude: native `claude.exe` (2.1.337).
  * Cursor: `node.exe index.js` (2026.12.04-3564be9).
  * Antigravity: native `agy.exe` (1.5.27).
* `doctor` (exit 1, `overall: warning`):
  * Claude: `claude.ai` auth, plan `pro`. Verdict `subscription` with the sanitised env.
  * Cursor: authenticated, tier `Pro`, Bedrock disabled. Verdict `subscription`.
  * Antigravity: quota buckets reported. Verdict `subscription`.
  * The warning comes from `ANTHROPIC_API_KEY` in the parent environment (§4).
* `models` (exit 0):
  * Cursor: 350 ids.
  * Antigravity: 4 ids.
  * Claude: no listing command, so reported as `cannot verify`.
  * All configured `verified_models` are offered by their CLI (no drift).
* `usage`: Antigravity live quota is available (weekly and 5-hour buckets). Cursor and Claude report `unknown`.

### Automated tests (68, all passing)

| Requirement | Tests |
|---|---|
| Provider discovery | `test_discovery.py` covers help parsing against real captured help, adapter discovery, a missing executable, model and usage parsing, and Windows shim unwrapping |
| Invalid model selection | not in config; configured but not offered live; rejected by the provider |
| Successful execution | Cursor and Antigravity, with argv assertions (ask/plan mode, no bypass flags); Claude via stdin when explicitly enabled |
| Authentication failure | refused before execution (unauthenticated); provider error output |
| Quota exhaustion | provider error output; JSON status; preflight refusal when a bucket is at 0% |
| Malformed provider output | non-JSON, oversized or truncated JSON |
| Timeout and process cleanup | 4 s timeout; the child **and grandchild** PIDs are verified dead afterwards |
| Credential redaction | key, JWT, bearer and email patterns; env-value scrubbing; logs and results contain no key, email, prompt or response |
| Unsafe argument rejection | forbidden flags and values, NUL, cmd metacharacters, leading-dash prompts, oversize prompts, disallowed modes |
| Billing | allowlisted child env (child process verified not to receive keys); Claude API-key auth refused; Cursor Bedrock or free tier refused; headless Claude refused by default |
| Config policy | paid fallback, workers above 1, edit modes and credential passthrough all rejected |
| CLI | all five commands; dry run spends nothing; a repeat live smoke test is refused |

## 3. Live smoke tests (exactly one per external provider)

Each run happened in a fresh `%TEMP%\orch-ws-*` directory holding a random nonce in
`sample.txt`. The prompt asked the agent to read the file and return the word.
Passing required a `success` status, the nonce echoed back, and an **unchanged
workspace fingerprint**. Both workspaces were deleted afterwards.

| | Cursor | Antigravity |
|---|---|---|
| Task id | `task-20261209T194638-84d05d34c563` | `task-20261209T194728-c3e59b4ba61e` |
| Command | `node index.js --print --output-format json --mode ask --workspace <tmp> --trust <prompt>` | `agy --output-format json --mode plan --print-timeout 290s --effort medium --print <prompt>` |
| Exit / status | 0 / success | 0 / success |
| Duration | 37.2 s | 17.2 s |
| Tokens (reported by CLI) | 10 177 in / 111 out | 13 488 in / 344 out |
| Actual model | not reported → `unknown` | not reported → `unknown` |
| Nonce echoed | yes | yes |
| Workspace modified | no | no |
| Result | **PASS** | **PASS** |

Antigravity's 5-hour quota fell from 99.77% to 99.61% during the session. A separate,
already-running `agy` process (PID 22712, not started by the harness) may also have used
quota, so not all of the drop is necessarily from the smoke test. No orphaned processes remained.

## 4. Findings, blockers and required actions

1. **BLOCKER (billing): `ANTHROPIC_API_KEY` is present in the Claude Code launch environment.**
   * Scope: Process only, not User or Machine, so it is inherited from the launcher (Herdr, terminal profile or a parent process).
   * Value: never printed; it is 106 characters long.
   * Effect: with the variable present, `claude auth status` reports `authMethod: api_key, apiKeySource: ANTHROPIC_API_KEY`. With it removed, the same command reports `claude.ai` / `pro`.
   * Risk: Claude Code sessions launched from that environment, **including the orchestrator session**, may be billed to the API key instead of the Pro subscription.
   * What the harness does: it strips the variable from every child, but it cannot fix the parent session.
   * Action: remove the variable from the launcher and confirm with `claude auth status` (see README).
2. **Account-level overage settings** cannot be verified or changed locally. Disable
   Claude extra usage, Cursor usage-based spending and any Google overage or credit top-ups
   yourself.
3. `agy --mode <invalid>` only warns and then starts an interactive session. The harness never forwards
   modes from callers and validates them against the parsed `--help` choices.
4. `agent bedrock status` did not exit in an interactive PowerShell. In the harness it is bounded at 15 s.

## 5. Limitations

* **Claude headless execution was not tested live.** Its argument construction (plan mode, read-only tools, prompt via stdin) is covered by mocked tests only. It stays disabled until finding #1 is fixed and you explicitly enable it.
* **Claude** has no model-listing command, so `verified_models` is empty and only the CLI default is used. The aliases in `--help` are reported but not validated.
* **Quota and usage are unknown for Cursor and Claude**, which have no non-interactive usage command. Only Antigravity exposes quota.
* **Actual model is unknown for Cursor and Antigravity**: neither JSON output contained a model field. Token counts were reported by both.
* **Read-only enforcement depends on the providers' own modes.** Cursor `ask` and Antigravity `plan` are documented or listed as read-only/planning. The harness confirms after each run that the workspace fingerprint did not change, but it cannot sandbox the CLIs.
* **Cursor resolution mirrors `cursor-agent.ps1`** (newest `versions\*` directory). The shim's "promote staged update" step is skipped, so run `agent` once interactively after an update.
* **Process-tree cleanup on Windows uses `taskkill /T /F`.** A process that detaches from the tree could survive. A Job Object would be stricter (future work).
* **Unknown `.cmd` shims** run through `cmd.exe` and only accept a strict character allowlist, so arbitrary prompts are refused there by design.
* **There is no `run` or delegate CLI command yet.** Delegation is available as the Python API `ProviderAdapter.execute(TaskRequest)`. Exposing it to Claude Code is Phase 4B work.

## 6. Restrictions honoured

These were left untouched: existing repositories, global Claude settings (read only, to look
for conflicts), MCP servers, Claude skills and plugins, OmniRoute, and account credentials.
Phase 4A adds no routing, no paid fallback and no third-party dependencies. The work has not
been committed to git.

## 7. Files created

```
.gitignore
README.md
PHASE4A_IMPLEMENTATION_REPORT.md
docs/ARCHITECTURE.md
docs/CAPABILITY_MATRIX.md
config/orchestrator.example.json
config/orchestrator.json
orchestrator/__init__.py, __main__.py, cli.py, config.py, billing.py, redaction.py,
             resolve.py, execution.py, logstore.py, workspace.py, smoke.py, errors.py
orchestrator/providers/__init__.py, base.py, claude_code.py, cursor.py, antigravity.py
tests/__init__.py, helpers.py, test_discovery.py, test_execution.py, test_security.py, test_cli.py
tests/fakes/__init__.py, fake_cli.py, help_claude.txt, help_cursor.txt, help_agy.txt
```

Runtime files (git-ignored): `logs/usage.jsonl` and `logs/.execution.lock`.
