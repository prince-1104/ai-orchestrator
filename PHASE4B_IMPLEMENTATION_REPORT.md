# Phase 4B Implementation Report — Task Classification and Model Routing

Date: 2026-12-09 · Host: Windows 11 (10.0.26300), Python 3.10.0
Scope: Phase 4B only. It adds routing **recommendations** and does no execution, automatic
fallback, MCP, OmniRoute, plugins or edit modes. Standard library only; no new dependencies.

## 1. Outcome

| Deliverable | Status | Location |
|---|---|---|
| Routing engine (deterministic, no LLM) | Done | `orchestrator/routing/engine.py` |
| Validated task schema | Done | `orchestrator/routing/schema.py` |
| Validated model schema + capability registry | Done | `orchestrator/routing/registry.py`, `config/model_registry.json` |
| Configurable routing policies + project overrides | Done | `orchestrator/routing/policy.py`, `config/routing_policies.json` |
| Quota foundations + Phase 4C hooks | Done | `orchestrator/routing/quota.py` |
| Keyword classifier (suggestion only) | Done | `orchestrator/routing/classifier.py` |
| CLI: `classify`, `route`, `explain-route`, `routing-policy`, `validate-config` | Done | `orchestrator/cli.py` (existing entrypoint) |
| Usage documentation | Done | `docs/ROUTING.md`, `README.md` |
| Architecture documentation | Updated | `docs/ARCHITECTURE.md` (Phase 4B section) |
| Automated tests | **133/133 pass** (68 Phase 4A + 65 Phase 4B), ~31 s | `tests/test_routing.py`, `tests/test_routing_cli.py` |

## 2. Test results (actual)

```
python -m unittest discover -s tests -t .
Ran 133 tests in 31.402s
OK
```

| Module | Tests | Phase |
|---|---|---|
| `test_cli` | 9 | 4A (unchanged, passing) |
| `test_discovery` | 16 | 4A (unchanged, passing) |
| `test_execution` | 20 | 4A (unchanged, passing) |
| `test_security` | 23 | 4A (unchanged, passing) |
| `test_routing` | 54 | 4B |
| `test_routing_cli` | 11 | 4B |

The baseline before any change was 68/68 passing. No Phase 4A test was modified.

### Required scenarios → tests

All use mocked registries and quota (`tests/routing_fixtures.py`, ids prefixed `mock-`) or the fake CLIs.

| Requirement | Test(s) |
|---|---|
| Trivial task → direct execution | `test_trivial_task_recommends_direct_execution`, `test_simple_shell_and_exploration_stay_direct` |
| Simple task avoids premium models | `test_simple_task_avoids_premium_models`, `test_simple_task_premium_preference_is_not_honoured` |
| Complex backend → suitable coding model | `test_complex_backend_selects_capable_coding_model`, `test_moderate_backend_uses_standard_tier_not_premium` |
| Frontend → eligible model | `test_frontend_task_selects_eligible_model`, `test_frontend_task_respects_provider_preference` |
| Architecture requires strong reasoning | `test_architecture_requires_strong_reasoning` |
| Security-critical rejects weak models | `test_security_critical_rejects_weak_models` |
| Unavailable model rejected | `test_unavailable_model_is_rejected`, `test_discovery_marks_unlisted_model_unavailable`, CLI `test_discover_and_live_quota_use_listing_commands_only` |
| Unconfirmed eligibility rejected | `test_unconfirmed_subscription_eligibility_is_rejected` (unconfirmed / unknown / excluded) |
| Unknown quota represented | `test_unknown_quota_is_represented_as_unknown`, `test_bucket_without_numeric_fraction_stays_unknown` |
| Unsupported effort handled explicitly | `test_unsupported_effort_is_rejected_explicitly`, `test_no_effort_control_is_stated_not_silently_passed`, `test_invalid_effort_value_is_invalid_task`, `test_policy_can_require_effort_control` |
| Preference cannot bypass safety | `test_preference_cannot_bypass_safety`, `test_preference_cannot_bypass_approval` |
| Claude headless stays disabled | `test_claude_headless_remains_disabled` (even with the 4A flag forced on and a Claude record injected), `test_claude_reported_as_unroutable_provider` |
| No eligible model → structured blocker | `test_no_eligible_model_returns_structured_blocker` |
| Routing is deterministic | `test_routing_is_deterministic` (25 shuffles of registry order and list fields → byte-identical JSON) |
| Quota never silently downgrades high-risk | `test_high_risk_never_silently_downgrades_for_quota`, `test_low_quota_low_risk_selects_next_candidate_with_reason`, `test_exhausted_quota_without_alternative_is_blocked` |
| Approval policies | `test_approval_required_for_sensitive_operations` (all 5), `test_critical_risk_requires_approval`, `test_edit_mode_is_never_auto_routable`, `test_trivial_edit_needs_approval` |
| Project overrides tighten only | `test_project_override_tightens`, `test_project_override_cannot_weaken` (15 weakening attempts) |
| Config validation | `test_fixed_guarantees_cannot_change`, `test_policy_structure_validated`, `test_registry_validation`, `test_shipped_config_is_valid` |
| No execution / no processes | `test_router_never_spawns_processes` and every CLI test patch `subprocess.Popen` and `ProviderAdapter.execute` to fail. The usage log stays empty. |

