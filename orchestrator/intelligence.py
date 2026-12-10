"""Phase 4F.5.2: cached provider discovery, refresh scheduling and model availability.

Everything here comes from read-only CLI commands (version, status, model listing, usage) or from
the outcome of tasks that were going to run anyway. No inference is ever started to probe a model,
and nothing is inferred from a model's name or from token counts.

This module never makes a model more permitted than the operator registry, quota gate and circuit
breakers already do: discovery can only withdraw a model, and availability states are reporting.

Observations are cached in the existing ``facts`` table so that concurrent MCP calls and processes
share them. Refreshes are single-flight (a lease row), so many callers cause one subprocess.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import replace
from typing import Any, Callable, Iterable

from .circuit import BLK_AUTH, BLK_TRANSIENT
from .clock import iso, parse_ts
from .failures import FailureKind
from .quota.manager import FRESH, QuotaManager
from .redaction import redact
from .routing.registry import ModelRecord, ModelRegistry

AVAILABLE = "AVAILABLE"
AVAILABLE_UNMETERED = "AVAILABLE_UNMETERED"      # recently succeeded, remaining quota unmeasurable; NOT unlimited
UNKNOWN = "UNKNOWN"
QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
RATE_LIMITED = "RATE_LIMITED"
AUTH_REQUIRED = "AUTH_REQUIRED"
BILLING_BLOCKED = "BILLING_BLOCKED"
UNSUPPORTED = "UNSUPPORTED"

AUTH_TTL_S = 900.0
CATALOG_TTL_S = 3600.0
REFRESH_TIMEOUT_S = 60.0
UNMETERED_WINDOW_S = 86400.0
EXTERNAL_PROVIDERS = ("cursor", "antigravity")


# ---------------------------------------------------------------------------- cache helpers
def _load(quota: QuotaManager, key: str) -> tuple[dict[str, Any] | None, float | None]:
    """(cached JSON, age in seconds)."""
    f = quota.get_fact(key)
    if not f:
        return None, None
    return json.loads(f["value"]), (quota.clock.now() - parse_ts(f["observed_at"])).total_seconds()


def _store(quota: QuotaManager, key: str, value: dict[str, Any], source: str) -> None:
    quota.set_fact(key, json.dumps(value, sort_keys=True), source)


def account(quota: QuotaManager, provider: str) -> dict[str, Any] | None:
    """The cached login/billing observation, only while it is within the authentication TTL."""
    value, age = _load(quota, f"account:{provider}")
    return value if value is not None and age <= AUTH_TTL_S else None


def catalog(quota: QuotaManager, provider: str) -> dict[str, Any] | None:
    return _load(quota, f"catalog:{provider}")[0]


def note_outcome(quota: QuotaManager, provider: str, model_id: str, kind: FailureKind | None) -> None:
    """Record what a real task showed about one model (never called for probes: there are none)."""
    key = f"model_status:{provider}:{model_id}"
    value = _load(quota, key)[0] or {}
    now = iso(quota.clock.now())
    if kind is None:
        value["last_success_at"] = now
    else:
        value.update(last_rejection_at=now, last_rejection=kind.value)
    _store(quota, key, value, "task execution")
    if kind == FailureKind.AUTHENTICATION_FAILURE:
        quota.delete_fact(f"account:{provider}")


# ---------------------------------------------------------------------------- refresh scheduling
class Refresher:
    def __init__(self, config, runtime, adapter_factory: Callable[[str], Any]):
        self.config, self.rt, self.quota = config, runtime, runtime.quota
        self.factory = adapter_factory

    def ensure(self, providers: Iterable[str]) -> None:
        """Refresh whatever is stale for these providers. A failure leaves the old (stale) evidence."""
        for p in providers:
            if p not in EXTERNAL_PROVIDERS or not self.config.providers[p].enabled:
                continue
            self._once(f"account:{p}", lambda: account(self.quota, p) is not None, lambda: self._check_account(p))
            self._once(f"catalog:{p}", lambda: self._catalog_fresh(p), lambda: self._check_catalog(p))
            if self.quota.live_groups(p):
                self._once(f"quota:{p}", lambda: self._quota_fresh(p), lambda: self._check_quota(p))

    def _catalog_fresh(self, provider: str) -> bool:
        age = _load(self.quota, f"catalog:{provider}")[1]
        return age is not None and age <= CATALOG_TTL_S

    def _quota_fresh(self, provider: str) -> bool:
        return all(w.freshness_status == FRESH for g in self.quota.live_groups(provider)
                   for w in self.quota.evaluate_group(g.id).windows)

    def _check_account(self, p: str) -> None:
        health = self.factory(p).health_check()
        billing = health.get("billing") or {}
        previous = _load(self.quota, f"account:{p}")[0]
        if previous and previous.get("version") != health.get("version"):
            self.quota.delete_fact(f"catalog:{p}")              # a CLI update may change the model list
        if (health.get("authenticated") is True and billing.get("verdict") == "subscription"
                and self.rt.circuits.recover_auth(p)):
            self.quota.delete_fact(f"catalog:{p}")              # re-discover; quota is rechecked after this
        _store(self.quota, f"account:{p}", {"verdict": billing.get("verdict", "unknown"), "plan": billing.get("plan"),
                                            "authenticated": health.get("authenticated"),
                                            "version": health.get("version")}, "provider status commands")
        usage = health.get("quota")
        if isinstance(usage, dict) and usage.get("groups"):      # the health check already ran the usage command
            self.quota.fetchers[p] = lambda: usage
            self.quota.refresh_live(p)

    def _check_catalog(self, p: str) -> None:
        listing = self.factory(p).list_models()
        if not listing.get("supported"):
            return                                              # a failed listing removes nothing
        now = iso(self.quota.clock.now())
        models = (catalog(self.quota, p) or {}).get("models", {})
        listed = {m["id"]: m.get("label") for m in listing["models"]}
        for mid, label in listed.items():
            entry = models.setdefault(mid, {"first_seen": now})
            entry.update(label=label, listed=True, removed_at=None)
        for mid, entry in models.items():
            if mid not in listed:
                entry.update(listed=False, removed_at=entry.get("removed_at") or now)
        _store(self.quota, f"catalog:{p}", {"models": models, "discovered_at": now,
                                            "source": listing.get("source")}, "provider model listing")

    def _check_quota(self, p: str) -> None:
        self.quota.fetchers[p] = lambda: self.factory(p).get_usage()
        self.quota.refresh_live(p)

    def _once(self, key: str, is_fresh: Callable[[], bool], work: Callable[[], None]) -> None:
        """Single-flight across threads and processes, bounded by the refresh timeout."""
        if is_fresh():
            return
        owner = uuid.uuid4().hex
        lease, done = f"lease:{key}", f"attempt:{key}"
        before = self.quota.get_fact(done)
        deadline = time.monotonic() + REFRESH_TIMEOUT_S
        while not self._acquire(lease, owner):
            if time.monotonic() > deadline:
                return
            time.sleep(0.05)
        try:
            after = self.quota.get_fact(done)
            if is_fresh() or (after and after != before):       # someone else did it while we waited
                return
            try:
                work()
            except Exception as exc:                            # never abort routing because a query failed
                _store(self.quota, f"refresh_error:{key}", {"error": redact(f"{type(exc).__name__}: {exc}")[:200]},
                       "refresh")
            finally:
                self.quota.set_fact(done, owner, "refresh")
        finally:
            self.quota.delete_fact(lease)

    def _acquire(self, lease: str, owner: str) -> bool:
        with self.quota.db.tx() as c:
            row = c.execute("SELECT value FROM facts WHERE key=?", (lease,)).fetchone()
            if row and json.loads(row["value"])["until"] > time.time():
                return False
            c.execute("INSERT OR REPLACE INTO facts(key, value, observed_at, source) VALUES (?,?,?,?)",
                      (lease, json.dumps({"owner": owner, "until": time.time() + 2 * REFRESH_TIMEOUT_S}),
                       iso(self.quota.clock.now()), "lease"))
        return True


# ---------------------------------------------------------------------------- registry overlay
def withdraw_removed(registry: ModelRegistry, quota: QuotaManager) -> ModelRegistry:
    """Mark registered models the cached listing no longer offers as unavailable (no subprocess).

    Restrict-only: nothing is ever added or re-enabled from discovery.
    """
    for i, m in enumerate(registry.models):
        cat = catalog(quota, m.provider)
        if cat and not (cat["models"].get(m.model_id) or {}).get("listed"):
            registry.models[i] = replace(m, availability_status="unavailable",
                                         availability_source=f"live listing {cat.get('discovered_at')}")
    return registry


def plan_mode_verified(model: ModelRecord, plan: Any) -> bool:
    return bool(model.plan_routing) and str(plan or "").strip().lower() in model.plan_routing["plans"]


def bind_routing_modes(registry: ModelRegistry, quota: QuotaManager) -> ModelRegistry:
    """Bind a routing-mode model (Cursor ``auto``) to its one quota pool, but only while a fresh
    login check shows a subscription on a plan with that single billing mode. Otherwise the
    operator registry's ambiguous record stands and the quota gate blocks it."""
    for i, m in enumerate(registry.models):
        if not m.plan_routing:
            continue
        acct = account(quota, m.provider)
        if acct and acct.get("verdict") == "subscription" and plan_mode_verified(m, acct.get("plan")):
            registry.models[i] = replace(m, quota_group_ids=tuple(m.plan_routing["quota_group_ids"]),
                                         quota_consumption_policy="shared_group",
                                         billing_class=m.plan_routing["billing_class"])
    return registry


