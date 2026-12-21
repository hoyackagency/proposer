"""Per-bid contracts (phase 13, FB-33 and OD-3): the ordered list of library contracts one proposal includes.

A row names one contract of the proposal's organization (``contract_template``) at a position. The snapshot columns
freeze the text a saved export printed (filled by the first export, 13-08), so re-exports of that proposal do not
change when the library text is edited; clearing them takes the newest version. A proposal with no rows is on the
legacy single-MSA path (``Proposal.msa_template``). Rows go with their proposal (ON DELETE CASCADE); a contract a row
names is archived, never deleted (``contract_library.references``).
"""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Text, UniqueConstraint
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProposalContract(SQLModel, table=True):
    __tablename__ = "proposal_contract"
    __table_args__ = (UniqueConstraint("proposal_id", "contract_id", name="uq_proposal_contract_proposal_contract"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    contract_id: UUID = Field(foreign_key="contract_template.id", index=True)
    position: int = 0
    body_snapshot: str | None = Field(default=None, sa_type=Text)
    version_snapshot: int | None = None
    snapshot_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
