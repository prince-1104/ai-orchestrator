# ai-orchestrator

**Let Claude Code hand work to Cursor and Antigravity, using the subscriptions you already pay for.
No API bills.**

A local harness: Python standard library, SQLite, and an MCP server. Nothing is hosted.

## The problem

```mermaid
flowchart LR
    you(["You"]) --> a["Claude Code<br/>does all the work itself"]
    a --> x["One quota runs out"]
    you -.-> b["Cursor subscription<br/>sits idle"]
    you -.-> c["Antigravity subscription<br/>sits idle"]
```

| Without it | With it |
|---|---|
| One tool burns through its quota while the others sit unused | Work is spread across the subscriptions you own |
| You choose the model and check the quota by hand, every time | Models are discovered and chosen for you |
| One provider fails and the task stops | The task moves to another provider you authorized |
| An API key left in your shell can silently start billing | Paid API fallback does not exist |
| Parallel agents overwrite each other's files | Each writer gets its own Git worktree |

## What it does

```mermaid
flowchart LR
    you(["You<br/>authorize a session once"]) --> claude["Claude Code<br/>plans and reviews"]
    claude -- "MCP tools" --> orch{{"ai-orchestrator<br/>routes, limits, verifies"}}
    orch --> cursor["Cursor Agent CLI"]
    orch --> agy["Antigravity CLI"]
    cursor --> orch
    agy --> orch
    orch --> claude
```

Claude Code stays in charge. Cursor and Antigravity are workers, and their output is treated as
untrusted data.

## How a task finds a model

Every candidate has to pass every gate. Failing one means "try the next model", never "pay instead".

```mermaid
flowchart TD
    task(["Task"]) --> g1{"Provider authorized<br/>for this session?"}
    g1 --> g2{"Subscription login and<br/>overage rules OK?"}
    g2 --> g3{"Model listed, eligible<br/>and capable enough?"}
    g3 --> g4{"Quota left, or unknown<br/>within a small budget?"}
    g4 --> g5{"Provider healthy and<br/>under local limits?"}
    g5 -- "all yes" --> run(["Run on the cheapest suitable model"])
    g5 -- "none pass" --> stop(["Stop and tell you why"])
```

## When something goes wrong

| What happened | What the orchestrator does |
|---|---|
| Temporary rate limit | Waits (up to 1 hour), uses another provider meanwhile |
| Quota used up | Blocks every model sharing that quota until there is new evidence |
| Login expired | Closes the provider, reopens it after the login verifies again |
| Network errors | Short cooldown, then one test request |
| Billing unclear | Refuses to run |
| A writing task was interrupted | Never replayed automatically; left for you to review |

A passed renewal date alone never restores an exhausted quota.

## Parallel coding (off by default)

```mermaid
flowchart LR
    plan["Plan"] --> a["Worker 1<br/>own worktree"]
    plan --> b["Worker 2<br/>own worktree"]
    a --> check["Boundary check<br/>and tests"]
    b --> check
    check --> branch["ai-dev/ branch"]
    branch --> you(["You review and merge"])
```

Nothing is merged into `main`, pushed or deployed. Writing agents stay disabled until you run a
canary and enable them: see [docs/MULTI_AGENT_EXECUTION.md](docs/MULTI_AGENT_EXECUTION.md).
Worktrees isolate Git, not your machine; they are not a security sandbox.

## Current status

| Feature | Status |
|---|---|
| Read-only analysis on Cursor and Antigravity | Available; answers verified live on both (2026-12-10) |
| Shared project context (`.ai/`, `record_context`) | Available; provider switch and restart verified live (2026-12-10, [docs/WORKFLOW.md](docs/WORKFLOW.md)) |
| Claude-Mem | Installed for Claude Code (v17.3.2, subscription billing, keyword search; vector search off to save RAM); notes in [docs/WORKFLOW.md](docs/WORKFLOW.md) |
| Engineering skills | Selected Superpowers, ECC and UI/UX Pro Max skills plus global rules, without hooks; see [COMPLETION_PLAN.md](COMPLETION_PLAN.md) |
| Model discovery, quota refresh, automatic switching | Available; tested with fake CLIs, discovery also with real ones |
| Remaining quota | Automatic for Antigravity. Cursor has no command for it, so it is your snapshot or "unknown" |
| Cursor Auto | Blocked until its `plan_routing` entry is added to `config/model_registry.json` |
| Writing code in worktrees | Built, disabled by default, not yet run against a real provider |
| Claude headless workers, paid API fallback | Not available, on purpose |

