"""Persistent circuit breakers at provider, quota-group and model scope.

States: CLOSED -> OPEN -> HALF_OPEN -> CLOSED. State lives in SQLite, time comes from an
injectable clock.

Only *transient* failures use the timed cooldown/half-open cycle. Every other blocker is a
restriction that a cooldown must never lift:

========================  =====================================================================
blocker                   released by
========================  =====================================================================
transient                 cooldown expiry -> HALF_OPEN -> one successful probe
quota (group)             a fresh snapshot, observed after the failure, showing quota > 0%
quota_ambiguous           operator evidence (provider-level; scope could not be identified)
auth                      successful re-verification of the provider's subscription login
billing                   successful re-verification (fail closed; no fallback within provider)
invalid_model             operator reset / model re-discovery (affects that model only)
========================  =====================================================================

A manual reset never overrides subscription eligibility or an exhausted quota group.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from .clock import Clock, SystemClock, iso, parse_ts
from .failures import FailureKind
from .quota.manager import QuotaManager
from .state import StateDB

CLOSED, OPEN, HALF_OPEN = "CLOSED", "OPEN", "HALF_OPEN"
PROVIDER, GROUP, MODEL = "provider", "group", "model"

BLK_TRANSIENT, BLK_QUOTA, BLK_QUOTA_AMBIGUOUS = "transient", "quota", "quota_ambiguous"
BLK_AUTH, BLK_BILLING, BLK_INVALID_MODEL = "auth", "billing", "invalid_model"


@dataclass(frozen=True)
class CircuitSettings:
    failure_threshold: int = 3
    transient_cooldown_s: float = 300.0
    observation_window_s: float = 900.0
    half_open_probes: int = 1
    probe_stale_s: float = 900.0
    max_rate_limit_cooldown_s: float = 3600.0      # a provider's retry hint is honoured only up to this


class ProbeUnavailable(Exception):
    pass


def model_scope_id(provider: str, model_id: str) -> str:
    return f"{provider}:{model_id}"


class CircuitStore:
    def __init__(self, db: StateDB, clock: Clock | None = None, settings: CircuitSettings | None = None,
                 quota: QuotaManager | None = None):
        self.db = db
        self.clock = clock or SystemClock()
        self.s = settings or CircuitSettings()
        self.quota = quota

    # ---------------------------------------------------------------- internals
    def _row(self, c, scope_type: str, scope_id: str):
        return c.execute("SELECT * FROM circuits WHERE scope_type=? AND scope_id=?", (scope_type, scope_id)).fetchone()

    def _put(self, c, scope_type: str, scope_id: str, **f: Any) -> None:
        row = self._row(c, scope_type, scope_id)
        cur = dict(row) if row else {"scope_type": scope_type, "scope_id": scope_id, "state": CLOSED,
                                     "failures_json": "[]", "opened_at": None, "open_until": None, "blocker": None,
                                     "reason": None, "probe_owner": None, "probe_started_at": None}
        cur.update(f)
        cur["updated_at"] = iso(self.clock.now())
        cols = ["scope_type", "scope_id", "state", "failures_json", "opened_at", "open_until", "blocker", "reason",
                "probe_owner", "probe_started_at", "updated_at"]
        c.execute(f"INSERT OR REPLACE INTO circuits({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                  [cur[k] for k in cols])

    def _latched(self, c, group: str) -> bool:
        return c.execute("SELECT 1 FROM quota_latch WHERE quota_group=?", (group,)).fetchone() is not None

    def _advance(self, c, row) -> dict[str, Any]:
        """Return the row with time-driven transitions applied (and persisted)."""
        d = dict(row)
        now = self.clock.now()
        if d["state"] == OPEN and d["blocker"] == BLK_TRANSIENT and d["open_until"] \
                and now >= parse_ts(d["open_until"]):
            self._put(c, d["scope_type"], d["scope_id"], state=HALF_OPEN, probe_owner=None, probe_started_at=None)
            d.update(state=HALF_OPEN, probe_owner=None, probe_started_at=None)
        if d["state"] == OPEN and d["blocker"] == BLK_QUOTA and d["scope_type"] == GROUP \
                and not self._latched(c, d["scope_id"]):
            # The quota latch was released by fresh evidence; the circuit follows it.
            self._put(c, GROUP, d["scope_id"], state=CLOSED, blocker=None, reason=None, opened_at=None, open_until=None)
            d.update(state=CLOSED, blocker=None, reason=None)
        if d["state"] == HALF_OPEN and d["probe_owner"] and d["probe_started_at"] \
                and (now - parse_ts(d["probe_started_at"])).total_seconds() > self.s.probe_stale_s:
            self._put(c, d["scope_type"], d["scope_id"], probe_owner=None, probe_started_at=None)
            d.update(probe_owner=None, probe_started_at=None)   # a crashed probe frees its slot
        return d

    def _scopes(self, provider: str, model_id: str | None, groups: Iterable[str]) -> list[tuple[str, str]]:
        out = [(PROVIDER, provider)]
        out += [(GROUP, g) for g in groups]
        if model_id:
            out.append((MODEL, model_scope_id(provider, model_id)))
        return out

    # ---------------------------------------------------------------- queries
    def check(self, provider: str, model_id: str | None, groups: Iterable[str] = ()) -> list[dict[str, Any]]:
        """Blocking circuits for a candidate. HALF_OPEN with a free probe slot is not blocking."""
        blocks = []
        with self.db.tx() as c:
            for st, sid in self._scopes(provider, model_id, groups):
                row = self._row(c, st, sid)
                if row is None:
                    continue
                d = self._advance(c, row)
                if d["state"] == OPEN:
                    blocks.append({"scope": f"{st}:{sid}", "state": OPEN, "blocker": d["blocker"],
                                   "reason": d["reason"], "retry_at": d["open_until"]})
                elif d["state"] == HALF_OPEN and d["probe_owner"]:
                    blocks.append({"scope": f"{st}:{sid}", "state": HALF_OPEN, "blocker": "probe_in_flight",
                                   "reason": "half-open probe already in flight", "retry_at": None})
        return blocks

    def half_open_scopes(self, provider: str, model_id: str | None, groups: Iterable[str] = ()) -> list[str]:
        with self.db.tx() as c:
            out = []
            for st, sid in self._scopes(provider, model_id, groups):
                row = self._row(c, st, sid)
                if row is not None and self._advance(c, row)["state"] == HALF_OPEN:
                    out.append(f"{st}:{sid}")
        return out

    def status(self) -> list[dict[str, Any]]:
        with self.db.tx() as c:
            rows = [self._advance(c, r) for r in c.execute("SELECT * FROM circuits ORDER BY scope_type, scope_id")]
        out = []
        for d in rows:
            d["failures_in_window"] = len(self._recent(d["failures_json"]))
            d.pop("failures_json", None)
            out.append(d)
        return out

    def _recent(self, failures_json: str) -> list[str]:
        cutoff = self.clock.now() - timedelta(seconds=self.s.observation_window_s)
        return [t for t in json.loads(failures_json or "[]") if parse_ts(t) >= cutoff]

    # ---------------------------------------------------------------- probes
    def acquire_probes(self, provider: str, model_id: str | None, groups: Iterable[str], owner: str) -> list[str]:
        """Atomically take the single half-open probe slot on every HALF_OPEN scope."""
        held = []
        with self.db.tx() as c:
            for st, sid in self._scopes(provider, model_id, groups):
                row = self._row(c, st, sid)
                if row is None:
                    continue
                d = self._advance(c, row)
                if d["state"] == OPEN:
                    raise ProbeUnavailable(f"{st}:{sid} is OPEN ({d['blocker']})")
                if d["state"] == HALF_OPEN:
                    if d["probe_owner"] and d["probe_owner"] != owner:
                        raise ProbeUnavailable(f"{st}:{sid} already has a probe in flight")
                    self._put(c, st, sid, probe_owner=owner, probe_started_at=iso(self.clock.now()))
                    held.append(f"{st}:{sid}")
        return held

    def release_probes(self, held: Iterable[str], owner: str) -> None:
        with self.db.tx() as c:
            for scope in held:
                st, _, sid = scope.partition(":")
                row = self._row(c, st, sid)
                if row is not None and row["state"] == HALF_OPEN and row["probe_owner"] == owner:
                    self._put(c, st, sid, probe_owner=None, probe_started_at=None)

    # ---------------------------------------------------------------- recording outcomes
    def record_success(self, provider: str, model_id: str | None, groups: Iterable[str] = ()) -> None:
        with self.db.tx() as c:
            for st, sid in self._scopes(provider, model_id, groups):
                row = self._row(c, st, sid)
                if row is None:
                    continue
                d = self._advance(c, row)
                if d["state"] == HALF_OPEN:
                    self._put(c, st, sid, state=CLOSED, failures_json="[]", blocker=None, reason=None,
                              opened_at=None, open_until=None, probe_owner=None, probe_started_at=None)
                elif d["state"] == CLOSED and d["failures_json"] != "[]":
                    self._put(c, st, sid, failures_json="[]")   # *consecutive* failures only

    def record_failure(self, kind: FailureKind, provider: str, model_id: str | None, groups: Iterable[str] = (),
                       detail: str = "", identified_groups: Iterable[str] | None = None,
                       retry_after_s: float | None = None, retry_at: str | None = None) -> dict[str, Any]:
        groups = list(groups)
        now = self.clock.now()
        effect: dict[str, Any] = {"kind": kind.value, "opened": []}
        with self.db.tx() as c:
            if kind == FailureKind.RATE_LIMITED:
                row = self._row(c, PROVIDER, provider)
                d = self._advance(c, row) if row else None
                if d and d["state"] == OPEN and d["blocker"] != BLK_TRANSIENT:
                    return effect                       # never turn a standing restriction into a timed one
                wait = retry_after_s
                if retry_at:
                    try:
                        wait = (parse_ts(retry_at) - now).total_seconds()
                    except ValueError:
                        wait = None
                if wait is None or wait <= 0:
                    wait = self.s.transient_cooldown_s
                until = iso(now + timedelta(seconds=min(wait, self.s.max_rate_limit_cooldown_s)))
                self._put(c, PROVIDER, provider, state=OPEN, opened_at=iso(now), open_until=until,
                          blocker=BLK_TRANSIENT, probe_owner=None, probe_started_at=None,
                          reason="temporary rate limit")
                effect["opened"].append(f"provider:{provider} until {until}")
            elif kind == FailureKind.TRANSIENT_NETWORK_FAILURE:
                row = self._row(c, PROVIDER, provider)
                d = self._advance(c, row) if row else None
                recent = self._recent(d["failures_json"]) if d else []
                recent.append(iso(now))
                if d and d["state"] == OPEN:
                    pass
                elif (d and d["state"] == HALF_OPEN) or len(recent) >= self.s.failure_threshold:
                    until = iso(now + timedelta(seconds=self.s.transient_cooldown_s))
                    self._put(c, PROVIDER, provider, state=OPEN, failures_json=json.dumps(recent), opened_at=iso(now),
                              open_until=until, blocker=BLK_TRANSIENT, probe_owner=None, probe_started_at=None,
                              reason=f"{len(recent)} consecutive transient failures: {detail[:120]}")
                    effect["opened"].append(f"provider:{provider} until {until}")
                else:
                    self._put(c, PROVIDER, provider, failures_json=json.dumps(recent))
                effect["consecutive_failures"] = len(recent)
            elif kind == FailureKind.QUOTA_EXHAUSTED:
                ident = list(identified_groups) if identified_groups is not None else []
                ambiguous = not ident
                targets = ident or groups
                effect["scope"] = "ambiguous" if ambiguous else "identified"
                effect["groups"] = list(targets)
                for g in targets:
                    self._put(c, GROUP, g, state=OPEN, opened_at=iso(now), open_until=None,
                              blocker=BLK_QUOTA, probe_owner=None, probe_started_at=None,
                              reason=("quota exhausted; scope ambiguous, all potentially affected groups blocked"
                                      if ambiguous else "quota exhausted for this group"))
                    c.execute("INSERT OR REPLACE INTO quota_latch(quota_group, window_type, latched_at, reason, "
                              "scope_ambiguous, evidence, reset_date) VALUES (?,?,?,?,?,?,NULL)",
                              (g, "*", iso(now), "provider reported quota exhaustion", 1 if ambiguous else 0,
                               "provider_failure"))
                    effect["opened"].append(f"group:{g}")
                if not targets:   # no quota group known for this model: block the provider, evidence required
                    self._put(c, PROVIDER, provider, state=OPEN, opened_at=iso(now), blocker=BLK_QUOTA_AMBIGUOUS,
                              reason="quota exhausted but the affected quota group is unknown", open_until=None)
                    effect["opened"].append(f"provider:{provider}")
            elif kind in (FailureKind.AUTHENTICATION_FAILURE, FailureKind.BILLING_AMBIGUITY):
                blk = BLK_AUTH if kind == FailureKind.AUTHENTICATION_FAILURE else BLK_BILLING
                row = self._row(c, PROVIDER, provider)
                if blk == BLK_AUTH and row is not None and row["state"] == OPEN \
                        and row["blocker"] in (BLK_BILLING, BLK_QUOTA_AMBIGUOUS):
                    return effect       # keep the restriction that a login recovery must not lift
                self._put(c, PROVIDER, provider, state=OPEN, opened_at=iso(now), open_until=None, blocker=blk,
                          probe_owner=None, probe_started_at=None,
                          reason=("authentication failed; re-verify the login" if blk == BLK_AUTH
                                  else "billing could not be verified; failing closed"))
                effect["opened"].append(f"provider:{provider}")
            elif kind == FailureKind.INVALID_MODEL and model_id:
                self._put(c, MODEL, model_scope_id(provider, model_id), state=OPEN, opened_at=iso(now), open_until=None,
                          blocker=BLK_INVALID_MODEL, reason="provider rejected this model id")
                effect["opened"].append(f"model:{model_scope_id(provider, model_id)}")
            # PERMISSION_DENIED, AMBIGUOUS_EXECUTION, WORKSPACE_MODIFIED: stop the task; no breaker state.
        return effect

    # ---------------------------------------------------------------- automatic recovery
    def recover_auth(self, provider: str) -> bool:
        """Close an authentication breaker, and nothing else, once a later status check has verified
        the subscription login. The wait stops a status command that still says "logged in" from
        reopening the provider straight after an execution was refused."""
        with self.db.tx() as c:
            row = self._row(c, PROVIDER, provider)
            if row is None or row["state"] != OPEN or row["blocker"] != BLK_AUTH or not row["opened_at"] \
                    or (self.clock.now() - parse_ts(row["opened_at"])).total_seconds() < self.s.transient_cooldown_s:
                return False
            self._put(c, PROVIDER, provider, state=CLOSED, failures_json="[]", blocker=None, reason=None,
                      opened_at=None, open_until=None, probe_owner=None, probe_started_at=None)
            return True

    # ---------------------------------------------------------------- manual reset
    def reset(self, scope_type: str, scope_id: str, *, reverified: bool = False,
              operator_evidence: str | None = None) -> dict[str, Any]:
        """Close a breaker if (and only if) its blocker permits it. Never overrides quota or billing."""
        with self.db.tx() as c:
            row = self._row(c, scope_type, scope_id)
            if row is None:
                return {"reset": False, "reason": "no circuit state recorded for this scope"}
            d = self._advance(c, row)
            if d["state"] == CLOSED:
                return {"reset": False, "reason": "already CLOSED"}
            blk = d["blocker"]
            if blk == BLK_QUOTA:
                if scope_type == GROUP and self._latched(c, scope_id):
                    return {"reset": False, "retained": "exhausted quota group",
                            "reason": "quota exhaustion is latched; record a fresh snapshot showing remaining quota"}
            if blk in (BLK_AUTH, BLK_BILLING) and not reverified:
                return {"reset": False, "retained": blk,
                        "reason": "re-verify the provider login/billing first (use --reverify); "
                                  "a manual reset cannot override this restriction"}
            if blk == BLK_QUOTA_AMBIGUOUS and not operator_evidence:
                return {"reset": False, "retained": blk,
                        "reason": "provide --operator-evidence describing reliable quota evidence"}
            self._put(c, scope_type, scope_id, state=CLOSED, failures_json="[]", blocker=None, reason=None,
                      opened_at=None, open_until=None, probe_owner=None, probe_started_at=None)
            return {"reset": True, "previous_blocker": blk,
                    "note": "reset does not change subscription eligibility or quota-group state"}


class CircuitGate:
    """Adapter for the router's ``ProviderStateGate`` hook."""

    def __init__(self, store: CircuitStore, registry):
        self.store, self.registry = store, registry

    def blocked_reason(self, provider: str, model_id: str) -> str | None:
        m = self.registry.get(provider, model_id)
        blocks = self.store.check(provider, model_id, m.quota_group_ids if m else ())
        if not blocks:
            return None
        return "; ".join(f"circuit {b['scope']} {b['state']} ({b['blocker']}: {b['reason']})" for b in blocks)
