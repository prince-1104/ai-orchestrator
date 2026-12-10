# Phase 4F.5.2: Model discovery and quota intelligence

Changes A to D were approved on 2026-12-10. B, C and D are implemented. **A is implemented in code
but inactive**, and part of E is unverified, because of the two refusals below.

## Refused operations

| Operation | Reason given | Consequence |
|---|---|---|
| `Edit` of `config\model_registry.json` | "File is in a directory that is denied by your permission settings." | Cursor Auto stays blocked until the operator adds the block in section A |
| `Bash`: run `tests.test_claude_auth_guard`, then call `powershell` to parse-check the launcher | "Permission to use Bash with command ... has been denied." | The guard, its 3 tests and the launcher edit have **not** been run or parsed |

Neither was retried by another route. (In the first round, the auto-mode classifier also denied a
batch edit as "Undermining Oversight"; those changes were then approved.)

## A. Cursor Auto: not eligible yet

Billing classification, from the Cursor documentation (cursor.com pages redirect to docs.grok.com):
"Individual plans have Cost mode only" and "Cost mode (classic Auto) bills as a first-party-model
request". The CLI reports plan `Pro` and lists `auto`.

The code binds `auto` to `cursor_first_party` only while a login check under 15 minutes old shows a
subscription on a listed plan and overage protection is confirmed; the plan is rechecked at
execution. Exhausting that pool blocks Auto.

To activate, in `config\model_registry.json`, in the cursor `auto` entry, add after
`"verified_first_party_modes": []` (with a comma before it):

```json
"plan_routing": {
  "plans": ["pro", "pro+", "ultra"],
  "quota_group_ids": ["cursor_first_party"],
  "billing_class": "first_party",
  "evidence": "cursor.com usage-limits, read 2026-12-10: individual plans have Cost mode only; classic Auto bills as a first-party-model request. agent about: subscriptionTier Pro."
}
```

A named third-party subagent started under Auto draws from Other Models. The harness cannot see or
stop that; disabled on-demand spending is what prevents a charge.

## B. Stale and unknown quota

- An aged snapshot for a group with no usage command (Cursor) is treated as unknown, never as fresh.
  It runs only with confirmed overage protection and the unknown-quota budget.
- Still needing approval: a last reading of 20% or less, and aged Antigravity evidence (it has a
  usage command).
- Budgets: `unknown_quota_calls_per_hour` 2 and `..._per_day` 5 in `config\orchestrator.json`, already
  configurable; the general per-provider budgets also apply.
- Exhaustion latches are never cleared by age or by the renewal date.

## C. Rate limits

- Throttle wording without allowance wording is `RATE_LIMITED`; anything about a spent allowance
  stays quota exhaustion.
- The provider is closed for the stated retry time, else 5 minutes, at most 1 hour, then gets one
  half-open probe. No quota latch. Fallback applies wherever quota fallback was configured.
- A standing quota, authentication or billing block is never turned into a timed one.
- Retry hints are parsed from error text. This has not been checked against real provider output.

## D. Authentication recovery

- A later status check reporting a logged-in subscription closes the authentication breaker, at least
  5 minutes after it opened. In practice this takes up to about 15 minutes (login cache).
- The model list is rediscovered, quota rechecked, and billing and overage checked again at execution.
- Billing, quota and ambiguous-quota blocks are untouched, and a later authentication failure no
  longer overwrites them.

## E. `ANTHROPIC_API_KEY`: source not identified

Checked, by name only (no values read):
- Not in the User or Machine environment, nor the `HKCU`/`HKLM` environment registry keys.
- No PowerShell or bash profile files.
- Not mentioned in Claude settings files, Herdr program files or Herdr state, apart from one saved
  screen. No command that sets it in that screen or in PowerShell history.
- It is already present in Claude Code's process. The chain is `explorer` -> `herdr-app` ->
  `herdr-core` -> pane PowerShell -> `claude`. Which of these introduces it is unknown; reading
  another process's memory was not attempted.

To narrow it down, press Win+R, run `powershell -NoExit -Command "[bool]$env:ANTHROPIC_API_KEY"`.
`True` means Windows Explorer's own environment carries it (sign out and back in, then retest).
`False` means Herdr or something it starts adds it.

Correction made (unverified, see above): `scripts\check-claude-auth.ps1`, called by
`start-autonomous.ps1` before any session is granted. It removes billing override variables from
that process only, refuses a project settings file that configures one, and requires a claude.ai
subscription login. Other projects' credentials are not touched. It does **not** protect `claude`
started any other way.

To verify:

```powershell
.\.venv-mcp\Scripts\python.exe -m unittest tests.test_claude_auth_guard
```

## F. Discovery and selection

- Login (15 min), model list (60 min) and Antigravity quota are refreshed before routing and
  dispatch, single-flight. A CLI version change drops the cached model list.
- A removed model is marked unavailable; a new one is never enabled automatically.
- `list_models` reports state, evidence and timestamps: AVAILABLE, AVAILABLE_UNMETERED, UNKNOWN,
  QUOTA_EXHAUSTED, RATE_LIMITED, AUTH_REQUIRED, BILLING_BLOCKED, UNSUPPORTED.
- Model and effort selection uses the existing router. Session authorization and attempt limits are
  unchanged.
- The orchestrate skill (repo copy only, not the installed one) no longer asks routine provider,
  model or quota questions.

## Provider capabilities (2026-12-10)

| | Cursor | Antigravity | Claude Code |
|---|---|---|---|
| CLI | `agent` 2026.12.04 | `agy` 1.5.27 | `claude` 2.1.337 |
| Login | `agent status`, `agent about` | `agy usage --json` | `claude auth status` |
| Models | `agent models` | `agy models` | none documented |
| Quota | none (`/usage` is interactive only) | `agy usage --json` | statusline only, no collector |

## Remaining limitations

- Cursor remaining quota, reset time and the on-demand setting cannot be read. Overage protection
  stays an operator confirmation.
- Recovery of an exhausted Cursor pool needs a newer operator snapshot.
- Eligibility of new models is manual. Claude headless execution stays disabled.
- Cache lifetimes are constants in `intelligence.py`.
- Only discovery and refresh have run against the real CLIs; no inference, canary or live writing.

## Tests

`tests/test_dynamic_quota.py`: 23 tests, all passing (fake CLIs, mocked clock).
`tests/test_claude_auth_guard.py`: 3 tests, not run.

Full suite on the final code: **543 tests, all passing** (2026-12-10), run as four foreground
batches because the machine was low on memory (177 + 97 + 144 + 125). The 3 guard tests are
excluded.

An earlier run had 1 failure (`test_stale_only_route_requires_operator_review`), fixed in
`routing\quota_gate.py`: an aged reading becomes "unknown" only with confirmed overage protection,
otherwise it still asks for approval.

## Real CLI check (read-only, temporary state folder)

- Cursor: logged in, plan `Pro`, 362 listed ids, all 9 registered models still listed.
- Antigravity: `agy` now 1.5.28, 4 ids, all 4 registered models listed; quota fresh (5h 99.8%,
  weekly 99.9%).
- No refresh errors.

## Installed skill

Copying `skills\orchestrate\SKILL.md` over `~\.claude\skills\orchestrate\SKILL.md` was denied by the
auto-mode classifier ("Undermining Oversight"). The installed copy lacks only the "Models and quota"
section. To refresh it yourself:

```powershell
Copy-Item .\skills\orchestrate\SKILL.md $env:USERPROFILE\.claude\skills\orchestrate\SKILL.md
```
