"""The contract library (phase 13, OD-3): an organization's named contracts of five kinds, stored in this database.

A contract's `filename` is derived once from its title when it is created and never changes: a proposal names its
contract by that file name (`Proposal.msa_template`), so renaming a contract changes only its title. Contracts a
proposal or the workspace default still names are archived instead of deleted (`archived_at`); an archived contract
stays readable by its file name and drops out of the library list.
"""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, text
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ContractTemplate(SQLModel, table=True):
    __tablename__ = "contract_template"
    __table_args__ = (
        Index("uq_contract_template_org_filename", "organization_id", "filename", unique=True),
        Index("uq_contract_template_local_filename", "filename", unique=True,
              postgresql_where=text("organization_id IS NULL"), sqlite_where=text("organization_id IS NULL")),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    organization_id: UUID | None = Field(default=None, index=True)
    title: str = Field(max_length=120)
    kind: str = Field(max_length=20)
    filename: str = Field(max_length=200)
    body_markdown: str = Field(sa_type=Text)
    source_filename: str | None = Field(default=None, max_length=200)
    version: int = 1
    include_by_default: bool = False
    position: int = 0
    archived_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
