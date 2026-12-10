# End-to-end workflow: verification tasks, shared context, memory

## 1. Two real tasks (fixture: `C:\Users\hp\canary-repo-4f5`)

The repo has one real bug: `merge_intervals` replaces the merged end with `end` instead of
`max(previous_end, end)`, so a contained range shrinks it. `python -m unittest discover -s tests` gives
5 tests, 2 failures.

Restart the MCP server first (the launcher starts a fresh Claude Code session), so the current worker
prompts are loaded.

### A. Analysis: both workers return an answer to Claude

```powershell
cd C:\Users\hp\ai-orchestrator
.\scripts\start-autonomous.ps1 -Repo C:\Users\hp\canary-repo-4f5 -Minutes 30 -Providers cursor,antigravity -AnalysisOnly -AnalysisBudget 2
```

Prompt:

    Use the ai-orchestrator MCP tools. Run the same analysis twice, once per provider, each live exactly once.
    task_ids: wf-analysis-agy (preferred_provider antigravity), wf-analysis-cursor (preferred_provider cursor)
    workspace: C:\Users\hp\canary-repo-4f5
    objective: Identify the logic bug in scheduling/intervals.py that makes tests/test_intervals.py fail. Explain the root cause and the minimal fix. Do not modify files.
    task_type: debugging, complexity: simple, risk_level: low, execution_mode: analysis
    relevant_files: scheduling/intervals.py, tests/test_intervals.py
    Route, dry-run, then execute live. Do not retry or solve it yourself first.
    Report per provider: status, failure_kind, whether worker_output has content, provider_notice, tokens, duration.
    Then verify each worker's claim against the source yourself.

Passes when both are SUCCESS with non-empty `worker_output` naming the `max(...)` fix. If Cursor is not
eligible (for example the latched `cursor_other_models` quota group), the routing result says so. That is a
quota finding, not a delivery failure.

### B. Coding: a worker fixes the bug in an isolated worktree

Needs a write session and a verification profile named `unit` that runs
`{python} -m unittest discover -s tests` (see `config/verification.example.json`).

```powershell
.\scripts\start-autonomous.ps1 -Repo C:\Users\hp\canary-repo-4f5 -Minutes 30 -Providers cursor -Budget 1 -Tasks intervals-fix-1 -AllowPaths scheduling/intervals.py -Profiles unit -Corrections 0
```

Prompt:

    Submit the plan in C:\Users\hp\ai-orchestrator\docs\canary_plan.intervals.json with submit_plan, dispatch it live,
    follow it with get_plan until it finishes, then inspect_task the diff and review it yourself.
    Report status, the diff, verification results, tokens and duration. Do not merge.

Passes when the task is COMPLETED, verification shows 5 tests passing, and the diff touches only
`scheduling/intervals.py`.

## 2. Shared project context: `<workspace>/.ai/`

One folder per project, so context never leaks between projects.

| File | Written by | Purpose |
|---|---|---|
| `PROJECT_CONTEXT.md` | Claude (edits it directly) | Stack, Architecture, Requirements, Conventions: a few lines each |
| `DECISIONS.md` | `record_context kind=decision` | Decisions with their reasoning. Append-only, never compacted |
| `HANDOFF.md` | `record_context kind=finding/blocker/next_step` | Verified findings. After 24 entries, all but the newest 8 fold into one-line `Archive` records |
| `TASKS.json` | orchestrator, automatically | Snapshot of the existing SQLite task state and plans (status, attempts, dependencies, criteria). Git-ignored; SQLite remains the source of truth |

```mermaid
flowchart LR
    w1["Worker A<br/>(e.g. Antigravity)"] -- "answer (untrusted)" --> c["Claude<br/>verifies against source"]
    c -- "record_context" --> ai[(".ai/ files")]
    ai -- "selected context<br/>(files + keywords, 2,400 chars)" --> w2["Worker B<br/>(e.g. Cursor)"]
    mem["Claude-Mem<br/>(Claude only)"] -. "search, verify,<br/>record_context" .-> ai
```

What a worker receives, in addition to objective, criteria and relevant files:
- **Project:** Stack and Conventions always; other sections only when they share keywords with the task.
- **Decisions** that touch the task's files or share at least two keywords with it, as one line each.
- **Previous verified findings**, ranked the same way. The best two are sent in full, the rest as one line.

Nothing else is sent: no conversation history, no file contents, no raw worker output. The orchestrator still
never stores worker output; only Claude's verified summaries are written.

## 3. Claude-Mem

Installed on 2026-12-10: v17.3.2, for Claude Code only. `npx claude-mem doctor` passes once Claude Code is
restarted, which puts the hook launcher on PATH. Memories are injected from the second session in a project.

