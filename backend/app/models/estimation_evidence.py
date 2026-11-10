"""Estimation evidence tables (alembic 0011): frozen baselines, content-addressed artifacts, run traces, audit events.

Immutability is enforced here, in a ``before_update`` listener per model, so no service path can rewrite evidence.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import LargeBinary, Text, UniqueConstraint, event, inspect, select
from sqlmodel import Column, Field, SQLModel


class ImmutablePayloadError(ValueError):
    """An update tried to change a payload that is immutable after insert."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def changed_attrs(target, names=None) -> list[str]:
    """Names of mapped attributes with pending changes (restricted to ``names`` when given)."""
    state = inspect(target)
    pool = names if names is not None else [a.key for a in state.mapper.column_attrs]
    return [n for n in pool if state.attrs[n].history.has_changes()]


class EstimateBaseline(SQLModel, table=True):
    """One reviewed, versioned statement of what is being estimated. Frozen baselines are immutable (see listener)."""

    __tablename__ = "estimate_baseline"
    __table_args__ = (UniqueConstraint("proposal_id", "revision", name="uq_estimate_baseline_revision"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    revision: int = 1
    status: str = "working"  # working | reviewed | frozen | superseded
    purpose: str = "indicative"  # indicative | budget | commitment
    maturity: str
    validity_conditions: str = ""
    owner: str = ""
    boundary: str = ""
    exclusions_json: str = "[]"
    currency: str = "USD"
    definition_snapshot_id: UUID | None = Field(default=None, foreign_key="proposaldefinitionsnapshot.id",
                                                ondelete="SET NULL")
    definition_hash: str = ""
    requirements_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    requirements_sha256: str = ""
    canonical_sha256: str | None = None
    supersedes_id: UUID | None = Field(default=None, foreign_key="estimate_baseline.id", ondelete="SET NULL")
    version: int = 1  # optimistic concurrency
    created_at: datetime = Field(default_factory=_now)
    frozen_at: datetime | None = None


class EstimationArtifact(SQLModel, table=True):
    """Content-addressed bytes (sha256 is the key); never updated."""

    __tablename__ = "estimation_artifact"

    sha256: str = Field(primary_key=True)
    name: str
    content: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    created_at: datetime = Field(default_factory=_now)


class EngineRunTrace(SQLModel, table=True):
    __tablename__ = "engine_run_trace"

    run_id: UUID = Field(foreign_key="engine_run.id", ondelete="CASCADE", primary_key=True)
    nodes_json: str = Field(sa_column=Column(Text, nullable=False))
    sha256: str
    node_count: int = 0


class EstimateAuditEvent(SQLModel, table=True):
    __tablename__ = "estimate_audit_event"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    entity: str  # baseline | run | offer | check | comparison
    entity_id: str
    action: str
    channel: str = "system"  # ui | mcp | system
    actor_verified: bool = False
    detail_json: str = "{}"
    created_at: datetime = Field(default_factory=_now)


@event.listens_for(EstimationArtifact, "before_update")
def _artifact_is_immutable(mapper, connection, target) -> None:
    raise ImmutablePayloadError("estimation artifacts are immutable; store new content under its own sha256")


@event.listens_for(EstimateBaseline, "before_update")
def _frozen_baseline_is_immutable(mapper, connection, target) -> None:
    table = EstimateBaseline.__table__  # the stored status is the truth: an attribute set without a load has no old value
    old_status = connection.execute(select(table.c.status).where(table.c.id == target.id)).scalar_one_or_none()
    if old_status not in ("frozen", "superseded"):
        return
    changed = set(changed_attrs(target))
    if old_status == "superseded" and changed:
        raise ImmutablePayloadError("a superseded baseline cannot be changed")
    if changed - {"status", "version"}:
        raise ImmutablePayloadError(
            f"a frozen baseline may only change status and version, not {sorted(changed - {'status', 'version'})}")
    if "status" in changed and target.status != "superseded":
        raise ImmutablePayloadError("a frozen baseline can only move to superseded")