## 3. Example routing decisions (real shipped configuration)

Produced with `python -m orchestrator route ...` against `config/` and **no** `--discover`
or `--live-quota`. Nothing was executed, and `logs/usage.jsonl` still holds only the two
Phase 4A entries.

| Task (type / complexity / risk) | Policy | Decision | Selected | Effort |
|---|---|---|---|---|
| exploration / trivial / low ("Read README.md") | economy | `DIRECT_EXECUTION` | orchestrator | — |
| documentation / simple / low | economy | `DELEGATE` | antigravity : gemini-4-hydrogen-low | `--effort low` |
| backend / moderate / medium | standard_implementation | `DELEGATE` | antigravity : gemini-4-hydrogen-medium | `--effort medium` |
| frontend / moderate / low | standard_implementation | `DELEGATE` | antigravity : gemini-4-hydrogen-medium | `--effort medium` |
| backend / complex / medium | advanced_reasoning | `DELEGATE` | antigravity : gemini-4-hydrogen-high | `--effort high` |
| architecture / moderate / medium | advanced_reasoning | `DELEGATE` | antigravity : gemini-4-hydrogen-high | `--effort high` |
| security_review / complex / high | security_critical | `NO_ELIGIBLE_PROVIDER` | — (blocker: no enabled **confirmed** model has `security_analysis`) | — |
| backend / moderate / high + `database_migration` | advanced_reasoning | `APPROVAL_REQUIRED` | antigravity : gemini-4-hydrogen-high (shown, not approved) | `--effort high` |
| refactoring / moderate / medium, mode `edit` | standard_implementation | `NO_ELIGIBLE_PROVIDER` + approval | — (edit not allowed by harness) | — |
| documentation / simple / low, `preferred_model=claude-sonnet-5-5-medium` | economy | `DELEGATE` | antigravity : gemini-4-hydrogen-low; warning: preference not honoured (eligibility unconfirmed) | `--effort low` |
| missing `task_type` | — | `INVALID_TASK` (exit 2) | — | — |

`explain-route --text --discover --live-quota` for the complex backend task (discovery used only
`agent models`, `agy models`, `--help` and `agy usage --json`; no model was invoked):

