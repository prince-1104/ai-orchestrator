# Multi-agent software engineering execution (Phase 4E)

Lets Claude Code delegate implementation work to Cursor and Antigravity inside isolated Git worktrees, under
operator-controlled write authorization. **Writing agents are disabled by default** (`engineering.live_write_enabled=false`)
and stay disabled until the operator runs the canary below. Nothing in this phase was exercised against a real provider
for writing; all execution tests use fake CLIs.

## Flow
`submit_plan` -> `dispatch_task` (dry run, then live) -> worker runs in `ai/task-<id>` worktree -> boundary check ->
commit -> mechanical verification -> `COMPLETED` -> `propose_integration` -> operator `eng approve-integration` / `eng integrate`.

## Task states
PENDING, BLOCKED, READY, RUNNING, VERIFYING, COMPLETED, FAILED, CANCELLED, REQUIRES_REVIEW. Transitions are validated and
compare-and-set; terminal states have no exits; `REQUIRES_REVIEW` leads only to CANCELLED/FAILED by operator action.
Interrupted, timed-out or ambiguous writes are never replayed or retried on another provider.

## Components (`orchestrator/engineering/`)
| Module | Role |
|---|---|
| `tasks.py` | Subtask spec, state machine, SQLite store (`eng_*` tables in the Phase 4D database) |
| `worktree.py`, `gitutil.py` | Worktrees outside the app tree, hook-free git, snapshots, merge simulation |
| `boundary.py`, `paths.py` | Ownership, protected paths, link/binary/nested-repo/ignored-file detection |
| `scheduler.py` | DAG validation, topological order, ready set, failure/cancel propagation, restart recovery |
| `lifecycle.py` | Job Objects (Windows), tracked handles, cancel/timeout/orphan termination confirmation |
| `writeauth.py` | Operator-only write sessions, canary evidence, attempt/hour budgets |
| `verify.py` | Operator-approved verification profiles |
| `executor.py`, `service.py`, `integration.py` | Attempt runner, MCP-facing service, integration proposals |

## File integrity
Every regular file in the worktree is hashed with streaming SHA-256 (1 MiB chunks, bounded memory, no size limit) before and
after the worker runs. Unreadable files/directories, files that change while being hashed (retried twice), and unexpected
file types make the snapshot *incomplete*, which the boundary check reports as `snapshot_incomplete` -> `REQUIRES_REVIEW`.
Symlinks and junctions are recorded, never followed.

## Authorization model
Write sessions are separate from analysis sessions and are created only by `python -m orchestrator mcp-auth grant-write`
(interactive terminal + typed confirmation). A session binds repo, base commit, providers, modes, allowed/protected paths,
attempts, concurrency (max 2), expiry (max 120 min), hourly calls and verification profiles. It is re-validated before every
live run. Every live write also requires: `live_write_enabled`, a recorded canary pass (or a single-use canary session),
independently confirmed overage protection, HEAD equal to the base commit, and no open capacity blocks.
MCP tools cannot create, widen or renew any of this.

**Limit:** operator state lives in a SQLite file readable/writable by the same OS user as Claude Code. This is a
procedural boundary (deny rules + TTY gate), not a security boundary against a process running as that user.
Add permission deny rules for `python -m orchestrator mcp-auth*` and `python -m orchestrator eng*` in your Claude settings.

## Not an OS sandbox
Git worktrees isolate Git state only. A worker can still read or write anything the OS user can. Defences here are
detective (snapshots of the worktree, ignored files, git config/hooks, and main-checkout fingerprints, with violations
-> `REQUIRES_REVIEW`) plus the provider's own sandbox flag. Do not run against production data or credentials.

## Provider write capabilities (from real `--help`; status `candidate`, never `verified`)
- Cursor: `--print --output-format json --sandbox enabled --workspace <worktree>` (+ `--trust` for managed worktrees only).
- Antigravity: `--output-format json --mode accept-edits --sandbox --print-timeout --print`.
- Forbidden always: `--force`, `--yolo`, `--dangerously-skip-permissions`, `--mode auto`, sandbox disabling.
- Claude headless: unavailable. No paid API fallback.
Quota rules (first-party vs Other Models, Auto blocked, Grok Bot monitor-only, renewal on the 18th) are inherited from 4B/4C.

## Verification levels (kept distinct)
1 implementation completed; 2 mechanical verification passed; 3 semantic review required (always true); 4 integration approved
(operator only). Only profiles from `config/verification.local.json` (see `verification.example.json`) run; tasks supply
only a profile name.

## Operator canary (do not run without deciding to enable writing)
1. Confirm the target repo is a throwaway/test repo, committed and clean; note the commit.
2. Confirm overage protection for the provider is **verified in the vendor console** and record it as operator evidence.
3. Create `config/verification.local.json` with a trivial profile.
4. `mcp-auth allow-workspace <repo>`.
5. Set `engineering.live_write_enabled: true` in `config/mcp.json`.
6. `mcp-auth grant-write --canary --provider cursor --task-id <plan>.<task> --allow-path <one file> --profile <p>`.
7. Submit a one-task plan that creates a single small file; dry-run it; review the envelope.
8. Go live once. Watch the process and quota.
9. Inspect `inspect_task diff`; verify boundary compliance, no stray files, main checkout untouched.
10. If clean: `mcp-auth canary-pass --provider cursor --evidence "<what you verified>"`; otherwise `canary-clear`, leave writing disabled.
11. Repeat 6-10 for Antigravity separately.
12. Kill-test: start a slow task, `cancel_task`, confirm the process tree is gone and capacity is released.
13. Set `live_write_enabled` back to false when not in use; `mcp-auth revoke-write`.

## Operator commands
`mcp-auth grant-write | write-status | revoke-write | canary-pass | canary-clear`; `eng status | reconcile | resolve |
approve-integration | integrate | cleanup`. `integrate` never pushes, deploys or migrates; it revalidates branch and clean tree.
