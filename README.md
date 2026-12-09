# ai-orchestrator — Phase 4A + 4B + 4C + 4D

A local, standard-library-only harness that lets **Claude Code** orchestrate
**Cursor Agent CLI** and **Antigravity CLI** using your existing subscriptions,
with no API billing.

* **Phase 4A** is the foundation: discovery, health and billing checks, safe analysis-only
  execution, logging and smoke tests.
* **Phase 4B** adds deterministic, capability-aware **routing recommendations**: task
  classification input, a model capability registry, routing policies and routing CLI
  commands. Routing never executes anything or consumes quota.
* **Phase 4C** adds quota-group-aware routing, operator/live quota snapshots, persistent circuit
  breakers, local execution budgets, a safe bounded **execution coordinator** with a narrowly scoped
  analysis-only fallback, usage summaries and persistent task state. `execute` is a dry-run unless
  `--live`. See [docs/QUOTA_MANAGEMENT.md](docs/QUOTA_MANAGEMENT.md).
* **Phase 4D** exposes the harness as a secure local **MCP server** (stdio, official SDK, isolated
  environment) with eight tools, operator-controlled workspace allowlist and time-limited execution sessions,
  a Claude Code `orchestrate` skill and registration scripts. See [docs/MCP_INTEGRATION.md](docs/MCP_INTEGRATION.md).
* Not included: edit modes (no autonomous file editing), paid API fallback, Claude headless execution
  (still disabled), and MCP task cancellation (unsupported, documented).

- Architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Capability matrix (observed): [docs/CAPABILITY_MATRIX.md](docs/CAPABILITY_MATRIX.md)
- Routing usage (Phase 4B): [docs/ROUTING.md](docs/ROUTING.md)
- Quota, circuit breakers, budgets, fallback (Phase 4C): [docs/QUOTA_MANAGEMENT.md](docs/QUOTA_MANAGEMENT.md)
- MCP server, authorization, registration (Phase 4D): [docs/MCP_INTEGRATION.md](docs/MCP_INTEGRATION.md)
- Implementation reports: [Phase 4A](PHASE4A_IMPLEMENTATION_REPORT.md) · [Phase 4B](PHASE4B_IMPLEMENTATION_REPORT.md) · [Phase 4C](PHASE4C_IMPLEMENTATION_REPORT.md) · [Phase 4D](PHASE4D_IMPLEMENTATION_REPORT.md)

## Windows setup

Requirements: Windows 10/11, **Python 3.10+**, and the three CLIs installed and logged in
with their *subscription* accounts:

```powershell
claude auth status        # expect "authMethod": "claude.ai" and a subscriptionType
agent status              # Cursor: "Logged in as ..."
agy usage                 # Antigravity: shows quota buckets
```

No packages need installing. From PowerShell:

```powershell
cd C:\Users\<you>\ai-orchestrator
python -m orchestrator doctor            # environment, auth and billing-safety checks
python -m orchestrator providers         # versions, resolved executables, flags, capabilities
python -m orchestrator models            # live model lists + drift check vs config
python -m orchestrator usage             # execution-log summary + live quota where supported
python -m orchestrator smoke-test --provider cursor          # dry run: shows argv, sends nothing
python -m orchestrator smoke-test --provider cursor --live   # ONE minimal live run (uses quota)
```

Routing (Phase 4B). These never invoke a model and, by default, start no processes:

```powershell
python -m orchestrator classify "Fix the crash in the orders API"        # keyword suggestion only
python -m orchestrator route --objective "Add pagination to GET /orders" --type backend `
    --complexity moderate --risk medium --workspace C:\path\to\repo     # or: --task task.json
python -m orchestrator explain-route --task task.json --text             # step-by-step explanation
python -m orchestrator routing-policy                                    # effective policies + registry
python -m orchestrator validate-config [--project-config override.json]
```

All commands print JSON (except `explain-route --text`). Exit codes: `0` ok, `1` warning/failure
(routing: `APPROVAL_REQUIRED` / `NO_ELIGIBLE_PROVIDER`), `2` configuration error / invalid task.

### MCP server (Phase 4D)

The harness stays standard-library only; the MCP server needs the official SDK in an **isolated** environment:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-mcp-env.ps1      # creates .venv-mcp (mcp==2.3.0, pinned)
python -m orchestrator mcp-auth allow-workspace C:\path	oepo         # operator-only, interactive
.\scriptsegister-mcp.ps1                                              # dry run; add -Apply to register (local scope)
```

Run the full suite with `.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -t .` (the protocol tests are
skipped on interpreters without the SDK).

### Configuration

The harness reads `config/orchestrator.local.json` (git-ignored) if it exists, otherwise
`config/orchestrator.json`. You can also pass `--config PATH` or set `ORCHESTRATOR_CONFIG`.
Start from [config/orchestrator.example.json](config/orchestrator.example.json):

```powershell
Copy-Item config\orchestrator.example.json config\orchestrator.local.json
```

