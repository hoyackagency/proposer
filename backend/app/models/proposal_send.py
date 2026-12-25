"""The days a proposal was marked Sent (alembic 0046).

One row each time a proposal's status changes to Sent, written in the transaction of that change. The newest row is the
day the client's wait counts from: a note edited later, or the move from Sent to Pending, adds no row and so does not
restart the wait. Marked Sent again, the proposal gets another row and the wait starts over. A proposal marked Sent
before the table existed has no row; its wait counts from its last change. Rows go with their proposal (ON DELETE
CASCADE), and a session held to one organization reads them through their proposal, as every other proposal table.
"""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProposalSend(SQLModel, table=True):
    __tablename__ = "proposal_send"

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    sent_at: datetime = Field(default_factory=_now)
    # The number of the quote version frozen with this change of status: the copy the client has from that day. None
    # when nothing was frozen (a proposal with no draft and no quote items, or one of another template).
    quote_version: int | None = None