# ---------------------------------------------------------------------------- availability
def availability(model: ModelRecord, runtime) -> dict[str, Any]:
    """Evidence-based state of one registered model, with the timestamps behind it."""
    quota = runtime.quota
    acct = account(quota, model.provider)
    cat = catalog(quota, model.provider) or {}
    seen = _load(quota, f"model_status:{model.provider}:{model.model_id}")[0] or {}
    groups = [quota.evaluate_group(g) for g in model.quota_group_ids if g in quota.config.groups]
    blocks = runtime.circuits.check(model.provider, model.model_id, model.quota_group_ids)
    success = seen.get("last_success_at")

    if model.availability_status == "unavailable" or any(b["blocker"] == "invalid_model" for b in blocks):
        state, why = UNSUPPORTED, "not listed by the CLI, or rejected as an invalid model"
    elif model.subscription_eligibility != "confirmed" or model.billing_class == "routing_ambiguous":
        state, why = BILLING_BLOCKED, "subscription eligibility or billing mode is not established"
    elif (acct and acct.get("verdict") == "unauthenticated") or any(b["blocker"] == BLK_AUTH for b in blocks):
        state, why = AUTH_REQUIRED, "the provider login must be renewed"
    elif any(g.blocking for g in groups) or any(b["blocker"] in ("quota", "quota_ambiguous") for b in blocks):
        state, why = QUOTA_EXHAUSTED, "; ".join(r for g in groups for r in g.reasons) or "quota circuit open"
    elif acct and acct.get("verdict") not in ("subscription", "quota_exhausted"):
        state, why = BILLING_BLOCKED, f"billing verdict {acct.get('verdict')}"
    elif any(b["blocker"] == BLK_TRANSIENT for b in blocks) and seen.get("last_rejection") == "RATE_LIMITED":
        state, why = RATE_LIMITED, "temporary rate limit; bounded cooldown"
    elif groups and all(g.availability_status == "available" for g in groups):
        state, why = AVAILABLE, "fresh quota evidence"
    elif success and (quota.clock.now() - parse_ts(success)).total_seconds() <= UNMETERED_WINDOW_S:
        state, why = AVAILABLE_UNMETERED, "recent successful task; remaining quota cannot be measured"
    else:
        state, why = UNKNOWN, "no current evidence"
    entry = cat.get("models", {}).get(model.model_id) or {}
    return {"state": state, "evidence": why, "listed": entry.get("listed"),
            "last_discovered_at": cat.get("discovered_at"), "last_success_at": success,
            "last_rejection_at": seen.get("last_rejection_at"), "last_rejection": seen.get("last_rejection")}
