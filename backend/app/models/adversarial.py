"""Durable panel, revision, job and attempt records; no inference secrets."""

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4
from sqlalchemy import UniqueConstraint
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


def now():
    return datetime.now(timezone.utc)


class ReviewPanel(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    base_run_id: UUID
    status: str = Field(default="queued", index=True)
    verdict: str = "BLOCKED"
    config_json: str
    request_json: str
    baseline_hash: str
    selected_round_id: UUID | None = None
    # The writer's master-revision run, when one was saved (kept under this name for the UI).
    selected_run_id: UUID | None = None
    # not_needed | applied | no_applicable_changes | failed | skipped; None while pending or
    # when no revision was attempted (stopped, changed, no valid reviews).
    revision_status: str | None = None
    reserved_tokens: int = 0
    tokens_used: int | None = None
    cost: float | None = None
    usage_complete: bool = True
    error: str | None = None
    cancel_requested: bool = False
    created_at: datetime = Field(default_factory=now)
    # When a worker first claimed the panel. max_duration_seconds counts from here, so time a
    # panel spends queued behind other panels never consumes its budget.
    started_at: datetime | None = None
    completed_at: datetime | None = None

    proposal: Optional["Proposal"] = Relationship(back_populates="review_panels")
    rounds: list["ReviewRound"] = Relationship(
        back_populates="panel", cascade_delete=True, passive_deletes=True)
    answer_passes: list["ReviewAnswerPass"] = Relationship(
        back_populates="panel", cascade_delete=True, passive_deletes=True)


class ReviewRound(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("panel_id", "number"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    panel_id: UUID = Field(foreign_key="reviewpanel.id", ondelete="CASCADE", index=True)
    number: int
    revision_id: str
    packet_json: str
    packet_hash: str
    content_hash: str
    draft_json: str
    expected_jobs: int
    status: str = "queued"
    verdict: str = "BLOCKED"
    score: float | None = None
    report_json: str = "{}"
    created_at: datetime = Field(default_factory=now)

    panel: Optional[ReviewPanel] = Relationship(back_populates="rounds")
    jobs: list["ReviewJob"] = Relationship(
        back_populates="round", cascade_delete=True, passive_deletes=True)
    findings: list["ReviewFinding"] = Relationship(
        back_populates="round", cascade_delete=True, passive_deletes=True)
    corrections: list["ReviewCorrection"] = Relationship(
        back_populates="round", cascade_delete=True, passive_deletes=True)
    answer_passes: list["ReviewAnswerPass"] = Relationship(
        back_populates="round", cascade_delete=True, passive_deletes=True)


class ReviewJob(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("round_id", "profile", "shot"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    round_id: UUID = Field(foreign_key="reviewround.id", ondelete="CASCADE", index=True)
    role: str
    profile: str
    expected_model: str
    shot: int
    dispatch_order: int = 0
    status: str = Field(default="queued", index=True)
    error: str | None = None

    round: Optional[ReviewRound] = Relationship(back_populates="jobs")
    attempts: list["ReviewAttempt"] = Relationship(
        back_populates="job", cascade_delete=True, passive_deletes=True)


class ReviewAttempt(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("job_id", "number"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    job_id: UUID = Field(foreign_key="reviewjob.id", ondelete="CASCADE", index=True)
    number: int
    status: str = "running"
    raw_response: str | None = None
    result_json: str | None = None
    metadata_json: str = "{}"
    effective_model: str | None = None
    tokens_used: int | None = None
    cost: float | None = None
    evidence_valid: bool = False
    error: str | None = None
    started_at: datetime = Field(default_factory=now)
    completed_at: datetime | None = None

    job: Optional[ReviewJob] = Relationship(back_populates="attempts")


class ReviewFinding(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("round_id", "stable_key"),)
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    round_id: UUID = Field(foreign_key="reviewround.id", ondelete="CASCADE", index=True)
    stable_key: str
    payload_json: str
    answer: str | None = None
    answered_at: datetime | None = None

    round: Optional[ReviewRound] = Relationship(back_populates="findings")


class ReviewLease(SQLModel, table=True):
    key: str = Field(primary_key=True)
    owner: str
    expires_at: float


class ReviewCorrection(SQLModel, table=True):
    """The single writer master revision for a panel's review round (audit + candidate)."""

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    round_id: UUID = Field(foreign_key="reviewround.id", ondelete="CASCADE", unique=True, index=True)
    status: str = "running"
    candidate_json: str | None = None
    correction_json: str | None = None
    tokens_used: int | None = None
    cost: float | None = None
    error: str | None = None
    started_at: datetime = Field(default_factory=now)
    completed_at: datetime | None = None

    round: Optional[ReviewRound] = Relationship(back_populates="corrections")


class ReviewDispatch(SQLModel, table=True):
    """Transactional outbox: one automatic review request per saved writer revision."""

    writer_run_id: UUID = Field(primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    panel_id: UUID | None = None
    status: str = Field(default="queued", index=True)
    error: str | None = None
    created_at: datetime = Field(default_factory=now)

    proposal: Optional["Proposal"] = Relationship(back_populates="review_dispatches")


class ReviewAnswerPass(SQLModel, table=True):
    """One writer pass that applies the owner's answers to a finished review's claims. A
    completed pass saves a new finalized draft (run_id); no_changes and failed save nothing."""

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    panel_id: UUID = Field(foreign_key="reviewpanel.id", ondelete="CASCADE", index=True)
    round_id: UUID = Field(foreign_key="reviewround.id", ondelete="CASCADE")
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    # The finalized draft the pass revises.
    base_run_id: UUID
    # queued | running | completed | no_changes | failed
    status: str = Field(default="queued", index=True)
    # The answers sent, canonical: {cluster_key: {"answer": text, "sha": sha256(text)[:16]}}.
    answers_json: str
    # The pass record, in the master revision record's shape (decisions per claim).
    record_json: str = "{}"
    run_id: UUID | None = None
    tokens_used: int | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=now)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    panel: Optional[ReviewPanel] = Relationship(back_populates="answer_passes")
    round: Optional[ReviewRound] = Relationship(back_populates="answer_passes")
    proposal: Optional["Proposal"] = Relationship(back_populates="review_answer_passes")