## Quick start (Windows)

Already set up? The everyday procedure (one command, then type your requirement) is in [docs/QUICKSTART.md](docs/QUICKSTART.md).

You need Windows 10/11, Python 3.10+, Git, and the CLIs logged in with **subscription** accounts.

```powershell
claude auth status    # expect "authMethod": "claude.ai"
agent status          # Cursor
agy usage             # Antigravity
```

**1. Check your setup** (no packages to install, no quota used)

```powershell
git clone https://github.com/prince-1104/ai-orchestrator.git
cd ai-orchestrator
python -m orchestrator doctor
python -m orchestrator models
```

**2. Connect it to Claude Code**

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-mcp-env.ps1   # isolated environment for the MCP SDK
.\scripts\register-mcp.ps1                                           # preview; add -Apply
.\scripts\install-skill.ps1                                          # preview; add -Apply
python -m orchestrator mcp-auth allow-workspace C:\path\to\repo
```

**3. Run an authorized session**

```powershell
.\scripts\start-autonomous.ps1 -Repo C:\path\to\repo -Minutes 60 -Providers cursor,antigravity -AnalysisOnly -AnalysisBudget 4
```

The script checks that Claude is on a subscription login, asks you to confirm once, and revokes the
session when Claude exits. Without a session, delegation is a dry run.

## Billing safety

The harness:

* removes API keys, tokens and endpoint overrides from every worker's environment;
* requires a subscription login before running anything;
* refuses flags such as `--force`, `--yolo` and `--dangerously-skip-permissions`;
* never reads or copies stored credentials.

**You** must switch off paid overage in each account, because no local tool can:

| Account | Turn off |
|---|---|
| Claude | Extra usage / pay-as-you-go |
| Cursor | On-demand (usage-based) spending |
| Google AI Pro / Antigravity | Paid overage, credit top-ups, linked API billing |

If `ANTHROPIC_API_KEY` is set in a terminal, Claude Code started there may bill that key.
`start-autonomous.ps1` guards against this; other ways of starting `claude` do not.

## Everyday commands

```powershell
python -m orchestrator quota status                  # what is left
python -m orchestrator route --task task.json        # who would get this task
python -m orchestrator execute --task task.json      # dry run; --live to run
python -m orchestrator circuit status                # what is blocked, and why
python -m orchestrator usage summary
```

Settings live in `config/orchestrator.json`; put personal overrides in the git-ignored
`config/orchestrator.local.json`.

## Learn more

| Topic | Document |
|---|---|
| How the pieces fit | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Autonomous sessions | [docs/AUTONOMOUS_MODE.md](docs/AUTONOMOUS_MODE.md) |
| MCP server and authorization | [docs/MCP_INTEGRATION.md](docs/MCP_INTEGRATION.md) |
| Model routing | [docs/ROUTING.md](docs/ROUTING.md) |
| Quota, limits and fallback | [docs/QUOTA_MANAGEMENT.md](docs/QUOTA_MANAGEMENT.md) |
| Parallel coding | [docs/MULTI_AGENT_EXECUTION.md](docs/MULTI_AGENT_EXECUTION.md) |
| What each CLI can do | [docs/CAPABILITY_MATRIX.md](docs/CAPABILITY_MATRIX.md) |

## Contributing

Issues and pull requests are welcome.

* Run the tests: `.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -t .`
  (fake provider CLIs, no quota used).
* Keep the core dependency-free.
* Do not weaken the billing or authorization rules.
* Never commit credentials, local config or logs.

## License

[MIT](LICENSE)