| Key | Meaning |
|---|---|
| `policy.*` | `subscription_only: true`, `allow_paid_api_fallback: false`, `stop_on_billing_ambiguity: true`. **Enforced.** Any other value makes the config invalid. |
| `execution.max_concurrent_workers` | Must be `1` in Phase 4A. Enforced by config validation and an inter-process lock. |
| `execution.allowed_execution_modes` | Only `["analysis"]` is accepted. |
| `execution.default_effort` | Passed only to CLIs that expose `--effort` with that value. |
| `execution.max_output_bytes` / `max_prompt_chars` | Output capture cap / prompt length cap. |
| `execution.env_passthrough` | Extra variable names for child processes. Credential and gateway names are rejected. |
| `providers.<p>.enabled` / `timeout_seconds` / `discovery_timeout_seconds` | Per provider. |
| `providers.<p>.verified_models` | Model ids **copied from `python -m orchestrator models`**. A task naming any other model is refused. |
| `providers.<p>.default_model` | `null` = the CLI's own default; otherwise it must be in `verified_models`. |
| `providers.claude_code.headless_execution_enabled` | `false` by default. Keep it that way and use native Claude Code subagents. |
| `routing.registry_path` / `routing.policies_path` | Phase 4B model registry and routing policies (default `config/model_registry.json`, `config/routing_policies.json`). See [docs/ROUTING.md](docs/ROUTING.md). |

Phase 4C (`--format text` gives readable output; `execute` is a dry-run unless `--live`):

```powershell
python -m orchestrator quota import --file examples/cursor_snapshot_2026-12-09.json
python -m orchestrator quota status            # also reads `agy usage --json` (no model invoked)
python -m orchestrator quota set --group cursor_first_party --window monthly --used 54 --reset-date 2026-12-18
python -m orchestrator execute --task task.json          # dry-run: selection, evidence, fallbacks, budgets
python -m orchestrator circuit status ; python -m orchestrator usage summary
```

### Tests

```powershell
python -m unittest discover -s tests -t .
```

244 tests (68 Phase 4A + 65 Phase 4B + 111 Phase 4C). They use a fake provider CLI (`tests/fakes/fake_cli.py`) and the real `--help` texts
captured as fixtures, plus mocked model registries and quota snapshots for routing, so
**no subscription quota is used**.

## Billing safety

What the harness does:

* Every child process gets an **allowlisted** environment. These are always removed:
  `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`,
  `CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY`, `CURSOR_API_KEY`, `CURSOR_API_ENDPOINT`,
  `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_USE_VERTEXAI`, `OPENAI_API_KEY`, AWS keys,
  and any `*_API_KEY`, `*_TOKEN`, `*SECRET*`, `*BASE_URL*` or `*ENDPOINT` variable.
* Before any execution it requires a `subscription` verdict:
  * Claude: `claude auth status` must show `claude.ai` auth with a pro/max/team/enterprise plan
    and no API-key source.
  * Cursor: authenticated, a non-free `subscriptionTier`, and Bedrock mode disabled.
  * Antigravity: the account must report subscription quota buckets, none of them at 0%.
* It refuses `--force`, `--yolo`, `--dangerously-skip-permissions`, `bypassPermissions`,
  `--api-key`, `--endpoint`, `--header`, `--approve-mcps` and `--sandbox disabled`.
* It never reads, copies or modifies stored credentials, and reports only variable *names*.

What **you** must do at the account level, because no local tool can enforce it:

* **Claude:** disable *extra usage* / pay-as-you-go overage in your claude.ai billing settings.
* **Cursor:** set usage-based (on-demand) spending to off / $0 in the Cursor dashboard.
* **Google AI Pro / Antigravity:** do not enable paid overage, AI-credit top-ups or a
  billing-linked API project for the account.

### ⚠ ANTHROPIC_API_KEY in your environment

`doctor` found `ANTHROPIC_API_KEY` set in the environment Claude Code was launched with.
It is not set in the User or Machine scope, so it comes from whatever started the terminal or
session (a Herdr or terminal profile, a launcher script, or a parent process).
While that variable is present, `claude auth status` reports `"authMethod": "api_key"`.
**Claude Code sessions started from that environment may be billed to the API key, not your
Pro plan.** To fix it, remove the variable from the launcher, start a fresh terminal and
confirm the result:

```powershell
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
claude auth status   # must show "authMethod": "claude.ai", "subscriptionType": "pro"
```

## Logs

`logs/usage.jsonl` gets one line per task, refusals included. Each line holds: timestamp,
task id, provider, requested and actual model, mode, status, error category, exit code,
duration, input and output tokens, prompt **length**, output byte count and kind.
Values the provider does not report are written as `"unknown"`.
Prompts, responses, source code and credentials are never written.

## Contributing

Issues and pull requests are welcome. Before opening a PR:

* Run the full test suite: `python -m unittest discover -s tests -t .` (no subscription quota is used).
* Keep the project dependency-free (Python standard library only).
* Do not weaken the billing-safety rules or the fixed routing guarantees (subscription-only,
  confirmed eligibility, no automatic fallback, no autonomous edits, no Claude headless routing).
* Never commit credentials, `config/orchestrator.local.json` or `logs/`.

## License

[MIT](LICENSE)
