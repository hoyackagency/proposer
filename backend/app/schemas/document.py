from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class GeneratedDocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    proposal_id: UUID
    document_type: str
    format: str
    storage_key: str
    filename: str
    version: str
    created_at: datetime
    created_by: str
    check_report: dict | None = None
    superseded_by: UUID | None = None
    # Made while the automatic review still ran, and the review then had changes: "Made before the review finished".
    # Said in the list of files only, never inside the client's file.
    before_review_end: bool = False
