from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class QARecord(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    section: str
    question_key: str = Field(index=True)
    question: str
    answer: str
    source: str = "interactive"
    confidence_score: float = 1.0
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    proposal: Optional["Proposal"] = Relationship(back_populates="qa_records")
