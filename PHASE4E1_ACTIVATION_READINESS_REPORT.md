# Phase 4E.1 — Final Hardening and Activation Readiness

**Verdict: NOT READY to enable writing.** Code hardening is complete and tested; operator prerequisites below are unmet.
`engineering.live_write_enabled` remains **false**. No inference, paid API call, push, commit, global-settings change or
authorization grant was made.

## 1. Test results
Full suite (`.venv-mcp`, Python 3.10): **482 tests, OK** (465 before + 17 new: 12 in `test_eng_hashing`, 5 in `test_eng_permissions`).

## 2. File boundary integrity (done)
`orchestrator/engineering/worktree.py`: `_hash_file` streams SHA-256 in 1 MiB chunks for any size (memory test: 64 MiB file,
peak < 8 MiB). `HASH_LIMIT` and the `"large"` kind are gone. Fail-closed handling:
unreadable file or directory (incl. `os.walk` errors that were previously silent) -> incomplete; file whose size/mtime/inode
changes during hashing -> retried twice, then `unstable` + incomplete; link swapped in for a file -> not followed;
junctions/symlinks recorded not followed. `boundary.check` turns any incomplete snapshot into `snapshot_incomplete` with the
first problems listed, which sends the task to `REQUIRES_REVIEW`. Residual risk: a worker that modifies a file and restores
identical content/size/mtime between the two stat calls is undetectable by any userspace method.

