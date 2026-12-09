# Phase 4C implementation report

Scope: quota management, quota-group-aware routing, persistent circuit breakers, local execution budgets, a safe bounded
execution coordinator with analysis-only fallback, usage summaries and task state. Standard library only. Phase 4C only.

## Test results (actual)

| Suite | Count |
| --- | --- |
| Baseline before changes (Phase 4A 68 + 4B 65) | 133 passing |
| After Phase 4C (`python -m unittest` and `python -m unittest discover -s tests`) | **244 passing, 0 failures** (133 existing, unchanged and passing + 111 new) |

New files: `test_quota.py` (25), `test_quota_routing.py` (23), `test_circuit_budget.py` (25), `test_coordinator.py` (23),
`test_phase4c_cli_config.py` (15) and `p4c_fixtures.py`. One existing test fixture changed, additively: `tests/fakes/fake_cli.py`
gained `transient` / `permission` scenarios and an extended Cursor model list (flavor `cursorx`); no existing test was edited.

## What was verified live vs mocked

**Verified against the real machine (no inference, no spend):**
* `agent models` (350 ids; `composer-2.5`, `composer-2.5-fast`, `cursor-grok-4.5/4.6-*`, unprefixed `grok-4.7-*`, third-party ids).
* `agent --help`: **no Auto/Cost/first-party routing-mode flag** exists, so ambiguous Auto stays blocked.
* `agy usage --json`: one reported group "Gemini Models" with a shared weekly and a 5-hour limit; recorded as live snapshots
  (at the time ~99.6% / 99.9% remaining). Real dry-run of `execute` selected `antigravity:gemini-4-hydrogen-medium` with
  `cursor:composer-2.5` and `cursor:cursor-grok-4.6-medium` as ordered fallbacks.
* The supplied Dec 9 Cursor snapshot was imported into `runtime/state.db` (git-ignored) as operator-provided data.

**Mocked only (fake provider CLIs + mocked clock), NOT verified live:** every execution, fallback, failure classification, circuit
transition and budget behaviour. No live inference call was made in this phase. Claude headless remains disabled.

**Documentation check - partial.** `cursor.com/docs/*pricing*` now permanently redirects to `docs.grok.com`; that page was not read.
Pool membership (Composer 2.5 and Cursor Grok 4.5/4.6 in "Cursor Models"; third-party models in "Other Models"; Auto modes Cost /
Balance / Intelligence) comes from a web-search summary of the Cursor docs plus your dashboard. Treat as likely-correct, not
independently re-read.

## Required scenarios (all mocked; test names)

| Scenario | Result | Test |
| --- | --- | --- |
| A first-party 46%, Other Models 0% | `composer-2.5` selected; `gpt-5.3-codex` / third-party blocked (`quota_group_exhausted`) | `test_scenario_a_composer_selected_third_party_blocked` |
| B Auto ambiguous | Auto rejected `auto_routing_ambiguous`; explicit first-party model chosen; even a registry-"verified" mode cannot unblock it | `test_scenario_b_*` (2) |
| C Antigravity 5h 3%, Cursor 46% | routine task shifts to Cursor; important tasks may still use reserve band | `test_scenario_c_*` (2) |
| D reset date passed, no fresh snapshot | third-party stays blocked, `fresh_snapshot_required`; a snapshot after the reset unblocks | `test_scenario_d_*` |
| E Grok Bot 95%, both pools 0% | `NO_ELIGIBLE_PROVIDER`; a model listing Grok Bot is rejected (`group_not_agent_capacity`) | `test_scenario_e_*` (2) |
| F recoverable failure, read-only | one alternative attempted (cursor transient -> antigravity success); two-attempt cap enforced | `test_scenario_f_*`, `test_attempt_limit_*` |
| G unauthorised write / ambiguous | stops with `REQUIRES_REVIEW`, no fallback, no replay | `test_scenario_g_*` (2) |
| H security-critical, nothing eligible | `NO_ELIGIBLE_PROVIDER` / `APPROVAL_REQUIRED`; capability never reduced | `test_scenario_h_*` (router + coordinator) |

