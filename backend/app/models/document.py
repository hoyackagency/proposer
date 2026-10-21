import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlalchemy import Text
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class GeneratedDocument(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    document_type: str = "proposal"
    format: str = Field(index=True)
    storage_key: str
    filename: str
    version: str = "1.0"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "Brandon Cross"
    # TEXT, as the pre-Alembic ALTER added it (alembic/versions/0001_baseline.py).
    check_report_json: str | None = Field(default=None, sa_type=Text)

    proposal: Optional["Proposal"] = Relationship(back_populates="documents")

    @property
    def check_report(self) -> dict | None:
        return json.loads(self.check_report_json) if self.check_report_json else None
