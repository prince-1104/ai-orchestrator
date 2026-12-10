"""Quota-group-aware candidate assessment used by the router (deterministic, no LLM).

For one registry model the gate looks at *every quota group the model draws from* and
returns one of:

``verified``        fresh evidence for every group; capacity band decides what may run
``unknown_bounded`` no evidence at all; only allowed with operator-confirmed overage
                    protection, and only under a conservative local request budget
``stale``           evidence exists but is too old; allowed only after operator review
``blocked``         exhausted/latched group, ambiguous Auto routing, a band that reserves
                    the capacity for important work, expired trial, unknown group, ...

Stale or unknown data is never read as 0% *or* 100%.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..quota.manager import (BAND_BLOCK_ROUTINE, BAND_BLOCKED, BAND_ECONOMICAL, BAND_NORMAL, BAND_RESERVE,
                             BAND_SHIFT, GroupState, QuotaManager, band_for)
from .registry import ModelRecord

VERIFIED, UNKNOWN_BOUNDED, STALE, BLOCKED = "verified", "unknown_bounded", "stale", "blocked"
BAND_ORDER = {BAND_NORMAL: 0, BAND_ECONOMICAL: 1, BAND_SHIFT: 2, BAND_RESERVE: 3, BAND_BLOCK_ROUTINE: 4,
              None: 5, BAND_BLOCKED: 6}
# What the coordinator can actually request from the Cursor CLI: it has no routing-mode flag.
CLI_REQUESTED_ROUTING_MODE = "auto_unspecified"


@dataclass
class QuotaAssessment:
    status: str
    code: str | None = None
    detail: str = ""
    effective_remaining: float | None = None
    effective_group: str | None = None
    band: str | None = None
    penalty: int = 0
    requires_approval: bool = False
    approval_reason: str | None = None
    groups: list[str] = field(default_factory=list)
    snapshot_refs: list[int] = field(default_factory=list)
    unknown_quota: bool = False
    group_summaries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.status == BLOCKED

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "code": self.code, "detail": self.detail,
                "effective_remaining_percentage": (None if self.effective_remaining is None
                                                   else round(self.effective_remaining * 100, 2)),
                "effective_constraint_group": self.effective_group, "routing_band": self.band,
                "requires_approval": self.requires_approval, "quota_groups": self.groups,
                "quota_snapshot_refs": self.snapshot_refs, "unknown_quota": self.unknown_quota}


class QuotaGate:
    def __init__(self, manager: QuotaManager):
        self.manager = manager

    def _blocked(self, code: str, detail: str, model: ModelRecord, states: list[GroupState] | None = None
                 ) -> QuotaAssessment:
        states = states or []
        return QuotaAssessment(status=BLOCKED, code=code, detail=detail, groups=list(model.quota_group_ids),
                               snapshot_refs=[r for s in states for r in s.snapshot_refs],
                               band=BAND_BLOCKED if states and any(s.blocking for s in states) else None,
                               group_summaries=[s.to_dict() for s in states])

    def assess(self, model: ModelRecord, important: bool) -> QuotaAssessment:
        mgr = self.manager
        trial = mgr.trial_status(model.provider)
        if trial.get("expired"):
            return self._blocked("subscription_trial_expired",
                                 f"operator-recorded trial for {model.provider} expired on {trial['expiry_date']}", model)
        if model.quota_consumption_policy == "depends_on_routing_mode":
            if CLI_REQUESTED_ROUTING_MODE not in model.verified_first_party_modes:
                return self._blocked(
                    "auto_routing_ambiguous",
                    f"{model.model_id} bills against whichever pool its routing mode selects "
                    f"(groups {list(model.quota_group_ids)}); the installed CLI cannot request a verified "
                    "first-party billing mode, so ambiguous Auto routing stays blocked", model)
        if model.plan_routing and not mgr.overage_confirmed(model.provider):
            return self._blocked("routing_mode_requires_overage_confirmation",
                                 f"{model.model_id} needs operator-confirmed overage protection for {model.provider}",
                                 model)
        if not model.quota_group_ids:
            states: list[GroupState] = []
        else:
            states = []
            for gid in model.quota_group_ids:
                if gid not in mgr.config.groups:
                    return self._blocked("unknown_quota_group",
                                         f"model references quota group {gid!r} that is not configured", model)
                st = mgr.evaluate_group(gid)
                if not st.agent_capacity:
                    return self._blocked("group_not_agent_capacity",
                                         f"quota group {gid} is {st.kind}: it is not Agent CLI inference capacity", model)
                states.append(st)

        blocking = [s for s in states if s.blocking]
        if blocking:
            why = "; ".join(f"{s.group}: {'; '.join(s.reasons) or 'exhausted'}" for s in blocking)
            return self._blocked("quota_group_exhausted", f"exhausted quota group(s) "
                                 f"{[s.group for s in blocking]} ({why})", model, states)

        fresh = [s for s in states if s.availability_status == "available" and s.effective_remaining is not None]
        eff = min((s.effective_remaining for s in fresh), default=None)
        eff_group = min(fresh, key=lambda s: (s.effective_remaining, s.group)).group if fresh else None
        band = band_for(eff, mgr.config.thresholds)
        base = dict(effective_remaining=eff, effective_group=eff_group, band=band, groups=list(model.quota_group_ids),
                    snapshot_refs=[r for s in states for r in s.snapshot_refs],
                    group_summaries=[s.to_dict() for s in states])

        def blocked_by_band() -> QuotaAssessment | None:
            if band == BAND_RESERVE and not important:
                return QuotaAssessment(status=BLOCKED, code="quota_reserved_for_important",
                                       detail=f"{round(eff * 100, 1)}% remaining: capacity is reserved for important "
                                              "tasks", **base)
            if band == BAND_BLOCK_ROUTINE and not important:
                return QuotaAssessment(status=BLOCKED, code="quota_routine_blocked",
                                       detail=f"{round(eff * 100, 1)}% remaining: routine delegation is blocked", **base)
            return None

        if (b := blocked_by_band()) is not None:
            return b
        unverified = [s for s in states if s.availability_status != "available"] if states else []
        approval = None
        if band == BAND_BLOCK_ROUTINE:   # important task at <=5%
            approval = f"only {round(eff * 100, 1)}% of {eff_group} remains; an important task needs explicit approval"
        if unverified or not states:
            stale = [s for s in unverified if s.availability_status == "stale"]
            # A group with no read-only usage command can only age. Treat an aged positive reading as
            # unknown (never as fresh): bounded and overage-protected, unless it was already low.
            last = [w.remaining_percentage / 100 for s in stale for w in s.windows if w.remaining_percentage is not None]
            if stale and (mgr.live_groups(model.provider) or not last or not mgr.overage_confirmed(model.provider)
                          or min(last) <= mgr.config.thresholds["shift_above"]):
                return QuotaAssessment(
                    status=STALE, code="quota_evidence_stale", penalty=3, requires_approval=True,
                    approval_reason=f"quota evidence for {[s.group for s in stale]} is stale; use a verified "
                                    "alternative or have the operator review", detail="; ".join(
                                        r for s in stale for r in s.reasons), **base)
            if not mgr.overage_confirmed(model.provider):
                return QuotaAssessment(
                    status=BLOCKED, code="unknown_quota_requires_overage_confirmation",
                    detail=f"remaining quota is unknown and account-level overage protection for {model.provider} "
                           "has not been confirmed by the operator", **base)
            return QuotaAssessment(status=UNKNOWN_BOUNDED, code="quota_unknown", penalty=2, unknown_quota=True,
                                   requires_approval=approval is not None, approval_reason=approval,
                                   detail="quota unknown; bounded by the conservative unknown-quota request budget",
                                   **base)
        penalty = 1 if (band == BAND_SHIFT and not important) else 0
        return QuotaAssessment(status=VERIFIED, penalty=penalty, requires_approval=approval is not None,
                               approval_reason=approval, detail=f"band {band}", **base)

    def provider_summary(self, provider: str) -> dict[str, Any]:
        """Provider-level view for ``quota_information``: known only if an agent group is fresh."""
        states = [self.manager.evaluate_group(g.id) for g in self.manager.config.groups.values()
                  if g.provider == provider and g.agent_capacity]
        fresh = [s for s in states if s.effective_remaining is not None]
        if not fresh:
            return {"provider": provider, "status": "unknown", "remaining": "unknown", "source": "quota groups",
                    "reason": "no fresh quota evidence for any agent-capacity group"}
        return {"provider": provider, "status": "known", "source": "quota groups",
                "min_remaining_fraction": min(s.effective_remaining for s in fresh),
                "exhausted": any(s.blocking for s in states), "next_reset": "see quota_groups",
                "groups": {s.group: (None if s.effective_remaining is None else round(s.effective_remaining * 100, 2))
                           for s in states}}