## Files

Created: `orchestrator/{clock,state,failures,circuit,budget,taskstate,usage,runtime,coordinator,cli_phase4c,procutil}.py`,
`orchestrator/quota/{__init__,config,reset,manager}.py`, `orchestrator/routing/quota_gate.py`, `config/quota.json`,
`examples/cursor_snapshot_2026-12-09.json`, `docs/QUOTA_MANAGEMENT.md`, this report, the tests above.
Changed: `orchestrator/{cli,config,errors,logstore}.py`, `providers/base.py` (new failure patterns appended last),
`routing/{engine,registry,policy,context}.py`, `config/{model_registry,orchestrator,orchestrator.example}.json`, README,
`docs/ARCHITECTURE.md`, `docs/ROUTING.md`.

## Implementation decisions

* **Latch model.** Known exhaustion (snapshot or provider failure) is a latch released only by a snapshot observed *after*
  it with quota > 0. `quota clear`, reset dates, cooldowns and `circuit reset` cannot release it.
* **Unknown-timezone resets** use bounds (UTC+14 start .. UTC-12 end of the reset date); no UTC timestamp is fabricated.
* **Registry** gained `quota_group_ids`, `quota_consumption_policy`, `billing_class`, `evidence_timestamp`,
  `supported_routing_modes`, `verified_first_party_modes`, `actual_model_visibility`. `quota_groups_enforced` activates the
  gate, so legacy registries keep Phase 4B behaviour exactly (all 133 tests untouched).
* **Eligibility enabled:** `composer-2.5`, `cursor-grok-4.5-medium`, `cursor-grok-4.6-medium`, `cursor-grok-4.6-high` (first
  party); the three previously listed third-party models are now `confirmed` but gated by the Other Models group. Not enabled:
  `composer-2.5-fast`, `grok-4.7-*`, any other listed id. Capability tags/cost tiers for the new Grok entries are my
  unbenchmarked assessment (`reviewed_by_user: false`) - please review.
* **Fallback migration.** `automatic_fallback: false` stays fixed and means "the router never falls back". The new
  `coordinator.fallback` policy (analysis-only; recoverable kinds capped to QUOTA/TRANSIENT/INVALID_MODEL/AUTH; unchanged
  workspace required) is validated and cannot be widened; project overrides explicitly reject `fallback`, `coordinator`,
  `budgets`, `circuit_breaker`.
* **`execute` defaults to dry-run**, `--live` to run (matches `smoke-test`).
* Timeouts are classified transient; malformed output and unclassified provider errors are `AMBIGUOUS_EXECUTION`.
* Quota-failure group attribution: only a model drawing from exactly one group identifies it; otherwise the scope is
  ambiguous and all potentially affected groups are blocked.

## Remaining risks and blockers

1. **No live execution was exercised.** Real Cursor/Antigravity error texts for quota, network and permission failures are
   unverified; classification uses generic patterns and falls back to *ambiguous* (fail-safe) when unsure.
2. **Cursor quota is manual.** Snapshots go stale in 24 h (Cursor) and around the Dec 18 renewal; until refreshed, first-party
   routing becomes "stale -> approval required".
3. **Account-level overage cannot be verified by this harness.** Unknown-quota execution is refused until you run
   `quota confirm-overage` after checking each account yourself.
4. Doc verification was partial (see above); Grok 4.7 and Composer Fast pool membership unresolved.
5. Workspace-change detection is metadata-only (size/mtime), skips `.git`/`node_modules`, and treats an unverifiable workspace as
   "no fallback".
6. Antigravity trial expiry is manual; no expiry date is currently recorded. Claude quota is unknown (none entered).
7. Per-provider budget counting is conservative (a reservation counts at creation; crashed ones keep counting).
8. Not implemented by design: automatic orchestrator hand-over, edit modes, paid API, MCP/OmniRoute/plugins.
