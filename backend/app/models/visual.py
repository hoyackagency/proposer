"""WS5 visuals: per-proposal slots, generated candidates and art-direction requests."""

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProposalVisualSlot(SQLModel, table=True):
    """The owner's choices for one slot: the current scene and caption, the picked candidate, skip."""

    __tablename__ = "proposal_visual_slot"
    __table_args__ = (UniqueConstraint("proposal_id", "slot", name="uq_proposal_visual_slot"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    slot: str
    scene: str | None = None
    caption: str | None = None
    approved_candidate_id: UUID | None = None
    # Who made the pick: owner (the UI) | agent (an explicit MCP pick) | judge (the cover judge); None with no pick.
    # Only a judge pick is ever replaced automatically.
    picked_by: str | None = None
    # The owner's last own action on the slot (UI regenerate, scene edit, pick or clear); the retry budget counts from it.
    owner_reset_at: datetime | None = None
    skipped: bool = False
    updated_at: datetime = Field(default_factory=_now)

    proposal: Optional["Proposal"] = Relationship(back_populates="visual_slots")


class ProposalVisualCandidate(SQLModel, table=True):
    """One generated image. Rows are never overwritten; the newest two per slot are shown first."""

    __tablename__ = "proposal_visual_candidate"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    slot: str = Field(index=True)
    scene: str
    prompt: str
    model: str
    resolution: str
    aspect_ratio: str
    seed: int
    status: str = Field(default="queued", index=True)  # queued | submitted | ready | failed
    # The candidates one queue_candidates call queued together share a batch id; rows from before 0010 have none.
    batch_id: UUID | None = Field(default=None, index=True)
    comfy_prompt_id: str | None = None
    attempts: int = 0
    error: str | None = None
    next_poll_at: datetime | None = None
    original_file: str | None = None
    print_file: str | None = None
    preview_file: str | None = None
    width: int | None = None
    height: int | None = None
    created_at: datetime = Field(default_factory=_now)
    submitted_at: datetime | None = None
    completed_at: datetime | None = None

    proposal: Optional["Proposal"] = Relationship(back_populates="visual_candidates")


class ProposalVisualRequest(SQLModel, table=True):
    """One art-direction step: scenes for these slots, then candidates are queued."""

    __tablename__ = "proposal_visual_request"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    slots_json: str = "[]"
    status: str = Field(default="queued", index=True)  # queued | writing | done | failed
    attempts: int = 0
    error: str | None = None
    draft_run_id: UUID | None = None  # the writer run whose draft the scenes came from (the spec's draft_id)
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None

    proposal: Optional["Proposal"] = Relationship(back_populates="visual_requests")

    @property
    def slots(self) -> list[str]:
        return list(json.loads(self.slots_json or "[]"))


class ProposalVisualJudgement(SQLModel, table=True):
    """The cover judge's verdict on one settled batch: picked | rejected | failed | skipped (pending | running while
    claimed). One row per batch; a crash mid-call leaves an expiring lease, so the batch is judged again."""

    __tablename__ = "proposal_visual_judgement"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    slot: str
    batch_id: UUID = Field(unique=True)
    status: str = Field(default="pending", index=True)  # pending | running | picked | rejected | failed | skipped
    candidate_ids_json: str = "[]"  # the ready candidates in the order they were sent (oldest first)
    index: int | None = None  # the picked position in candidate_ids_json
    candidate_id: UUID | None = None
    reason: str | None = None
    revised_scene: str | None = None
    retry_number: int = 0  # 0 for a first batch, then 1, 2 for retries
    error: str | None = None
    profile: str | None = None
    model: str | None = None
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None

    @property
    def candidate_ids(self) -> list[str]:
        return list(json.loads(self.candidate_ids_json or "[]"))


class CoverJudgeState(SQLModel, table=True):
    """One row (id 1): the judge cut-off. Only proposals created at or after since_at are judged; with no row, none is."""

    __tablename__ = "cover_judge_state"

    id: int = Field(default=1, primary_key=True)
    since_at: datetime
