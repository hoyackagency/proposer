from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.services.planning_documents.catalog import BiddingMethodology, DocumentKind, DocumentProfile


class PlanningSettingsRead(BaseModel):
    profile: DocumentProfile
    kinds: list[DocumentKind]
    methodology: BiddingMethodology
    max_block_hours: int | None


class PlanningSettingsUpdate(BaseModel):
    profile: DocumentProfile | None = None
    kinds: list[DocumentKind] | None = None
    methodology: BiddingMethodology | None = None
    max_block_hours: int | None = Field(default=None, gt=0)
    apply_profile: bool = False


class PlanningCatalogItem(BaseModel):
    kind: DocumentKind
    title: str
    order: int
    formats: list[str]
    dependencies: list[DocumentKind]
    description: str
    retired: bool = False  # retired kinds still read and download; choosers hide them


class PlanningCatalogRead(BaseModel):
    settings: PlanningSettingsRead
    items: list[PlanningCatalogItem]


class PlanningDocumentVersionRead(BaseModel):
    id: UUID
    version: int
    status: str
    content_sha256: str
    definition_snapshot_id: UUID | None
    agent_run_id: UUID | None
    channel: str
    created_at: datetime
    reviewed_at: datetime | None


class PlanningDocumentRead(BaseModel):
    id: UUID
    proposal_id: UUID
    kind: DocumentKind
    title: str
    selected: bool
    current_version: int
    created_at: datetime
    updated_at: datetime
    formats: list[str]
    content: dict[str, Any] | None
    source_id: UUID | None
    versions: list[PlanningDocumentVersionRead]


class PlanningGenerateRequest(BaseModel):
    definition_snapshot_id: UUID
    kinds: list[DocumentKind]
    hermes_profile: str | None = None

    @field_validator("kinds")
    @classmethod
    def unique_kinds(cls, value: list[DocumentKind]) -> list[DocumentKind]:
        if len(set(value)) != len(value):
            raise ValueError("Planning document kinds must be unique")
        return value


class PlanningDocumentEdit(BaseModel):
    content: dict[str, Any]
    channel: Literal["owner", "agent"] = "owner"
    expected_version: int | None = Field(default=None, ge=0)


class PlanningDocumentReview(BaseModel):
    channel: Literal["owner", "agent"] = "owner"


class PlanningDocumentSelection(BaseModel):
    selected: bool
