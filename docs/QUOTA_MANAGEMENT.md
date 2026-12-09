# Quota management, circuit breakers, budgets and safe fallback (Phase 4C)

Everything here is **local safety logic**. It cannot verify account-level billing settings and cannot
guarantee zero additional charges. You must separately confirm, in each provider's account settings, that
overage / usage-based billing is off, then record that attestation (`quota confirm-overage`).

## 1. Concepts

| Concept | Meaning |
| --- | --- |
| **Quota group** | One pool of allowance (e.g. Cursor "Cursor Models"). A provider has several; many models share one. Never one allowance per model. |
| **Window** | `session`, `five_hour`, `daily`, `weekly`, `monthly`. A group can have several, tracked independently. |
| **Snapshot** | provider, quota_group, window_type, used/remaining %, observed_at, reset_at / reset_date / reset_timezone (only if verified), source, freshness_status, availability_status, evidence_reference. |
| **Source** | `live` (a provider's own usage command; today only `agy usage --json`) or `manual` (operator-entered or imported). The two are always distinguishable. |
| **Effective remaining** | The minimum over the group's **fresh** windows. Antigravity 80% weekly + 8% five-hour -> 8%. |

Structure lives in `config/quota.json` (version-controlled, **no observed values**). Snapshots, circuits,
budgets, attempts and task state live in SQLite at `runtime/state.db` (git-ignored; `state.dir` overrides).

## 2. Your three subscriptions

| Provider | Groups | Source | Notes |
| --- | --- | --- | --- |
| Cursor (legacy Pro, $20) | `cursor_first_party` ("Cursor Models"), `cursor_other_models` ("Other Models"), `cursor_grok_bot` (monitoring only) | manual snapshots | The Agent CLI has **no** usage/quota command. Monthly renewal is the **18th** (calendar day). |
| Antigravity (Google AI Pro trial) | `antigravity_gemini` ("Gemini Models": shared weekly + 5-hour limit) | live (`agy usage --json`, 120 s cache) | All effort variants of a model share the group. **Trial expiry is tracked manually** (`quota trial`); an expired trial blocks the provider. |
| Claude Pro ($20) | `claude_pro` (session + weekly) | manual snapshots | Native orchestration, outside the coordinator. **Headless stays disabled.** Remaining quota is currently unknown. |

### Cursor model eligibility (verified 2026-12-09)

* `agent models` (installed CLI 2026.12.04) lists ~350 ids. **Listing is not eligibility.** Only these are enabled and
  `first_party` (group `cursor_first_party`): `composer-2.5`, `cursor-grok-4.5-medium`, `cursor-grok-4.6-medium`,
  `cursor-grok-4.6-high`. Evidence: your dashboard, the Cursor pricing documentation summary naming Composer 2.5 and
  Cursor Grok 4.5/4.6 in the Cursor Models pool, and your authorisation. **Caveat:** the doc URLs
  (`cursor.com/docs/models-and-pricing`) now redirect to `docs.grok.com`; that content was *not* re-read directly. The
  pool membership came from a web-search summary of the docs. Re-confirm against the dashboard.
* `composer-2.5-fast` and the unprefixed `grok-4.7-*` ids are **not** enabled: their pool is not documented in what was
  verified (`grok-4.7-*` lacks the `cursor-` prefix, so first-party status is unproven).
* `gpt-5.3-codex`, `claude-sonnet-5-5-medium`, `gemini-3.5-flash` are third-party: group `cursor_other_models`. They are
  routable only while a fresh snapshot shows Other Models capacity (currently 0% -> blocked).
* **Auto** bills against whichever pool its routing mode selects (docs list Auto Cost / Balance / Intelligence). The
  installed CLI exposes **no flag** to choose a routing mode (`agent --help`, no Cost/first-party option), so ambiguous Auto
  is **blocked by default** (`auto_routing_ambiguous`). Even listing a mode under `verified_first_party_modes` cannot
  unblock it, because the coordinator can only request `auto_unspecified`.
* **Grok Bot** is monitoring only. It is not Agent CLI capacity; a model that lists it as a quota group is rejected.

## 3. Safety rules

* **Unknown stays unknown.** Never 0%, never 100%. **Stale evidence is never unlimited.**
* **Exhaustion is latched.** A 0% snapshot (or a provider quota failure) blocks until a snapshot **observed after it**
  shows remaining quota > 0%. A passed reset date, a cleared snapshot, an older observation, a manual circuit reset or a
  cooldown never releases it.
* **Calendar resets.** `monthly_day: 18` -> next reset is the next 18th (clamped in short months), not +30 days. Only the
  *date* is stored. With unknown timezone the reset can occur between 10:00 UTC the day before and 12:00 UTC the day after;
  inside/after that window a non-exhausted snapshot is unusable (`fresh snapshot required`).
* **No inference from tokens.** Reported token usage is shown as history only.
* **Freshness defaults (configurable):** Antigravity live 120 s; manual Cursor 24 h; manual Claude 60 min.

## 4. Routing bands (initial thresholds, `config/quota.json`)

| Remaining (most restrictive fresh window) | Behaviour |
| --- | --- |
| > 70% | normal |
| 40-70% | prefer economical eligible models (cost tier ranks first) |
| 20-40% | routine work shifts to alternatives (rank penalty) |
| 5-20% | reserved for important tasks (high/critical risk, complex/critical, or no-downgrade policies) |
| <= 5% | routine delegation blocked; important work needs approval |
| 0% | blocked |

Candidate order: task preference (never over unverified quota) -> quota penalty (verified < unknown-bounded < stale) ->
lowest sufficient cost tier -> more remaining capacity -> provider preference -> stable id. Machine-readable quota is
**not** a tie-breaker; unused Cursor quota is not a reason to prefer Cursor.

* **Unknown quota:** needs confirmed subscription eligibility **and** operator-confirmed overage protection, then runs
  under a stricter local request budget (2/hour, 5/day by default).
* **Stale quota:** a verified alternative wins; if none remains the decision is `APPROVAL_REQUIRED` (operator review).
* High-risk/critical tasks are never downgraded to models lacking the required capabilities
  (`NO_ELIGIBLE_PROVIDER` / `APPROVAL_REQUIRED` instead).

## 5. Circuit breakers (persistent, injectable clock)

| Failure | Effect | Released by |
| --- | --- | --- |
| `TRANSIENT_NETWORK_FAILURE` (also timeouts) | 3 consecutive failures in the observation window -> provider OPEN 5 min -> HALF_OPEN, one probe | probe success |
| `QUOTA_EXHAUSTED` | only the **identified** group (a model drawing from exactly one group identifies it); ambiguous scope latches **all** groups the model may draw from | fresh snapshot > 0% observed after it |
| `AUTHENTICATION_FAILURE` | provider blocked | `circuit reset --reverify` succeeding |
| `BILLING_AMBIGUITY` | fail closed, no fallback | re-verification |
| `INVALID_MODEL` | that model only | `circuit reset` / re-discovery |
| `PERMISSION_DENIED`, `AMBIGUOUS_EXECUTION`, workspace modified | task stops; no breaker; never replayed | operator review |

A manual reset never overrides subscription eligibility or an exhausted quota group.

## 6. Local execution budgets (safety limits, not subscription limits)

Defaults: 1 worker; 2 attempts per logical task; 6 calls/provider/hour; 20/day (rolling windows); 300 s per attempt; 600 s
per task; unknown-quota 2/hour, 5/day. A reservation is taken inside one `BEGIN IMMEDIATE` SQLite transaction together with
all checks, so concurrent processes cannot exceed a budget. Discovery, health and usage queries never reserve. A crashed
holder (stale heartbeat or dead pid) is expired but **keeps counting**, and its task is flagged `INTERRUPTED` for review.

## 7. Safe execution and the analysis-only fallback policy

`execute` is a **dry-run unless `--live`** (same convention as `smoke-test`). The dry-run prints the selected provider and
model, effort, required groups, quota evidence (snapshot ids), rejected candidates, ordered fallbacks, remaining local
budgets and billing/authorisation blockers, and invokes no inference.

Fallback (`coordinator.fallback` in `config/orchestrator.json`, validated; projects cannot change it):

* only for approved, **analysis-only** tasks, after `QUOTA_EXHAUSTED`, `TRANSIENT_NETWORK_FAILURE` or `INVALID_MODEL`;
* at most 2 provider attempts per logical task; exhausted groups are never retried;
* never after ambiguous execution, a workspace change, permission denial, billing ambiguity or an unsafe request;
* the workspace must be fingerprinted unchanged (metadata only); no paid API, no file editing.

The Phase 4B `automatic_fallback: false` guarantee remains and now means *the router never falls back*; the coordinator's
narrowly scoped policy replaces the old blanket rule.

## 8. Commands

```text
python -m orchestrator quota import --file examples/cursor_snapshot_2026-12-09.json   # operator-provided data
python -m orchestrator quota status [--provider P] [--group G] [--window W] [--format text] [--no-refresh]
python -m orchestrator quota set --group cursor_first_party --window monthly --used 54 --reset-date 2026-12-18 \
        --evidence "dashboard 21:47 IST"
python -m orchestrator quota refresh [--provider antigravity] [--force]    # only agy has a usage command
python -m orchestrator quota clear --group G [--window W]                  # exhaustion latches are retained
python -m orchestrator quota history [--group G]
python -m orchestrator quota confirm-overage --provider cursor --evidence "overage off in dashboard"
python -m orchestrator quota trial --provider antigravity --expiry YYYY-MM-DD
python -m orchestrator health status | circuit status | circuit reset --scope provider --id cursor [--reverify]
python -m orchestrator execute --task task.json [--live] [--approve] [--prompt-file f] [--format text]
python -m orchestrator usage summary [--format text] | task-state [--task-id ID]
```

Route commands stay recommendation-only. After `execute --live`, the answer is printed only with `--show-response`; prompts
and provider output are never written to logs or task state.

## 9. Remaining operator actions

1. Verify account-level overage/usage-based billing is off in Cursor, Anthropic and Google, then `quota confirm-overage`.
2. Re-enter Cursor snapshots from the dashboard (24 h freshness) and after the **Dec 18** renewal (the old snapshot becomes
   unusable around then).
3. Record the Antigravity trial expiry date. 4. Enter Claude session/weekly snapshots if you want them tracked.
