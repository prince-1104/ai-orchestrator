# Phase 4E Implementation Report — Controlled Multi-Agent Software Engineering Execution

## Result
Implemented and tested with fake provider CLIs. **Writing agents are NOT enabled** (`live_write_enabled=false`), no canary was
run, no live inference occurred, no commit was made, and no global Claude configuration was modified.

## Test results (actual, `.venv-mcp`, Python 3.10)
Full suite: **465 tests, OK** (baseline 346 + 119 new). New files: `test_eng_core` (37), `test_eng_scenarios` (41, scenarios A–J
plus boundary/stale-base/dirty-checkout/validation), `test_eng_auth` (32: write authorization, capabilities, billing,
verification limits, operator boundary), `test_eng_worktree_lifecycle` (8), `test_eng_smoke` (1). One existing assertion changed:
`test_mcp_protocol` tool count 8 -> 13.

## What each evidence type covers
- **Mocked execution:** all worker runs (fake CLI scenarios `w_*`) — real Git worktrees and real process/Job Object termination,
  fake provider behaviour.
- **Real CLI discovery:** capability derivation uses recorded copies of the real `--help` output (from earlier phases); write
  flags were not exercised against the real CLIs.
- **Protocol integration:** in-memory MCP client tests of the 13-tool surface.
- **Live inference / live writing:** none.

## Architecture decisions
- Reused Phase 4B router, 4C quota/budget/circuit/attempt tables and 4D service, authorizer and store; new `orchestrator/engineering/` package, one shared SQLite DB.
- Write authority is a separate operator-only session type; canary sessions (single provider, task, attempt) solve the bootstrap problem without letting the canary self-record.
- Termination must be *confirmed* (Job Object `ActiveProcesses==0`) before reservations are released; otherwise a durable capacity block + `REQUIRES_REVIEW`.
- No retry/fallback/replay once a worker process has started; pre-start fallback uses the existing router.
- Boundary check compares full filesystem snapshots (including ignored files) plus git config/hook and main-checkout fingerprints.
- Integration is a read-only proposal; apply is operator-CLI only, `--no-ff`, no push.
- `validate_args` gained a narrow `allow_flag_values` exemption (only `--mode accept-edits` for Antigravity writes).

## Files
New: `orchestrator/engineering/*` (package), `orchestrator/cli_eng.py`, 5 test files + `tests/eng_fixtures.py`,
`config/verification.example.json`, `docs/MULTI_AGENT_EXECUTION.md`, this report.
Modified: `cli.py`, `cli_mcp.py`, `execution.py`, `providers/{base,cursor,antigravity}.py`, `mcp_server/{__init__,schemas,server,settings,tools}.py`,
`config/mcp.json`, `skills/orchestrate/SKILL.md`, `.gitignore`, `tests/fakes/fake_cli.py`, `tests/test_mcp_protocol.py`.

## MCP surface
13 tools: the original 8 (`cancel_task` now works for engineering tasks only) plus `submit_plan`, `get_plan`, `dispatch_task`,
`inspect_task`, `propose_integration`. Analysis-only clients are unaffected. Tests assert no tool reaches authority/approval functions.

## Provider write capabilities
Cursor and Antigravity: `candidate` (controlled flags exist per help text), `verified: false`, require operator canary.
Claude headless: analysis-only/unavailable.

## Security limitations
- Worktrees are not an OS sandbox; a worker runs with the user's OS permissions. Detection is after the fact.
- Operator authorization is a procedural boundary against same-OS-user processes (TTY gate + deny rules you must add).
- (Phase 4E.1: the 2 MB hashing limit was removed; all files are streaming-hashed.) A worker could in theory alter state outside the worktree and main checkout that is not fingerprinted.
- Overage protection for Cursor/Antigravity is still unconfirmed, so live writing is blocked by design.
- Job Object termination was verified on this Windows host only; the POSIX path is untested here.
- Real provider behaviour with these flags (e.g. whether `--sandbox` restricts writes to the worktree) is unproven.

## Operator actions required
1. Add deny rules for `mcp-auth` and `eng` commands in Claude settings.
2. Confirm overage protection in each vendor console.
3. Create `config/verification.local.json` from the example.
4. Decide on and run the 13-step canary (docs/MULTI_AGENT_EXECUTION.md) — not before.
5. Optionally install the skill at user scope by copying the folder (instructions in the skill).
6. Review the working tree; create a local checkpoint commit when you approve.
