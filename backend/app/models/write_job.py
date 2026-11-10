"""A write queued to run in the background (alembic 0013, spec B1).

The write worker (app.services.write_jobs) claims the oldest queued job while fewer than the pipeline cap are running
and runs the same body the synchronous route runs. ``agent_run_id`` is the writer run the job produced, once known.
At most one job per proposal is queued or running: the partial unique index holds that even for two racing requests.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import Index, Text, text
from sqlmodel import Column, Field, SQLModel

WRITE_KINDS = ("write_from_input", "write_proposal", "planning_documents")
ACTIVE = ("queued", "running")
_ACTIVE_SQL = text("status IN ('queued', 'running')")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class WriteJob(SQLModel, table=True):
    __tablename__ = "write_job"
    __table_args__ = (
        Index("uq_write_job_active_proposal", "proposal_id", unique=True,
              postgresql_where=_ACTIVE_SQL, sqlite_where=_ACTIVE_SQL),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    kind: str  # write_from_input | write_proposal | planning_documents
    payload_json: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    status: str = Field(default="queued", index=True)  # queued | running | completed | failed
    agent_run_id: UUID | None = None
    error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