```
Task demo-complex-backend: DELEGATE
Policy: advanced_reasoning — Complex or critical tasks, architecture and high-risk work: ...
Requirements: capabilities=['code_write', 'reasoning_strong'], effort=high (policy advanced_reasoning default), mode=analysis
Selected: antigravity:gemini-4-hydrogen-high, effort --effort high
  + has all required capabilities ['code_write', 'reasoning_strong']
  + availability 'available' (live (agy models))
  + lowest sufficient cost tier among eligible candidates ('premium')
  - rejected antigravity:gemini-4-hydrogen-medium: [missing_capabilities] lacks required capabilities ['reasoning_strong']
  - rejected cursor:auto: [missing_capabilities] lacks required capabilities ['reasoning_strong']
  - rejected cursor:gpt-5.3-codex: [subscription_eligibility_not_confirmed] ...
  - rejected claude_code:(all models): [provider_not_routable] Claude headless execution is disabled ...
Quota antigravity: min remaining 0.996... (next reset 2026-12-09T18:44:42Z)
Quota cursor: unknown — Cursor Agent CLI exposes no usage/quota command; remaining quota is unknown
```

Run `route` for the full JSON decision; every field is described in `docs/ROUTING.md` §2.

## 4. Configuration decisions (review these)

1. **Approved model subset.** The registry holds 6 of the 350 Cursor ids and all 4 Antigravity
   ids; 8 of these 10 are enabled. All are already in the Phase 4A `verified_models` and were
   re-confirmed with `agent models` / `agy models` today.
   * Enabled: `gemini-4-hydrogen-{low,medium,high}`, plus Cursor `auto`, `composer-2.5`,
     `gpt-5.3-codex`, `claude-sonnet-5-5-medium` and `gemini-3.5-flash`.
   * Disabled initially: `gemini-4-hydrogen-xhigh` (shares the Gemini quota) and
     `composer-2.5-fast` (unknown cost tier).
2. **Subscription eligibility, confirmed only where there is local evidence:**
   * All Antigravity models: agy authenticates only through the Google AI Pro account,
     reports subscription quota buckets for "Gemini Models", and has no API-key mode.
   * Cursor `auto`: the Phase 4A live smoke test ran on the CLI default ("Auto") under a
     verified Pro tier with Bedrock off. This assumes usage-based spending is off in the
     Cursor dashboard.
   * **All other Cursor models: `unconfirmed`**, so they are never routed. Whether they draw
     on the Pro allowance cannot be checked locally.
3. **Capability tags and cost tiers are operator assessments.** They are not discovered
   facts or benchmarks, and each record is marked `"assessment": {"source":
   "operator_configuration", "reviewed_by_user": false}`. The router never derives them from
   model names. **`security_analysis` is deliberately assigned to no confirmed model**, so
   security reviews currently return `NO_ELIGIBLE_PROVIDER` and stay with the orchestrator.
   This is the conservative default; change it only after your own assessment.
4. **Provider preference `antigravity` before `cursor`.** Antigravity's quota is observable,
   so the quota policy can protect it; Cursor's is unknown. Change this in
   `routing_policies.json` or per project.
5. **Quota threshold 10%** (`min_remaining_fraction: 0.1`). Below it, low-risk policies move
   to the next candidate and record why; `advanced_reasoning` and `security_critical`
   return `APPROVAL_REQUIRED` instead.
6. **Direct execution:** all `trivial` tasks, plus `simple` `shell_operation`/`exploration`
   tasks, at risk ≤ medium with no sensitive operations.
7. **Approval triggers:**
   * `critical` risk
   * any sensitive operation (production infrastructure, destructive, DB migration,
     security-sensitive change, credential handling)
   * `edit` mode
   * keyword-classified tasks above low-risk simple work
8. **Effort mapping:**
   * Task `maximum` maps to agy `max`. agy's `xhigh` and `none` are not part of the task
     vocabulary.
   * Cursor has no `--effort` flag, so the decision states "not applied" rather than
     passing anything.
9. **Live data is opt-in.** `--discover` (listing commands) and `--live-quota`
   (`agy usage --json`) never invoke a model. By default routing starts no processes at all.
