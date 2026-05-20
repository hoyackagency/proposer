from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class QARecordCreate(BaseModel):
    section: str
    question_key: str
    question: str
    answer: str
    source: str = "interactive"
    confidence_score: float = 1.0


class QARecordRead(QARecordCreate):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    proposal_id: UUID
    created_at: datetime


class InterviewAnswer(BaseModel):
    answer: str
