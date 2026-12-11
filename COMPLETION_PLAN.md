# Completion plan: tracker

Resume from this file after a restart or compaction. Baseline: `main` = `d7fa5cf`. Work branch: `feat/completion`.
Status labels: **LIVE** (verified with real providers), **FAKE** (tested with fake CLIs only), **BUILT** (implemented,
not exercised), **OPERATOR** (waiting on an operator action), **SKIP** (optional, decided against).

## Status matrix

| Capability | Status | Evidence / note |
|---|---|---|
| Analysis delegation, answer delivery (Cursor, Antigravity) | LIVE | 2026-12-10 canaries, docs/WORKFLOW.md §1 |
| Shared `.ai/` context, provider switch, MCP restart | LIVE | docs/WORKFLOW.md §4 |
| Provider auth, discovery, Antigravity quota refresh | LIVE | `orchestrator_status` all ok; `get_quota refresh` 100% / 99.8% |
| Billing guards (no paid fallback, overage confirmed both) | LIVE + FAKE | status: `paid_api_fallback false`; 65 guard/quota tests pass |
| Routing across task classes | LIVE (dry runs) | matrix below |
| Professional skills, conflict rules | LIVE (installed, listed in session) | inventory below |
| Claude-Mem search | LIVE (FTS5, 0.33 s) | capture: OPERATOR (restart Claude Code) |
| Writing in worktrees, boundary checks, verification, correction | FAKE | OPERATOR batch below |
| Parallel writers (2), dependent task inheritance | LIVE | 2026-12-11 plan booking-1 (Log); preauthorized ai-dev/ merge: check fixed (32de8cf), live rerun pending |
| Cursor Auto | OPERATOR, optional | low value: lacks `reasoning_standard`/`test_design` |
| I Have ADHD skill, OmniRoute | SKIP | no gap they fill (see Decisions) |

## Routing matrix (2026-12-10, `route_task`, canary repo)
| Class | Result |
|---|---|
| trivial (explain a function) | DIRECT_EXECUTION: Claude |
| simple docs / unit tests | antigravity hydrogen-low, effort low (fallback cursor grok-4.5) |
| moderate CRUD / UI component | antigravity hydrogen-medium, effort medium (fallback composer-2.5) |
| simple debugging | NO_ELIGIBLE: Claude does it (acceptable: cheaper than delegating) |
| complex architecture / race debugging | hydrogen-high but APPROVAL_REQUIRED: preferred Sonnet/Codex sit in `cursor_other_models`, latched exhausted on a stale 12-09 snapshot. Fresh `quota set` clears or confirms it |
| critical security review | NO_ELIGIBLE: Claude keeps it (intended) |

No router change: behaviour matches the intended tiers once quota evidence is fresh.

## Skills inventory (`~/.claude/skills`, plus global `~/.claude/CLAUDE.md`)
- orchestrate (repo); Superpowers @22f0b46: writing-plans, test-driven-development, systematic-debugging,
  verification-before-completion, requesting-code-review, receiving-code-review.
- ECC @4adeee6 (skills only): api-design, backend-patterns, postgres-patterns, database-migrations, python-patterns,
  typescript-patterns, deployment-patterns, secure-coding (= ECC security-review, renamed: clashes with built-in).
- ui-ux-pro-max @95b29e8 (skill only, stdlib Python, no network).
- Each third-party SKILL.md starts with a `<!-- local-adaptation -->` note. No hooks added (`settings.json` hooks: []).
- Always-loaded cost: ~4 k chars of descriptions + 390-word global rules (~1.5 k tokens). Disk: 8.4 MB (3.5 MB UI/UX data).

## Decisions
- Superpowers selective copy, no SessionStart hook. Dropped: brainstorming (approval gate), subagent-driven-development,
  executing-plans (depends on it), dispatching-parallel-agents, using-git-worktrees, finishing-a-development-branch.
- ECC skills only (no hooks, agents, daemon). Karpathy principles + hierarchy in global CLAUDE.md.
- Claude-Mem: `CLAUDE_MEM_CHROMA_ENABLED=false`. Measured: Chroma prewarm (uvx: Python 3.13 + onnxruntime + chromadb)
  timed out at 120 s, each search then blocked 45 s; free RAM was 781 MB of 7.8 GB. FTS5 keyword search answers in 0.33 s.
  `inspect_task` added to the skip list (worker diffs never become memory).
