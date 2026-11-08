"""Estimate baselines (BOE-01, BOE-02, BOE-06): working -> reviewed -> frozen -> superseded.

A frozen baseline carries a canonical sha256 over what it states; the caller previews that hash and sends it back
to freeze, so a baseline cannot be frozen on content the caller has not seen.
"""

import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.estimation.canonical import canonical_json, sha256_of
from app.models.estimation_evidence import EstimateBaseline
from app.models.proposal import Proposal
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services.engine_pricing import ConflictError
from app.services.engine_runs.schemas import Maturity, RequirementInput
from app.services.estimation_evidence.audit import record_event


MaturityState = Maturity.model_fields["state"].annotation  # one list of maturity states, owned by the engine input


class BaselineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: Literal["indicative", "budget", "commitment"]
    maturity: MaturityState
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


def bound_snapshot(session: Session, baseline: EstimateBaseline) -> ProposalDefinitionSnapshot:
    """The baseline's source snapshot, after re-hashing what the baseline and snapshot store (BOE-02/03).

    Raises ValueError when the stored requirements, the frozen canonical hash or the snapshot's definition hash no
    longer match their content (an out-of-band edit), or when the snapshot is gone."""
    from app.services.proposal_definition import definition_digest  # one definition-hash formula

    try:
        requirements_ok = sha256_of(json.loads(baseline.requirements_json)) == baseline.requirements_sha256
    except (TypeError, ValueError):
        requirements_ok = False
    if not requirements_ok:
        raise ValueError(f"baseline revision {baseline.revision}: its stored requirements no longer match "
                         "requirements_sha256")
    # Checked before the canonical hash: deleting the snapshot SET NULLs definition_snapshot_id, which is the cause.
    snapshot = (session.get(ProposalDefinitionSnapshot, baseline.definition_snapshot_id)
                if baseline.definition_snapshot_id else None)
    if snapshot is None:
        raise ValueError("the baseline's source snapshot is missing")
    try:
        canonical_ok = preview_hash(baseline) == baseline.canonical_sha256
    except (TypeError, ValueError):
        canonical_ok = False
    if not canonical_ok:
        raise ValueError(f"baseline revision {baseline.revision}: its content no longer matches its frozen "
                         "canonical_sha256")
    try:
        definition_ok = definition_digest(snapshot.text, json.loads(snapshot.manifest_json)) == baseline.definition_hash
    except (TypeError, ValueError):
        definition_ok = False
    if not definition_ok:
        raise ValueError(f"baseline revision {baseline.revision}: its source snapshot no longer matches the "
                         "baseline's definition_hash")
    return snapshot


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


@contextmanager
def _atomic(session: Session):
    """One transaction for a state change and its audit event: both commit, or neither does."""
    try:
        yield
        session.commit()
    except IntegrityError as exc:  # a concurrent writer took the same revision number
        session.rollback()
        raise ConflictError("The baselines of this proposal changed; reload and retry") from exc
    except BaseException:
        session.rollback()
        raise


def _transition(session: Session, baseline: EstimateBaseline, expected_version: int, from_states: tuple[str, ...],
                **values) -> None:
    """Compare-and-set: the UPDATE only matches the version and state the caller saw (version is bumped here).

    Zero rows means another writer got there first; the error carries the current version.
    """
    result = session.execute(
        update(EstimateBaseline).where(EstimateBaseline.id == baseline.id,
                                       EstimateBaseline.version == expected_version,
                                       EstimateBaseline.status.in_(from_states))
        .values(version=expected_version + 1, **values).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.rollback()
        current = session.get(EstimateBaseline, baseline.id)
        session.refresh(current)
        raise ConflictError(f"The baseline changed; current_version is {current.version}, status is {current.status}")
    session.refresh(baseline)


def create_baseline(session: Session, proposal_id: UUID, data: BaselineInput, channel: str) -> EstimateBaseline:
    baseline = _build(session, proposal_id, data, _next_revision(session, proposal_id))
    with _atomic(session):
        session.add(baseline)
        record_event(session, proposal_id, "baseline", baseline.id, "create", channel,
                     {"revision": baseline.revision, "purpose": baseline.purpose})
    session.refresh(baseline)
    return baseline


def review_baseline(session: Session, proposal_id: UUID, baseline_id: UUID, expected_version: int,
                    channel: str) -> EstimateBaseline:
    baseline = get_baseline(session, proposal_id, baseline_id)
    if baseline.version != expected_version:
        raise ConflictError(f"The baseline changed; current_version is {baseline.version}")
    if baseline.status != "working":
        raise ConflictError(f"Only a working baseline can be reviewed; this one is {baseline.status}")
    with _atomic(session):
        _transition(session, baseline, expected_version, ("working",), status="reviewed")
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
    with _atomic(session):
        _transition(session, baseline, baseline.version, ("working", "reviewed"), status="frozen",
                    canonical_sha256=current, frozen_at=_now())
        record_event(session, proposal_id, "baseline", baseline.id, "freeze", channel,
                     {"canonical_sha256": current, "revision": baseline.revision})
    return baseline


def supersede_baseline(session: Session, proposal_id: UUID, baseline_id: UUID, data: BaselineInput,
                       channel: str) -> EstimateBaseline:
    old = get_baseline(session, proposal_id, baseline_id)
    if old.status != "frozen":
        raise ConflictError(f"Only a frozen baseline can be superseded; this one is {old.status}")
    new = _build(session, proposal_id, data, _next_revision(session, proposal_id), supersedes_id=old.id)
    with _atomic(session):
        _transition(session, old, old.version, ("frozen",), status="superseded")
        session.add(new)
        record_event(session, proposal_id, "baseline", old.id, "supersede", channel, {"superseded_by": str(new.id)})
        record_event(session, proposal_id, "baseline", new.id, "create", channel,
                     {"revision": new.revision, "purpose": new.purpose, "supersedes": str(old.id)})
    session.refresh(new)
    return new
