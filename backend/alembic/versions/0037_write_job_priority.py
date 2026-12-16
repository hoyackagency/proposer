"""write_job.priority and write_job.org_concurrency: the plan's queue terms, stamped on the job at enqueue

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-16

Two columns on the background write queue and nothing else (phase 3, plan 08: one active generation per workspace and
Founder priority processing).

``priority`` (smallint, NOT NULL, default 0) is the plan's ``queue_priority`` rank: the write worker claims a waiting job
of a higher priority before one of a lower priority, and jobs of the same priority in arrival order. 0 is today's
order, so every job queued before this revision, and every job of a plan that sets no ``queue_priority``, keeps it.

``org_concurrency`` (smallint, NULL) is the plan's ``concurrent_generations``: how many generations of the job's
workspace may run at once. NULL means no per-workspace limit, which is what every job queued before this revision, a job
of an internal or legacy plan and a job of a workspace with no plan have. Both values are read from the plan at enqueue,
never from a request. No foreign key and no index: the claim reads them from the rows it is already scanning.

Downgrade drops both columns with their values.
"""
import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("write_job") as batch:
        batch.add_column(sa.Column("priority", sa.SmallInteger(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("org_concurrency", sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("write_job") as batch:
        batch.drop_column("org_concurrency")
        batch.drop_column("priority")