- `~/.local/bin` (uv/uvx) appended to the user PATH, as uv's installer would.
- I Have ADHD skipped: output-style rules only, overlap the concise-report rules, ships hooks.
- OmniRoute skipped: routing, quota and fallback already exist; no measured gap.
- `config/` is edit-protected: config changes go to the operator.

## Resource measurements (idle, 2026-12-10)
Claude-Mem worker (bun) 114 MB WS / 327 MB private; orchestrator MCP server ~25 MB; claude-mem MCP shim 16 MB.
Claude Code processes 648 MB total. Worker memory and tokens per run: to measure during Milestone F.

## Blockers and operator actions
1. **API key in the launch environment.** Interactive sessions honour your earlier rejection (Pro login), but plain
   `claude` commands from that environment report `authMethod: api_key`. Use `start-autonomous.ps1` (strips it) and
   remove the key from the terminal/launcher settings. Verify: `claude auth status` → `claude.ai`.
2. **Operator batch for Milestone F** (PowerShell, in `C:\Users\hp\ai-orchestrator`):
   1. Set `"live_write_enabled": true` in `config\mcp.json`, then `/mcp` reconnect in Claude.
   2. Grant two canaries (each asks for confirmation):
      - `.venv-mcp\Scripts\python.exe -m orchestrator mcp-auth grant-write --canary --workspace C:\Users\hp\canary-repo-4f5 --provider cursor --task-id intervals-fix-1.fix-merge --allow-path scheduling/intervals.py --profile canary-unit --minutes 60`
      - `.venv-mcp\Scripts\python.exe -m orchestrator mcp-auth grant-write --canary --workspace C:\Users\hp\canary-repo-4f5 --provider antigravity --task-id readme-1.readme --allow-path README.md --profile canary-unit --minutes 60`
   3. Optional: fresh Cursor usage from cursor.com → `quota set --group cursor_other_models --window monthly --remaining N --reset-date 2026-12-18 --evidence "dashboard <time>"` (and the same for `cursor_first_party`).
   4. `.\scripts\install-skill.ps1 -Apply` (updated orchestrate skill; my run was denied).
3. After both canaries pass: `mcp-auth canary-pass` per provider, then one `start-autonomous.ps1` session for the
   parallel/dependent plan and the benchmark.

## Milestones
- [x] A. Operational readiness (auth, MCP user scope, guard tests 65/65, discovery, quota refresh). Cursor Auto: optional.
- [x] B/C. Skills installed selectively; global hierarchy; inventory verified; no new hooks.
- [~] D. Context/memory: `.ai/` flow LIVE (WORKFLOW §4); Claude-Mem retrieval in the orchestrate skill; capture after restart.
- [x] E. Route matrix recorded; no router change needed.
- [~] F. Real coding: canaries LIVE; parallel + dependent LIVE (booking-1). Open: live rerun of preauthorized integration into `ai-dev/` (check fixed in 32de8cf, see Log).
- [~] G. Idle measurements done; per-run tokens/memory during F.
- [x] H. Benchmark: plan booking-1 4/4 COMPLETED, reviewed, on canary main 7597eb1 (README fix included).
- [x] Everyday quick start: docs/QUICKSTART.md.

## Log
- 2026-12-10: plan approved; inspection done. Skills installed; global rules written; Claude-Mem fixed (PATH, Chroma off);
  route matrix; canary plans fixed (`canary-unit`, moderate) and added (readme, parallel); canary repo `.ai/` committed.
- 2026-12-11: plans `intervals-fix-1` and `readme-1` submitted (base 71d349a, clean). Dry runs: only blockers are
  `no_write_session` + `write_canary_not_passed` (a canary session waives the latter, service.py:353). Waiting on the
  operator batch; on resume, dispatch both live with `wait_seconds`, then inspect diffs.
- 2026-12-11: **Antigravity writing canary LIVE** (`readme-1.readme`, gemini-4-hydrogen-medium, attempt
  readme-1.readme-a1-49d7e5de, commit 75dd788 on `ai/task-readme-1.readme`): README.md only (+31), boundary and
  protected paths compliant, main checkout clean, verification ran. State FAILED only because the fixture's base fails
  2 tests (the known merge_intervals bug, reproduced on 71d349a). Semantic review: both examples verified by running
  them ([(1, 7)], 5); signatures and test command correct. Lesson: every task in a repo with failing tests fails the
  suite, so the parallel plan now starts with `fix` and `overlap`/`duration` depend on it.
  Cursor grant was not recorded (only the antigravity session exists); operator to re-run it.
