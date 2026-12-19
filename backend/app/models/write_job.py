"""A write queued to run in the background (alembic 0013, spec B1).

The write worker (app.services.write_jobs) claims the oldest queued job while fewer than the pipeline cap are running
and runs the same body the synchronous route runs. ``agent_run_id`` is the writer run the job produced, once known.
At most one job per proposal is queued or running: the partial unique index holds that even for two racing requests.
``membership_id`` (alembic 0029) is the member who queued the job, when a signed-in member did: the worker runs one job
at a time per member. It is null for a job queued without one (sign-in off, an organization's machine key, a
Sales-Funnel-Hub handoff), and such a job is limited by the pipeline cap alone.
``requeues`` and ``not_before`` (alembic 0038) let a write whose Hermes call was cut in transit go back to the queue once,
claimed again no sooner than ``not_before``.
``priority`` and ``org_concurrency`` (alembic 0037) are the plan's ``queue_priority`` and ``concurrent_generations``,
stamped when the job is queued: the worker claims higher priority first, then oldest first, and starts no job of a
workspace that already has ``org_concurrency`` generations running (a null one is limited by the cap and the member rule
alone, as every job was before 0037).

A row of status ``reserved`` is not a queued write: it is the place a synchronous generation (a write or a section
regeneration run in the request) holds against the organization's plan while it runs (app.services.write_jobs.reserve,
final review P2). The worker never claims it, the API never lists it, and the one-active-write index does not cover it.
It is deleted when the generation is recorded or fails. One whose process died stops counting after RESERVATION_TTL
and is deleted at a backend start after that; a start leaves live ones alone (another process may still be serving).
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Index, SmallInteger, Text, and_, or_, text
from sqlmodel import Column, Field, SQLModel

WRITE_KINDS = ("write_from_input", "write_proposal", "planning_documents")
ACTIVE = ("queued", "running")
# pg_advisory_xact_lock key of the write queue: a background claim holds it for its one statement, and a synchronous
# write's busy check (generation_usage._check) holds it from its count to the commit of its reservation, so the two
# admissions of a workspace's one generation exclude each other. It lives here, not in write_jobs, which imports
# generation_usage.
CLAIM_LOCK_KEY = 0x50524F5057524954  # "PROPWRIT"

RESERVED = "reserved"  # a synchronous generation's place against the plan, not a job (see above)
RESERVATION_TTL = timedelta(hours=2)  # past any synchronous request: the writer's own timeout is 30 minutes
_ACTIVE_SQL = text("status IN ('queued', 'running')")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def occupies_a_slot(job, now: datetime):
    """The SQL condition (``job`` is the write_job table or an alias of it) that a row is a generation running for its
    workspace: a background write that is running, or the reservation of a synchronous full write made within
    RESERVATION_TTL. Queued rows are waiting, not running; a section regeneration's reservation is not a full
    generation; a settled job and an expired reservation (a request whose process died) hold nothing. The count of
    these rows per workspace is what ``org_concurrency`` limits, for the claim and for a synchronous write alike."""
    return or_(
        and_(job.c.status == "running", job.c.kind.in_(WRITE_KINDS)),
        and_(job.c.status == RESERVED, job.c.kind.in_(WRITE_KINDS), job.c.created_at >= now - RESERVATION_TTL))


class WriteJob(SQLModel, table=True):
    __tablename__ = "write_job"
    __table_args__ = (
        Index("uq_write_job_active_proposal", "proposal_id", unique=True,
              postgresql_where=_ACTIVE_SQL, sqlite_where=_ACTIVE_SQL),
    )

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    proposal_id: UUID = Field(foreign_key="proposal.id", ondelete="CASCADE", index=True)
    kind: str  # write_from_input | write_proposal | planning_documents; a reservation's may be regenerate_section
    payload_json: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    status: str = Field(default="queued", index=True)  # queued | running | completed | failed | reserved
    membership_id: UUID | None = Field(default=None, index=True)  # who queued it; no key (core is another schema)
    # The plan's queue terms, stamped at enqueue (alembic 0037), never taken from a request. A higher priority is claimed
    # before a lower one; org_concurrency is how many generations of the job's workspace may run at once (None: no limit).
    priority: int = Field(default=0, sa_column=Column(SmallInteger, nullable=False, server_default="0"))
    org_concurrency: int | None = Field(default=None, sa_column=Column(SmallInteger, nullable=True))
    # A job whose Hermes call was cut in transit goes back to the queue once (alembic 0038, plan 10-20): ``requeues``
    # counts that, and the claim skips the job until ``not_before``.
    requeues: int = Field(default=0, sa_column=Column(SmallInteger, nullable=False, server_default="0"))
    not_before: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    agent_run_id: UUID | None = None
    error: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
