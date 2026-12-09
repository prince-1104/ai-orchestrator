# Routing (Phase 4B) — usage guide

The router recommends **who should do a task** (the orchestrator itself, or an external
provider/model/effort), using only local configuration. It never calls a model, never
executes the task, and never consumes subscription quota.

```
python -m orchestrator classify "<objective>"          # keyword suggestion (low confidence)
python -m orchestrator route        <task>             # structured decision (JSON)
python -m orchestrator explain-route <task> [--text]   # decision + step-by-step explanation
python -m orchestrator routing-policy [--policy NAME] [--full]
python -m orchestrator validate-config [--project-config FILE]
```

Exit codes: `0` = `DELEGATE` / `DIRECT_EXECUTION` / ok · `1` = `APPROVAL_REQUIRED` /
`NO_ELIGIBLE_PROVIDER` · `2` = invalid task or configuration error.

## 1. Describe the task

The master orchestrator classifies the task semantically and passes a task spec, either as
a JSON file (`--task task.json`, or `--task -` for stdin) or as inline flags.

```json
{
  "task_id": "orders-pagination-1",
  "objective": "Add cursor-based pagination to GET /orders",
  "task_type": "backend",
  "complexity": "moderate",
  "risk_level": "medium",
  "required_capabilities": ["code_read"],
  "recommended_effort": "medium",
  "execution_mode": "analysis",
  "relevant_files": ["api/orders.py", "tests/test_orders.py"],
  "acceptance_criteria": ["existing tests pass", "page size capped at 100"],
  "workspace": "C:/Users/me/projects/shop",
  "preferred_provider": null,
  "preferred_model": null,
  "sensitive_operations": [],
  "classification_source": "orchestrator"
}
```

| Field | Values |
|---|---|
| `task_type` | `exploration documentation backend frontend refactoring testing debugging architecture security_review code_review shell_operation` |
| `complexity` | `trivial simple moderate complex critical` |
| `risk_level` | `low medium high critical` |
| `recommended_effort` | `low medium high maximum` (optional; else the policy default) |
| `execution_mode` | `analysis` (read-only) or `edit`. `edit` is never auto-routable in Phase 4B. |
| `required_capabilities` | from `capability_vocabulary` in `config/routing_policies.json` |
| `sensitive_operations` | `production_infrastructure destructive_operation database_migration security_sensitive_change credential_handling` — each forces `APPROVAL_REQUIRED` |
| `classification_source` | `orchestrator` (default), `user`, or `keyword_suggestion` |

Validation is strict: unknown fields, unknown enum values, a bad `task_id`, or a
`relevant_files` entry outside the workspace all give `INVALID_TASK` with the reasons.

Inline equivalent:

```powershell
python -m orchestrator route --objective "Add cursor-based pagination to GET /orders" `
  --type backend --complexity moderate --risk medium --file api/orders.py `
  --criterion "page size capped at 100" --workspace C:\Users\me\projects\shop
```

## 2. Read the decision

| `decision_status` | Meaning |
|---|---|
| `DIRECT_EXECUTION` | Don't delegate. The orchestrator should do it with its own tools (reading a known file, listing a directory, searching for a symbol, running a predetermined command). This is a recommendation only. |
| `DELEGATE` | Use `selected_provider` / `selected_model` with `selected_effort`, in `execution_mode` (`analysis`). |
| `APPROVAL_REQUIRED` | A route may exist and is shown, but a policy requires explicit approval first. `approval_reasons` says why. |
| `NO_ELIGIBLE_PROVIDER` | No safe route. `blockers[0]` gives rejection counts and `next_steps`. No fallback is attempted. |
| `INVALID_TASK` | The task spec failed validation (`validation_errors`). |

Other fields: `selection_reasons`, `rejected_candidates` (each with stage, code and detail),
`alternative_candidates`, `quota_information`, `applicable_policy`, `warnings`,
`effective_requirements`, and `executed: false`. `explain-route` adds `trace`, the outcome of
each routing step.

`selected_effort` always says whether effort is **applied**:

```json
{"requested": "high", "applied": "high", "provider_value": "high", "flag": "--effort", "verified": "registry snapshot"}
{"requested": "high", "applied": null, "provider_value": null, "note": "cursor has no effort control; effort 'high' will not be passed"}
```

If a model has effort control but doesn't support the requested level, it's rejected with
`unsupported_effort`. The router never substitutes another level silently.

## 3. How a route is chosen

1. **Validate** the task, then select a policy. Policies are checked in `evaluation_order`
   (strictest first) and the first match wins:
   `security_critical` → `advanced_reasoning` → `standard_implementation` → `economy` (catch-all).
2. **Delegation needed?** `trivial` tasks, and `simple` `shell_operation`/`exploration` tasks,
   at risk ≤ `medium` and with no sensitive operations, give `DIRECT_EXECUTION`.
3. **Availability:** the provider must be routable and enabled. The model must be enabled,
   `available`, in the harness `verified_models`, and allowed by any project or policy allowlist.
4. **Capabilities:** the model must have the task's capabilities, plus the task type's
   requirements, plus the policy's `min_capabilities`.
5. **Subscription eligibility** must be `confirmed` (with evidence). `unconfirmed`, `unknown`
   and `excluded` are always rejected.