## 3. Operator-command protection (proposal only, NOT applied)
Installed Claude Code: **2.1.337**. `~/.claude/settings.json` currently has **no `permissions` block** and sets
`skipDangerousModePermissionPrompt: true` (you have accepted the bypass-mode warning). Syntax check: the installed binary
contains `Bash(...)`, `PowerShell(...)`, `Read(...)` rule forms with `*` wildcards (e.g. `Bash(git *)`); this confirms
the syntax strings exist, but I did **not** run a session to prove enforcement, and I could not confirm that deny rules still
apply under `--dangerously-skip-permissions` (the binary contains the text "Your deny rules and hooks on this computer
still apply" in a related context; verify with `/permissions` and a harmless denied command before relying on it).

Proposed diff: `config/claude-permissions.proposed.json` (63 `permissions.deny` rules). To apply, merge its `deny` array into
`~/.claude/settings.json`:
```json
{ "permissions": { "deny": [ ...contents of the proposed file's deny array... ] } }
```
Coverage: `mcp-auth` (all subcommands incl. grant-write/canary-pass), `orchestrator ... eng`, `quota confirm-overage|set|import|clear|trial`,
`circuit reset`, `execute`, direct module use (`orchestrator.cli*`, `cli_mcp`, `cli_eng`, `mcp_server.authorization`,
`engineering.writeauth|integration|tasks`, `orchestrator.quota|state`), `sqlite3`/`*.db`, `mcp_canary.py live`, registration
scripts, each for both `Bash` and `PowerShell`; plus `Edit` on `runtime/**`, `config/mcp.json`, `config/quota.json`,
`config/verification*.json`, and `Read` on `runtime/**`. Tests (`test_eng_permissions`) check 19 operator invocations
(wrapped in `cmd /c`, `bash -lc`, `&&`, direct Python imports, absolute interpreter paths) are matched and 8 ordinary
commands are not. Side effects: Claude can no longer edit `config/mcp.json` (you must flip `live_write_enabled` yourself) and
`grep` of `cli_eng` via shell is blocked (the Grep tool still works). Path rules use `//c/Users/hp/...`; the Windows path
form is unverified, so check `/permissions` shows them without errors.

**These rules are friction against accidents and prompt injection, not an OS-level security boundary.** They are string
matches on the command; they cannot stop obfuscated commands (variable concatenation, encoded commands, a script written to
disk and run), another process running as your OS user, or edits to the SQLite state by other tools. The real controls are the
interactive-TTY + typed-confirmation gate in the CLI and the fact that no MCP tool reaches those functions.
For stronger isolation run Claude Code as a different OS account without read/write access to `runtime/`.

## 4. Verification config (done)
`config/verification.local.json` (git-ignored): profile `canary-unit`, single command
`{python} -m unittest discover -s tests -t .` (120 s). Loads and validates. It assumes the canary repo has `tests/__init__.py`.
Note: verification executes worker-written test code with your OS permissions (scrubbed env, timeout, no network restriction).
Example plan: `docs/canary_plan.example.json` (validated against the plan schema).

## 5. Readiness audit (no inference; evidence from CLI/MCP status calls today)
| Item | Result |
|---|---|
| Subscription auth | Cursor: authenticated, Pro, verdict `subscription`. Claude Code: subscription (claude.ai, pro), headless disabled by policy. **Antigravity: `authenticated: null`, billing `unknown` (usage command failed, provider_error)** |
| Billing override absence | No API-key / provider key env vars in this shell (only `CLAUDE_CODE_EXECPATH`). Worker env scrubbing covered by tests |
| Overage confirmation | **Not confirmed for any provider** -> blocks all live writing and the write grant |
| Quota | `cursor_first_party` 46% (monthly, resets 12-18, operator snapshot 12-09 16:17Z); `cursor_grok_bot` 95% weekly (monitoring only); **`cursor_other_models` 0%, exhausted + latched, blocking**; `antigravity_gemini` snapshot **stale** (99.6% at 12-09 18:06Z, fresh one needed) |
| Cursor group rules | First-party vs Other Models separation intact; Other Models blocked; Auto still excluded (tests from 4B/4C pass) |
| MCP connectivity | Real stdio server started via `scripts/orchestrator_mcp.py`; 13 tools listed |
| Write gates | `write-status`: no sessions, no canary evidence, no capacity blocks, `live_write_enabled=false`; 32 auth tests pass |
| Cancellation / cleanup | Verified by tests on this Windows host (cancel, timeout, grandchild tree, client disconnect, crash recovery, unconfirmed-termination block) — mocked providers only |
| Worktree integrity | Scenarios A–J + 12 hashing tests pass |
| Canary prerequisites | **Unmet:** overage unconfirmed (both), Antigravity auth/billing unknown and quota stale, no disposable canary repo exists, no canary session/evidence, deny rules not applied |

## 6. Git checkpoint preparation (not committed)
Branch `main`, 16 modified + 16 untracked paths (after this report and the example plan) (`git status`). Scan of all changed/untracked files: no credentials, no `.db/.log/.pid`
files; `runtime/`, `logs/`, `.venv-mcp/`, `config/verification.local.json`, `__pycache__` are ignored. Only matches are
deliberate fake secrets/emails in test fixtures (`sk-ant-...FAKE...`, `person@example.com`). Line-ending warnings only (no `.gitattributes`).
`config/claude-permissions.proposed.json` and `docs/canary_plan.example.json` contain your local path `C:\Users\hp` /
`//c/Users/hp` — fine for a local commit, remove before sharing. Authorization state lives only in ignored `runtime/`.

Proposed single local commit (needs your approval; not run):
```
git add .gitignore config/claude-permissions.proposed.json config/mcp.json config/verification.example.json docs orchestrator skills tests PHASE4E_IMPLEMENTATION_REPORT.md PHASE4E1_ACTIVATION_READINESS_REPORT.md
git commit -m "Phase 4E/4E.1: controlled multi-agent engineering execution (writing disabled by default)" 
```
(with the standard `Co-Authored-By` / `Claude-Session` trailers). Do not `git add -A`; verify `git status` shows no `runtime/` first.

## 7. Operator commands
Run in your own terminal (not through Claude). `$P = .venv-mcp\Scripts\python.exe` from `C:\Users\hp\ai-orchestrator`.

### A. Prerequisites (both canaries)
1. Merge the deny rules into `~/.claude/settings.json` (section 3); restart Claude Code; check `/permissions`.
2. In each vendor console, verify usage-based/overage billing is OFF (Cursor, Antigravity). Then record:
   `& $P -m orchestrator quota confirm-overage --provider cursor --evidence "console checked 2026-12-10"` (repeat for antigravity).
3. Antigravity: `& $P -m orchestrator health status` until `authenticated` is true and billing `subscription`; then refresh its quota
   (`& $P -m orchestrator quota refresh`). Use Cursor first-party for the first canaries.
4. Record fresh Cursor quota if older than its freshness window: `& $P -m orchestrator quota status`.

### B. Analysis canary (existing 4D script; read-only, uses a little quota)
```
& $P scripts\mcp_canary.py prepare
& $P scripts\mcp_canary.py dry
& $P -m orchestrator mcp-auth allow-workspace <workspace printed by prepare>
& $P -m orchestrator mcp-auth grant --workspace <same> --provider cursor --task-id canary-mcp-001 --max-attempts 1 --minutes 15
& $P scripts\mcp_canary.py live --i-approve-quota-use --provider cursor
& $P -m orchestrator mcp-auth revoke
```

### C. Implementation canary (Cursor)
```
# disposable repo
mkdir C:\Users\hp\canary-repo; cd C:\Users\hp\canary-repo
git init -b main
mkdir src, tests
"" | Set-Content src\__init__.py; "" | Set-Content tests\__init__.py
"import unittest`nclass Smoke(unittest.TestCase):`n    def test_ok(self): self.assertTrue(True)`n" | Set-Content tests\test_smoke.py
"__pycache__/`n" | Set-Content .gitignore
git add -A; git -c user.name=canary -c user.email=canary@example.invalid commit -m init
cd C:\Users\hp\ai-orchestrator

& $P -m orchestrator mcp-auth allow-workspace C:\Users\hp\canary-repo
# edit config\mcp.json yourself: "live_write_enabled": true   (revert afterwards)
& $P -m orchestrator mcp-auth grant-write --canary --workspace C:\Users\hp\canary-repo --provider cursor `
   --task-id canary-w1.add-greet --allow-path src/greeter.py --allow-path tests/test_greeter.py `
   --profile canary-unit --max-attempts 1 --minutes 20
```
Then, in a Claude Code session opened in `C:\Users\hp\canary-repo`: ask Claude to `submit_plan` with
`docs\canary_plan.example.json` from this repo, `dispatch_task` it as a dry run, and, if the dry run reports
`live_write_authorization.authorized: true` and selects Cursor first-party, dispatch it live once. Then:
```
& $P -m orchestrator eng status --plan canary-w1
git -C C:\Users\hp\canary-repo status --short          # must be clean: worker only touched the worktree
git -C C:\Users\hp\canary-repo diff main..ai/task-canary-w1.add-greet
```
Pass only if state is COMPLETED, diff contains exactly the two allowed files, main checkout is untouched, no stray processes:
```
& $P -m orchestrator mcp-auth canary-pass --provider cursor --evidence "canary-w1 reviewed; 2 files; clean" --cli-version "<agent --version>"
```
Otherwise `& $P -m orchestrator mcp-auth canary-clear --provider cursor` and leave writing off. Cleanup:
```
& $P -m orchestrator mcp-auth revoke-write
& $P -m orchestrator eng cleanup canary-w1.add-greet --discard
# set "live_write_enabled": false in config\mcp.json
```
Antigravity: repeat only after step A3 succeeds, with `--provider antigravity` and plan id `canary-w2` (change the plan's `plan_id`/`preferred_provider`).
Also run a cancellation drill once (a slow task, `cancel_task`, confirm `Get-Process` shows no leftover agent processes) before enabling real work.

## 8. Remaining risks
Real Cursor/Antigravity write behaviour with these flags is unproven (the canary is the first real test); sandbox flags may not
confine writes; deny rules are friction only; Antigravity health is currently unknown; POSIX termination path untested.
