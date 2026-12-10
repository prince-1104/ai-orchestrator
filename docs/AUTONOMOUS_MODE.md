# Autonomous developer mode (Phase 4F)

You authorize a **session** once. Inside it Claude plans, routes, delegates, verifies, corrects and integrates without
asking again. Anything outside it is refused by the server and reported, not escalated.

## What a session does

| Step | Behaviour |
|---|---|
| Routing, delegation, scheduling | Claude calls the MCP tools (skill `orchestrate`); no permission prompts |
| Quota and providers | Live quota is refreshed where the CLI supports it (Antigravity). Cursor quota is your manual snapshot. An ineligible provider is skipped **before** a worker starts, never after |
| Concurrency | Up to 2 writers with disjoint paths; only after a recorded canary per provider |
| Test failures | At most 1 correction: same worker model, same worktree, plain test failure only. Costs one attempt. Editing pre-existing tests sends the task to review |
| Integration | With `-DevBranch ai-dev/...`: verified plans are merged by `propose_integration`, the merged tree is re-verified, checkouts are untouched |
| Expiry / revocation | No new attempt; a running writer is killed (checked about every 5 s) and left in review. Analysis attempts are time-limited to the session |
| Budget | Writing attempts (max 6), analysis attempts (max 4), 6 calls/provider/hour, 20/day, 2 attempts and 600 s per task |

Never: merge into any branch that is not `ai-dev/...`, push, deploy, use paid API fallback.

## One-time setup (run these yourself)

```powershell
cd C:\Users\hp\ai-orchestrator
$P = ".\.venv-mcp\Scripts\python.exe"

# 1. Claude Code permissions: dry run, then apply (backs up the file). Restart Claude Code, check /permissions.
& $P scripts\apply_claude_settings.py
& $P scripts\apply_claude_settings.py --apply

# 2. Make the MCP server and skill available in every repository you will work in
.\scripts\register-mcp.ps1 -Apply -Scope user
.\scripts\install-skill.ps1 -Apply

# 3. Per repository
& $P -m orchestrator mcp-auth allow-workspace C:\path\to\repo
& $P -m orchestrator quota confirm-overage --provider cursor --evidence "<what you checked in the console>"
```

`disableBypassPermissionsMode` is only documented as binding in **managed** settings. To make it unoverridable, also put
`{"permissions":{"disableBypassPermissionsMode":"disable"}}` in `C:\Program Files\ClaudeCode\managed-settings.json`
(administrator).

## Starting a session

Before the canaries pass, analysis only:

```powershell
.\scripts\start-autonomous.ps1 -Repo C:\path\to\repo -Minutes 60 -Providers cursor,antigravity -AnalysisOnly -AnalysisBudget 4
```

After they pass ([MULTI_AGENT_EXECUTION.md](MULTI_AGENT_EXECUTION.md), "Operator canary"; then set
`engineering.live_write_enabled: true` in `config\mcp.json` yourself):

```powershell
.\scripts\start-autonomous.ps1 -Repo C:\path\to\repo -Minutes 90 -Providers cursor,antigravity -Tasks feat-login `
  -Budget 6 -AnalysisBudget 2 -AllowPaths 'src/**','tests/**' -Profiles app-unit -Concurrency 2 `
  -DevBranch ai-dev/login
```

`-Tasks` are plan ids (omit for any plan). `-Profiles` must exist in `config\verification.local.json`. The launcher asks
for one typed confirmation, starts Claude with `--permission-mode auto` and `config\claude-autonomous-session.json`
(which denies `git push`), and revokes the session when Claude exits. If the window is killed, revoke by hand:
`mcp-auth revoke; mcp-auth revoke-write` (otherwise it lapses at expiry).

## Limits to know

* Deny rules are friction, not a sandbox. Worktrees are not an OS sandbox either; workers and verification run as you.
* Dev-branch integration happens **without semantic review**. Review `ai-dev/...` before merging it yourself.
* A session is bound to one base commit. Later plans in it do not see work already merged into the dev branch; merge
  that branch yourself and start a new session to build on it.
* A conflicting or jointly failing plan is not merged; it stays as task branches for you.

## Claude subscription guard

`start-autonomous.ps1` removes API billing override variables from its own process, then requires
`claude auth status` to report a claude.ai subscription login. Otherwise it stops before granting a
session. Your user and machine variables are not changed. The guard does not cover `claude` started
any other way.