- 2026-12-11: Cursor write failed at start: `--sandbox enabled` is macOS/Linux only. Fixed (5c4367a, operator chose
  allowlist mode + guard). Operator recorded the Antigravity canary-pass.
- 2026-12-11: **Cursor writing canary LIVE, COMPLETED** (`intervals-fix-2.fix-merge`, composer-2.5, attempt
  intervals-fix-2.fix-merge-a1-1d945476, commit c644ff1): one-line `max(...)` fix, boundary ok, main clean,
  unittest 5/5 passed; Claude checked 10/10 extra edge cases; recorded via record_context.

- 2026-12-11: **Milestone H run** (plan `booking-1`, base 0323694): store || frontend -> api -> readme, all Antigravity
  (hydrogen-medium x3, hydrogen-low for readme; 4 attempts, 0 corrections). All COMPLETED, mechanical verification passed.
  Claude review: store/API/page correct; 23/23 tests; curl smoke test of every route; page renders in headless Edge
  (Chrome extension not connected, so form clicks not exercised). One defect: README curl example sends numeric
  start/end (API answers 400). Preauthorized merge into `ai-dev/booking` refused `path_not_authorized`: autonomy.py:107-112
  diffs from the plan base, so inherited prerequisite files hit the dependent task's protected_paths (my plan protected
  app/bookings.py in api, app/** in readme). Workers' own commits were in bounds. Recorded D-001 + HANDOFF finding.
  Operator: review proposal ip-449865c5623d, fix the README example, then approve-integration/integrate.
- 2026-12-11: **H closed.** README example fixed on `fix/booking-readme` (cd57fb6; README curl run verbatim: 201).
  At the operator's request Claude merged into canary main: `ai-context/booking-1` (8b2a2dd: .ai review + D-001) and
  `fix/booking-readme` (7597eb1: all four task commits + fix). Main: unittest 23/23 OK; smoke test from main
  (GET / 200, create 201, overlap 409, cancel 200). Proposal ip-449865c5623d is superseded: do not integrate it;
  `ai-dev/booking` unused. Open for F: preauthorized integration still unproven; fix the protected-path check
  (autonomy.py:107-112, diff each task from its inherited base) or keep dependent tasks free of protected_paths
  that cover prerequisite files (D-001), then rerun. Per-run tokens/memory (G) not measured in this run.
- 2026-12-11: **Protected-path check fixed** (32de8cf, autonomy.py `integrate`): each task's own diff (worktree start
  after prerequisite merges -> task commit) must fit its allowed/protected paths; the whole branch from the plan base
  must fit the plan's allowed paths and the session's protected paths; a commit not descending from its recorded
  start is refused (`task_start_unknown`). 3 new tests (booking-1 repro failed before the fix); autonomy 22/22;
  full suite 576/577, the 1 failure is test_live_write_flag_ships_disabled from the operator's uncommitted
  `live_write_enabled: true`. booking-1 inputs would now pass (api own: app/server.py, tests/test_server.py;
  readme own: README.md); not rerun live (proposal superseded). Operator: `/mcp` reconnect to load the fix, then
  prove preauthorized integration on the next autonomous plan. D-001 in the canary .ai/ is now only a precaution.

## Next: Milestone H session (also covers parallel + dependent tasks of F)
Operator, once: canary-pass cursor; merge the two reviewed branches into the canary main; start one autonomous session:
`.\scripts\start-autonomous.ps1 -Repo C:\Users\hp\canary-repo-4f5 -Minutes 120 -Providers cursor,antigravity -Budget 6
-Concurrency 2 -Corrections 1 -AllowPaths 'app/**','tests/**','scheduling/**','README.md' -Profiles canary-unit
-DevBranch ai-dev/booking`
In that session (cwd = canary repo) the operator says: "Resume Milestone H from C:\Users\hp\ai-orchestrator\COMPLETION_PLAN.md"
and gives the requirement below. Claude plans it (writing-plans → submit_plan with parallel + dependent subtasks),
dispatches, reviews diffs, corrects at most once, calls propose_integration, records context, and reports.
Requirement: "Add a small booking web app: a JSON HTTP API using only the Python standard library to list, create and
cancel bookings, rejecting invalid times and bookings that conflict with existing ones; a single-page frontend served by
the same server that lists bookings and lets me add and cancel them with clear error messages; automated tests; and a
README section on running it."
Budget: 6 writing attempts incl. corrections; keep the plan to ~4 tasks.
State before H (2026-12-11): canary main = 0323694 (fix + README merged), clean, unittest 5/5 OK.
