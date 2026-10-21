from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class CrossExamination(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    inconsistencies_json: str = "[]"
    missing_information_json: str = "[]"
    assumptions_json: str = "[]"
    risks_json: str = "[]"
    clarifying_questions_json: str = "[]"
    confidence_score: float = 0
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    proposal: Optional["Proposal"] = Relationship(back_populates="cross_examinations")


class PainChainAnalysis(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    surface_pain_json: str = "[]"
    operational_pain_json: str = "[]"
    financial_pain_json: str = "[]"
    strategic_pain_json: str = "[]"
    emotional_pain_json: str = "[]"
    decision_pain_json: str = "[]"
    root_causes_json: str = "[]"
    pain_to_solution_map_json: str = "[]"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    proposal: Optional["Proposal"] = Relationship(back_populates="pain_chains")