Install command used (non-interactive; the API key is hidden from the installer):

    env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN DO_NOT_TRACK=1 CLAUDE_MEM_ONLINE_OPTIN=false \
      npx -y claude-mem@17.3.2 install --ide claude-code --provider claude --runtime worker
    npx claude-mem telemetry disable

Configuration (`~/.claude-mem/settings.json`):

| Setting | Value | Why |
|---|---|---|
| `CLAUDE_MEM_PROVIDER` / `CLAUDE_MEM_CLAUDE_AUTH_METHOD` | `claude` / `subscription` | observer runs on the Claude Pro subscription; `~/.claude-mem/.env` holds no keys |
| `CLAUDE_MEM_CONTEXT_OBSERVATIONS` | `20` | default 50; smaller session-start injection |
| `CLAUDE_MEM_SKIP_TOOLS` | default list plus `mcp__ai-orchestrator__delegate_task`, `mcp__ai-orchestrator__dispatch_task` | raw, untrusted worker output is never captured (exact, case-insensitive tool-name match). `record_context` (verified facts) is still captured |
| Cloud sync, telemetry | off | nothing leaves the machine |

Native Claude Code auto-memory stays enabled.

**Billing rule (from its source):** with an `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` in the environment,
Claude-Mem bills the API if there is no Claude login, or if Claude Code has approved that key
(`customApiKeyResponses.approved`). Otherwise it uses the subscription. Today the key in the Claude Code
environment is not approved, so the subscription is used. Approving it later would switch Claude-Mem to API
billing. `ANTHROPIC_FALLBACK_API_KEY` (paid quota fallback) is not set.

**Windows notes:**
- The installer finds `bun` on PATH first and runs it with `execFile`. The npm `bun.cmd` shim then fails with
  `spawn EINVAL`. Fix: the real `bun.exe` is copied to `~/.bun/bin`, and the install runs with that directory
  first on PATH. The runtime (`doctor`) works with the normal PATH.
- uv's GitHub download timed out. The pip-installed `uv.exe` is copied to `~/.local/bin`, where Claude-Mem looks.
- These copies do not update with the npm and pip packages. Re-copy them after upgrading Bun or uv.

Rules for this setup:
- Do **not** install it into Cursor or Antigravity, even though it supports them. Their headless runs would be
  captured as memory, and unvetted context would be injected into workers.
- It does not sync anything to the workers. Memories reach them only when Claude verifies them and promotes them
  with `record_context`.

## 4. Demonstration: context survives provider switch and restart

Workspace `C:\Users\hp\canary-repo-4f5`. **All five steps passed live on 2026-12-10** (results below the steps).

1. **Analyze (done):** Antigravity identified the `max(prev_end, end)` bug.
2. **Validate and record:** Claude checks the answer against the source, then:
   `record_context(kind=finding, task_id=wf-analysis-agy-m, summary=..., files=[scheduling/intervals.py, tests/test_intervals.py])`.
   This creates `.ai/` with the templates.
3. **Continue on another provider:** grant a new session (1 attempt), then route and dry-run task
   `wf-continue-cursor` with the same `relevant_files` and the objective "Using the recorded finding, list the
   regression tests that should be added for merge_intervals (edge cases not yet covered). Do not modify files."
   Its `handoff_context.findings` must list `wf-analysis-agy-m/finding`. Then run it live once on Cursor.
4. **Restart:** `/mcp` reconnect (new server process).
5. **Check what survived:** `get_task_status wf-continue-cursor` is still SUCCESS, `.ai/TASKS.json` lists both
   tasks, and a dry run of a third task on the same files still shows the finding in `handoff_context`.

Results (2026-12-10):
- Step 3: the dry run's `handoff_context` listed `wf-analysis-agy-m/finding` (870 chars). Cursor (composer-2.5)
  built on the `max(prev_end, end)` bug, which the objective did not name. SUCCESS, 74 s, 10,996 in / 3,661 out
  tokens. Claude checked its 18 proposed test values against a fixed copy: 17 correct, 1 wrong (`total_booked`
  is 99, not 100). Only the verified 11 tests were recorded as a `next_step`.
- Step 5, after a `/mcp` restart: both tasks still SUCCESS with their attempts, `TASKS.json` listed all four tasks,
  and a new task's dry run received both entries (1,471 chars).

## 5. Engineering skills

Skills run in Claude, the lead. The orchestrate skill stays the single entry point for delegation; other skills
need to know only that bounded questions go to `route_task`/`delegate_task`, writing goes through `submit_plan`,
and verified results go to `record_context`. Install skills at user scope (`~/.claude/skills/` or as plugins).
