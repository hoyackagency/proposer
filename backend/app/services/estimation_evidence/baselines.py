"""Estimate baselines (BOE-01, BOE-02, BOE-06): working -> reviewed -> frozen -> superseded.

A frozen baseline carries a canonical sha256 over what it states; the caller previews that hash and sends it back
to freeze, so a baseline cannot be frozen on content the caller has not seen.
"""

import json
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlmodel import Session, select

from app.estimation.canonical import canonical_json, sha256_of
from app.models.estimation_evidence import EstimateBaseline
from app.models.proposal import Proposal
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services.engine_pricing import ConflictError
from app.services.engine_runs.schemas import RequirementInput
from app.services.estimation_evidence.audit import record_event


class BaselineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Literal["indicative", "budget", "commitment"]
    maturity: str = Field(min_length=1)
    validity_conditions: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    boundary: str = Field(min_length=1)
    exclusions: list[str] = []
    currency: str = "USD"
    definition_snapshot_id: UUID
    requirements: list[RequirementInput] = Field(min_length=1)

    @field_validator("currency")
    @classmethod
    def three_letters(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("currency must be three upper-case letters")
        return value

    @model_validator(mode="after")
    def unique_requirement_ids(self):
        ids = [r.requirement.r_id for r in self.requirements]
        if len(set(ids)) != len(ids):
            raise ValueError("requirements repeat an r_id")
        return self


def _now() -> datetime:
    return datetime.now(timezone.utc)


def get_baseline(session: Session, proposal_id: UUID, baseline_id: UUID) -> EstimateBaseline:
    baseline = session.get(EstimateBaseline, baseline_id)
    if baseline is None or baseline.proposal_id != proposal_id:
        raise LookupError("Baseline not found")
    return baseline


def list_baselines(session: Session, proposal_id: UUID) -> list[EstimateBaseline]:
    return list(session.exec(select(EstimateBaseline).where(EstimateBaseline.proposal_id == proposal_id)
                             .order_by(EstimateBaseline.revision)).all())


def preview_hash(baseline: EstimateBaseline) -> str:
    """The canonical sha256 freeze would write for this baseline right now."""
    return sha256_of({
        "purpose": baseline.purpose,
        "maturity": baseline.maturity,
        "validity_conditions": baseline.validity_conditions,
        "owner": baseline.owner,
        "boundary": baseline.boundary,
        "exclusions": json.loads(baseline.exclusions_json),
        "currency": baseline.currency,
        "definition_snapshot_id": str(baseline.definition_snapshot_id),
        "definition_hash": baseline.definition_hash,
        "requirements_sha256": baseline.requirements_sha256,
        "revision": baseline.revision,
    })


def _build(session: Session, proposal_id: UUID, data: BaselineInput, revision: int,
           supersedes_id: UUID | None = None) -> EstimateBaseline:
    if session.get(Proposal, proposal_id) is None:
        raise LookupError("Proposal not found")
    snapshot = session.get(ProposalDefinitionSnapshot, data.definition_snapshot_id)
    if snapshot is None or snapshot.proposal_id != proposal_id:
        raise LookupError("Definition snapshot not found")
    dumps = [r.model_dump(mode="json") for r in data.requirements]
    return EstimateBaseline(
        proposal_id=proposal_id, revision=revision, status="working", purpose=data.purpose, maturity=data.maturity,
        validity_conditions=data.validity_conditions, owner=data.owner, boundary=data.boundary,
        exclusions_json=canonical_json(data.exclusions), currency=data.currency,
        definition_snapshot_id=snapshot.id, definition_hash=snapshot.definition_hash,
        requirements_json=canonical_json(dumps), requirements_sha256=sha256_of(dumps), supersedes_id=supersedes_id)


def _next_revision(session: Session, proposal_id: UUID) -> int:
    revisions = session.exec(select(EstimateBaseline.revision).where(EstimateBaseline.proposal_id == proposal_id)).all()
    return max(revisions, default=0) + 1


def create_baseline(session: Session, proposal_id: UUID, data: BaselineInput, channel: str) -> EstimateBaseline:
    baseline = _build(session, proposal_id, data, _next_revision(session, proposal_id))
    session.add(baseline)
    session.commit()
    session.refresh(baseline)
    record_event(session, proposal_id, "baseline", baseline.id, "create", channel,
                 {"revision": baseline.revision, "purpose": baseline.purpose})
    return baseline


def review_baseline(session: Session, proposal_id: UUID, baseline_id: UUID, expected_version: int,
                    channel: str) -> EstimateBaseline:
    baseline = get_baseline(session, proposal_id, baseline_id)
    if baseline.version != expected_version:
        raise ConflictError(f"The baseline changed; current_version is {baseline.version}")
    if baseline.status != "working":
        raise ConflictError(f"Only a working baseline can be reviewed; this one is {baseline.status}")
    baseline.status = "reviewed"
    baseline.version += 1
    session.add(baseline)
    session.commit()
    session.refresh(baseline)
    record_event(session, proposal_id, "baseline", baseline.id, "review", channel, {"version": baseline.version})
    return baseline


def freeze_baseline(session: Session, proposal_id: UUID, baseline_id: UUID, expected_sha256: str,
                    channel: str) -> EstimateBaseline:
    baseline = get_baseline(session, proposal_id, baseline_id)
    if baseline.status not in ("working", "reviewed"):
        raise ConflictError(f"Only a working or reviewed baseline can be frozen; this one is {baseline.status}")
    current = preview_hash(baseline)
    if expected_sha256 != current:
        raise ConflictError(f"The baseline changed; current_sha256 is {current}")
    baseline.status = "frozen"
    baseline.canonical_sha256 = current
    baseline.frozen_at = _now()
    baseline.version += 1
    session.add(baseline)
    session.commit()
    session.refresh(baseline)
    record_event(session, proposal_id, "baseline", baseline.id, "freeze", channel,
                 {"canonical_sha256": current, "revision": baseline.revision})
    return baseline


def supersede_baseline(session: Session, proposal_id: UUID, baseline_id: UUID, data: BaselineInput,
                       channel: str) -> EstimateBaseline:
    old = get_baseline(session, proposal_id, baseline_id)
    if old.status != "frozen":
        raise ConflictError(f"Only a frozen baseline can be superseded; this one is {old.status}")
    new = _build(session, proposal_id, data, _next_revision(session, proposal_id), supersedes_id=old.id)
    old.status = "superseded"
    old.version += 1
    session.add(old)
    session.add(new)
    session.commit()
    session.refresh(new)
    record_event(session, proposal_id, "baseline", old.id, "supersede", channel, {"superseded_by": str(new.id)})
    record_event(session, proposal_id, "baseline", new.id, "create", channel,
                 {"revision": new.revision, "purpose": new.purpose, "supersedes": str(old.id)})
    return new