10. **Approval is not grantable through the router in Phase 4B.** There is no
    `approval_granted` field, so neither an agent nor a task file can self-approve. An
    approval workflow is future work.

## 5. Known limitations

* **The keyword classifier is crude by design.** For example, "Add a docstring to
  parse_config" is suggested as `documentation / moderate / medium`, because unknown scope
  defaults to more work, not less. It is advisory only.
* **Registry availability is a snapshot (2026-12-09) unless `--discover` is used.** A model
  Cursor withdraws later stays "available" in the snapshot. The Phase 4A execution layer
  still re-checks the live list before running anything.
* **Cursor and Claude quota are unknown**, and stay unknown. They are reported and warned,
  never estimated. `harness_logged_usage` shows only reported token history.
* **Antigravity quota is per group ("Gemini Models"), not per model.** All four agy models
  share it, so one threshold applies to all of them.
* **The `reset_time` reported by agy can be in the past** (observed `2026-12-09T18:44:42Z`).
  It is passed through unchanged; staleness handling is Phase 4C.
* **Relevant-file checks are lexical only.** No files are read, so symlinks are not resolved.
* **No delegation command yet.** A `DELEGATE` decision is not executed automatically; the
  orchestrator still calls `ProviderAdapter.execute` (Phase 4A API) with the selected
  model and effort.
* **Phase 4C hooks are interfaces only:** `QuotaSource` for manual snapshots and reset
  timestamps, and `ProviderStateGate` for cooldowns and circuit breakers. Bounded fallback
  is not implemented.

## 6. Blockers and required actions

1. **Phase 4A billing blocker (`ANTHROPIC_API_KEY`) appears resolved in this session.**
   * The variable is absent from this session's environment.
   * `doctor --provider claude_code` reports `authMethod: claude.ai`, `subscriptionType: pro`,
     no `apiKeySource`, and `overall: ok`.
   * Re-check with `doctor` whenever you launch from a different terminal or launcher.
2. **Your decision is needed to confirm Cursor model eligibility.** Until you confirm (from
   the Cursor dashboard) which models are included in Pro, only Cursor `auto` is routable.
   See `docs/ROUTING.md` §5.
3. **Your review is needed for capability tags and cost tiers** in
   `config/model_registry.json`, especially whether any model should carry
   `security_analysis`.
4. **Account-level overage settings** (Claude extra usage, Cursor usage-based spending,
   Google credits) still cannot be verified locally. This is unchanged from Phase 4A.

There are no technical blockers. All deliverables are complete and the full suite passes.

## 7. Restrictions honoured

* No MCP integration, OmniRoute, plugins or skills.
* No automatic fallback: `automatic_fallback: false` is a fixed guarantee, and blockers say
  `fallback: none`.
* No autonomous file modification: `edit` mode is never routable.
* No paid API execution and no new dependencies.
* No application repositories modified, and no credentials touched.
* Claude headless stays disabled: the 4A flag is still `false`, and the router refuses
  Claude regardless of that flag.
* No live model calls in this phase.
* Nothing committed to git (consistent with Phase 4A).

## 8. Files

New:
```
orchestrator/routing/__init__.py, schema.py, policy.py, registry.py, quota.py, engine.py,
                     classifier.py, context.py
config/model_registry.json, config/routing_policies.json
docs/ROUTING.md
tests/test_routing.py, tests/test_routing_cli.py, tests/routing_fixtures.py,
tests/fakes/routing_policies.json
PHASE4B_IMPLEMENTATION_REPORT.md
```
Modified (additive; Phase 4A behaviour unchanged):
```
orchestrator/cli.py        five new subcommands; existing commands untouched
orchestrator/config.py     `routing` section in defaults + validation
orchestrator/__init__.py   version 0.4.0a1 → 0.4.0b1
config/orchestrator.json, config/orchestrator.example.json   `routing` paths
README.md, docs/ARCHITECTURE.md
```
