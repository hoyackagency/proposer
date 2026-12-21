"""Request and response shapes for proposal sources and the definition preview."""

import json
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.models import ProposalSource


class ProposalSourceRead(BaseModel):
    id: UUID
    proposal_id: UUID
    kind: str
    title: str
    text: str
    chars: int
    revision: str
    service_id: str | None
    job_id: str | None
    attempt: int | None
    duration_seconds: float | None
    warnings: list[str]
    selected: bool
    position: int
    reviewed: bool
    reviewed_at: datetime | None
    archived: bool
    supersedes_id: UUID | None
    created_at: datetime

    @classmethod
    def from_row(cls, row: ProposalSource) -> "ProposalSourceRead":
        try:
            warnings = json.loads(row.warnings_json or "[]")
        except ValueError:
            warnings = []
        return cls(
            id=row.id, proposal_id=row.proposal_id, kind=row.kind, title=row.title, text=row.text,
            chars=len(row.text), revision=row.revision, service_id=row.service_id, job_id=row.job_id,
            attempt=row.attempt, duration_seconds=row.duration_seconds,
            warnings=[str(item) for item in warnings] if isinstance(warnings, list) else [],
            selected=row.selected, position=row.position, reviewed=row.reviewed_at is not None,
            reviewed_at=row.reviewed_at, archived=row.archived, supersedes_id=row.supersedes_id,
            created_at=row.created_at)


class EarlierInputResult(BaseModel):
    """POST /sources/earlier-input: adopted is false (and source null) when there was nothing left to move."""
    adopted: bool
    source: ProposalSourceRead | None = None


class NoteCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1)
    supersedes_id: UUID | None = None
    # None: the default (a new note starts selected, R9). False: text to review before it reaches the definition.
    selected: bool | None = None


class RecordingImport(BaseModel):
    job_id: str = Field(min_length=1, max_length=64)


class SourceUpdate(BaseModel):
    selected: bool | None = None
    position: int | None = Field(default=None, ge=0, le=1_000_000)
    reviewed: bool | None = None
    archived: bool | None = None


class DefinitionRead(BaseModel):
    text: str
    manifest: list[dict]
    definition_hash: str
    chars: int


class SnapshotCreate(BaseModel):
    expected_hash: str = Field(min_length=1, max_length=128)


class SnapshotRead(BaseModel):
    id: UUID
    definition_hash: str
    chars: int
