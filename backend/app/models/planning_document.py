import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text, UniqueConstraint
from sqlmodel import Column, Field, Relationship, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PlanningDocument(SQLModel, table=True):
    __tablename__ = "planning_document"
    __table_args__ = (
        UniqueConstraint("proposal_id", "kind", name="uq_planning_document_proposal_kind"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    kind: str
    title: str
    selected: bool = True
    current_version: int = 0
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    versions: list["PlanningDocumentVersion"] = Relationship(
        back_populates="document", cascade_delete=True, passive_deletes=True
    )


class PlanningDocumentVersion(SQLModel, table=True):
    __tablename__ = "planning_document_version"
    __table_args__ = (
        UniqueConstraint("document_id", "version", name="uq_planning_document_version_document_version"),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    document_id: UUID = Field(foreign_key="planning_document.id", ondelete="CASCADE", index=True)
    version: int
    status: str = "draft"
    content_json: str = Field(sa_column=Column(Text, nullable=False))
    content_sha256: str
    definition_snapshot_id: UUID | None = Field(
        default=None, foreign_key="proposaldefinitionsnapshot.id", ondelete="SET NULL"
    )
    agent_run_id: UUID | None = Field(default=None, foreign_key="agentrun.id", ondelete="SET NULL")
    channel: str
    created_at: datetime = Field(default_factory=_now)
    reviewed_at: datetime | None = None

    document: PlanningDocument = Relationship(back_populates="versions")

    @property
    def content(self) -> dict:
        return json.loads(self.content_json or "{}")
