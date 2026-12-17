"""Lane life cycle: learn a draft from the shadow week, edit it, and approve it with the owner's TOTP.

Approval order matters: the draft is compiled and validated against the real policies first, then marked approved in
the store, then swapped into the gate's entity store in one assignment. A lane that fails validation is never marked
approved, and the gate keeps enforcing the previous lane.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from kavach.gateway.entities import Lane, PrincipalRecord
from kavach.gateway.service import GatewayService
from kavach.lanes.card import lane_card
from kavach.lanes.compiler import LaneCompileError, compile_lane
from kavach.lanes.features import compute_features
from kavach.lanes.fitter import fit_lane
from kavach.lanes.records import OrderRecord
from kavach.lanes.store import LaneStore, LaneVersion
from kavach.lanes.templates import TEMPLATES


class LaneError(ValueError):
    """A lane action was refused. ``status`` and ``code`` are what the HTTP routes answer."""

    status = 400
    code = "LANE_INVALID"


class LaneNotFound(LaneError):
    status = 404
    code = "LANE_NOT_FOUND"


class OwnerCodeInvalid(LaneError):
    status = 403
    code = "TOTP_INVALID"


class LaneConflict(LaneError):
    status = 409
    code = "LANE_CONFLICT"


def learn_draft(
    principal: PrincipalRecord, records: Sequence[OrderRecord], *, cap: int | None = None
) -> tuple[Lane, str, dict[str, Any]]:
    """A lane from a key's history, or its archetype template when it has none. The day-loss cap is the owner's
    number (the current lane's unless ``cap`` overrides it); it is never learned."""
    day_loss_cap = principal.lane.day_loss_cap_inr if cap is None else cap
    if not records:
        template = TEMPLATES.get(principal.archetype, TEMPLATES["trend_follower"])
        return template.model_copy(update={"day_loss_cap_inr": day_loss_cap}), "template", {"orders": 0}
    fitted = fit_lane(compute_features(records), day_loss_cap_inr=day_loss_cap, archetype=principal.archetype)
    return fitted.lane, fitted.source, fitted.evidence


def bootstrap_lanes(store: LaneStore, principals: Iterable[PrincipalRecord]) -> list[PrincipalRecord]:
    """At start-up: the approved lane of every principal (a first run stores each seed lane as approved v1)."""
    records = []
    for principal in principals:
        approved = store.approved(principal.id)
        # Upgrade only the original demo seed. Leave owner approvals and pending drafts alone.
        old_fleet_seed = (
            principal.id == "fleet"
            and approved is not None
            and approved.version == 1
            and approved.source == approved.approved_by == "seed"
            and approved.lane == principal.lane.model_copy(update={"max_size": 500})
            and store.latest(principal.id) == approved
        )
        if approved is None or old_fleet_seed:
            draft = store.save_draft(principal.id, principal.lane, source="seed")
            approved = store.approve(principal.id, draft.version, approved_by="seed")
        records.append(compile_lane(principal, approved.lane, version=approved.version))
    return records


class LaneService:
    def __init__(
        self,
        store: LaneStore,
        gateway: GatewayService,
        *,
        sources: Mapping[str, Callable[[], Sequence[OrderRecord]]],
    ) -> None:
        self.store = store
        self._gateway = gateway
        self._sources = dict(sources)

    @property
    def gateway(self) -> GatewayService:
        return self._gateway

    def _principal(self, key: str) -> PrincipalRecord:
        principal = self._gateway.store.principal(key)
        if principal is None:
            raise LaneNotFound(f"unknown key {key}")
        return principal

    def _latest(self, key: str) -> LaneVersion:
        latest = self.store.latest(key)
        if latest is None:
            raise LaneNotFound(f"no lane for {key}")
        return latest

    def overview(self) -> list[dict[str, Any]]:
        rows = []
        for key in self.store.keys():
            approved, latest = self.store.approved(key), self.store.latest(key)
            rows.append(
                {
                    "key": key,
                    "approved_version": approved.version if approved else None,
                    "latest_version": latest.version if latest else None,
                    "pending": bool(latest and approved and latest.version > approved.version),
                }
            )
        return rows

    def card(self, key: str) -> dict[str, Any]:
        return lane_card(self._latest(key), approved=self.store.approved(key))

    def learn(self, key: str) -> LaneVersion:
        """A new draft from the key's shadow week (or its archetype template when the key is quiet)."""
        principal = self._principal(key)
        source = self._sources.get(key)
        lane, origin, evidence = learn_draft(principal, list(source()) if source else [])
        return self.store.save_draft(key, lane, source=origin, evidence=evidence)

    def ensure_learned_draft(self, key: str) -> LaneVersion | None:
        """On a first run, put a learned draft on the card so the owner can approve it."""
        if self._gateway.store.principal(key) is None:
            return None
        if any(v.source in ("learned", "template") for v in self.store.history(key)):
            return None
        return self.learn(key)

    def edit(self, key: str, changes: Mapping[str, Any]) -> LaneVersion:
        """A new draft from the latest version with ``changes`` (tighten or widen); it needs approval to apply."""
        self._principal(key)
        unknown = set(changes) - set(Lane.model_fields)
        if unknown:
            raise LaneError(f"unknown lane fields: {sorted(unknown)}")
        latest = self._latest(key)
        try:
            lane = Lane.model_validate({**latest.lane.model_dump(), **changes})
        except ValidationError as exc:
            first = exc.errors()[0]
            raise LaneError(f"invalid lane edit: {'.'.join(map(str, first['loc']))}: {first['msg']}") from exc
        return self.store.save_draft(key, lane, source="edit", evidence=latest.evidence)

    def approve(self, key: str, version: int, *, code: str | None, approved_by: str = "owner") -> PrincipalRecord:
        if not self._gateway.verify_owner_code(code):
            raise OwnerCodeInvalid("invalid TOTP code")
        return self.apply_approved(key, version, approved_by=approved_by)

    def apply_approved(self, key: str, version: int, *, approved_by: str) -> PrincipalRecord:
        """Validate, record the approval, and swap the lane into the gate (no TOTP check: callers do that)."""
        principal = self._principal(key)
        draft = self.store.get(key, version)
        if draft is None:
            raise LaneNotFound(f"no version {version} for {key}")
        if draft.status == "superseded":
            raise LaneConflict(f"{key} v{version} was superseded; edit the current lane and approve that draft")
        try:
            record = compile_lane(principal, draft.lane, version=version)  # validate before anything is recorded
        except LaneCompileError as exc:
            raise LaneError(str(exc)) from exc
        self.store.approve(key, version, approved_by=approved_by)
        self._gateway.store.upsert_principal(record)
        self._gateway.bus.publish(
            "approval", {"kind": "lane", "principal": key, "version": version, "status": "approved", "by": approved_by}
        )
        return record