6. **Effort and mode:** the effort must be supported, and the mode must be allowed by the
   harness (only `analysis`).
7. **Cost:** the tier must be allowed by the policy. Within that, the lowest tier wins.
8. **Preferences:** a task's `preferred_model`/`preferred_provider` is ranked first, but only
   among candidates that already passed every filter. After that come the policy's or the
   global `provider_preferences`, then a stable name order.
9. **Quota:** if a provider's *known* remaining fraction is below
   `quota.min_remaining_fraction`, that candidate is skipped:
   * Low-risk policies: the next candidate is chosen and the reason is recorded.
   * `no_quota_downgrade` policies (`advanced_reasoning`, `security_critical`): the result is
     `APPROVAL_REQUIRED`, never a silent substitution.
   * Unknown quota never blocks. It is reported as `unknown`, with a warning.
10. **Decision.**

## 4. Opt-in live data (still no model invocation)

* `--discover` refreshes availability from `agent models` / `agy models`, and refreshes the
  accepted effort values from `--help`. Configured fields (tags, tiers, eligibility) are
  never changed by discovery.
* `--live-quota` reads `agy usage --json`. Cursor and Claude have no usage command, so their
  quota stays `unknown`.

Each provider's `quota_information` also includes `harness_logged_usage`. This is the
token consumption the providers reported in `logs/usage.jsonl` (Phase 4A). It is
history, not a remaining balance.

## 5. Configuration

* `config/model_registry.json` — one record per model.
  * **configured:** `capability_tags`, `relative_cost_tier`, `supported_efforts`, `enabled`,
    `subscription_eligibility` and `eligibility_evidence`, and `assessment` (provenance).
  * **discovered:** `availability` (status, source command, date, label).

  The router never infers quality or cost from a model's name. Unknown cost tier means not
  routable.
* `config/routing_policies.json` — vocabulary, cost tiers, task-type requirements, direct-execution
  rules, approval rules, provider preferences, quota threshold, and the four policies.
  `global_restrictions` are fixed:

  ```json
  {"subscription_only": true, "require_confirmed_subscription_eligibility": true,
   "automatic_fallback": false, "autonomous_file_modification": false, "claude_headless_routing": false}
  ```
* `config/orchestrator.json` → `routing.registry_path` / `routing.policies_path`.

### Confirming a model's subscription eligibility

Edit its record in `config/model_registry.json`:

```json
"subscription_eligibility": "confirmed",
"eligibility_evidence": "Cursor dashboard on 2026-12-10 shows Composer 2.5 included in Pro; usage-based spending is off"
```

Then run `python -m orchestrator validate-config`. A `confirmed` record without evidence is
rejected.

### Project-level overrides (`--project-config FILE`)

An override may only **tighten** policy:

```json
{
  "schema_version": 1,
  "provider_preferences": ["cursor", "antigravity"],
  "disabled_providers": [],
  "disabled_models": ["antigravity:gemini-4-hydrogen-low"],
  "allowed_models": ["antigravity:gemini-4-hydrogen-medium", "antigravity:gemini-4-hydrogen-high", "cursor:auto"],
  "task_type_requirements": {"backend": ["test_design"]},
  "quota": {"min_remaining_fraction": 0.25},
  "policies": {
    "standard_implementation": {"allowed_cost_tiers": ["standard"], "min_capabilities": ["test_design"],
                                "requires_approval": true, "default_effort": "high"}
  }
}
```

Rejected with an explicit error:
* Global restrictions: `global_restrictions`, `subscription_only`.
* Registry contents: `models`, `subscription_eligibility`.
* Global rules: `approval`, `direct_execution`, `evaluation_order`, `cost_tiers`, `capability_vocabulary`.
* Policy changes: adding cost tiers, relaxing `requires_approval` / `no_quota_downgrade` /
  `require_effort_control`, lowering `default_effort` or the quota threshold, changing
  `match_any`, or adding policies.

## 6. Keyword classifier

`classify` matches keywords only. Its output is always `authoritative: false` with
`confidence` `low` or `none`, and a draft task carrying
`classification_source: "keyword_suggestion"`. Risky words raise the suggested risk.
The router gives `APPROVAL_REQUIRED` for any keyword-classified task that is not low-risk
and trivial/simple. The orchestrator must confirm the classification, then set
`classification_source` to `orchestrator`.

## 7. Phase 4C (implemented)

Phase 4C activates both hooks below when the registry sets `quota_groups_enforced` (the shipped registry does): the router
consults `QuotaGate` (quota groups, bands, freshness, ambiguous Auto) and `CircuitGate` (persistent breakers), and exposes
`ordered_candidates` and `quota_groups` in the decision. `route` stays recommendation-only. See
[QUOTA_MANAGEMENT.md](QUOTA_MANAGEMENT.md). The text below describes the original 4B extension points.

* `routing/quota.py`:
  * `QuotaSource`: implement a manual-snapshot source with reset timestamps.
  * `ProviderStateGate`: implement cooldowns and circuit breakers. The engine already
    rejects a candidate whose gate returns a reason (`provider_state_blocked`).
* The router never falls back: `blockers[].fallback` is always `"none: automatic fallback is disabled"`. (Phase 4C's
  analysis-only fallback lives in the coordinator, not the router.)
