import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, text
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from app.models.proposal import Proposal


class GeneratedDocument(SQLModel, table=True):
    # One live row per file (WS15): before artifacts were immutable a re-export wrote over the same file, so 0006 marks
    # every older row on a file superseded by the newest; a superseded row's download answers 410.
    __table_args__ = (
        Index("uq_generateddocument_storage_key_live", "storage_key", unique=True,
              postgresql_where=text("superseded_by IS NULL"), sqlite_where=text("superseded_by IS NULL")),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    document_type: str = "proposal"
    format: str = Field(index=True)
    storage_key: str
    filename: str
    version: str = "1.0"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = ""  # the export's "Prepared by" name, set by export_check.gate.finish
    # TEXT, as the pre-Alembic ALTER added it (alembic/versions/0001_baseline.py).
    check_report_json: str | None = Field(default=None, sa_type=Text)
    # The row that wrote over this row's file; a logical reference, no foreign key (like ReviewPanel.base_run_id).
    superseded_by: UUID | None = Field(default=None, index=True)

    proposal: Optional["Proposal"] = Relationship(back_populates="documents")

    @property
    def check_report(self) -> dict | None:
        return json.loads(self.check_report_json) if self.check_report_json else None
