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

## 2. Shared context across Claude, Cursor and Antigravity

Each worker call is a fresh, stateless CLI session. Workers do not share history with Claude or with each
other, and they should not. Shared context needs two things, neither of them new code:

| Need | Minimum change | Status |
|---|---|---|
| Project conventions all three read | One committed `AGENTS.md` in the target repo; the repo's `CLAUDE.md` imports it with `@AGENTS.md` | Cursor reads `AGENTS.md`: documented. agy: **unverified**, check with one analysis run that asks it to quote a line from it |
| Task-specific context | Claude puts what the worker needs into `objective` and `acceptance_criteria` (4000 chars), not conversation history | Works today |
| Writers see the same conventions | `AGENTS.md` must be committed: worktrees are created from a commit | Works today if committed |

## 3. Persistent memory (Claude-Mem)

Claude is the only party that persists anything. Workers stay stateless; their results reach memory
through Claude.

- Claude-Mem is a user-scope Claude Code plugin (hooks plus a search MCP server). Nothing in this repo has to
  change for it to load: `start-autonomous.ps1` passes `--settings` with deny rules only, which leaves hooks and
  plugins enabled. **Not installed on this machine; unverified.**
- `delegate_task` results are tool outputs, so Claude-Mem's hooks will capture them, **including untrusted
  `worker_output`**. The orchestrate skill therefore tells Claude to record only conclusions it has verified.
  This is guidance, not enforcement.
- Recalled memory goes to workers the same way as other context: Claude adds relevant facts to the
  objective. No orchestrator change.
- Install it yourself (user scope), then run task A and check that a later session can recall the verified
  root cause.

## 4. Engineering skills

Skills run in Claude, the lead. They shape planning, debugging, TDD and review, and they decide what to
delegate. The orchestrate skill stays the single entry point for delegation. Other skills only need to know
that a bounded read-only question can go to `route_task`/`delegate_task`, and that writing goes through
`submit_plan`. Install skills at user scope (`~/.claude/skills/` or as plugins). No repo change needed.
