import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


class GeneratedDocument(SQLModel, table=True):
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", index=True)
    document_type: str = "proposal"
    format: str = Field(index=True)
    storage_key: str
    filename: str
    version: str = "1.0"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "Brandon Cross"
    check_report_json: str | None = None

    @property
    def check_report(self) -> dict | None:
        return json.loads(self.check_report_json) if self.check_report_json else None
