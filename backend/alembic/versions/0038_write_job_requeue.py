"""write_job.requeues and write_job.not_before: a background write cut in transit is requeued once, later

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-19

Two columns on the background write queue and nothing else (phase 10, plan 10-20: Hermes drain).

``requeues`` (smallint, NOT NULL, default 0) counts how often the job went back to the queue because its Hermes call
was interrupted in transit (a rolling restart of LiteLLM or the runtime gateway: HTTP 500 or 502 with no usage). The
writer requeues a job only while it is 0, so a second interruption falls back to the deterministic draft as before.

``not_before`` (timestamptz, NULL) is the earliest time the claim may take the job again: a requeued job waits a minute
so the restart that cut it has finished. NULL (every job queued before this revision, and every job never requeued)
claims as before. No index: the claim reads it from the rows it is already scanning.

Additive only. Downgrade drops both columns with their values.
"""
import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("write_job", sa.Column("requeues", sa.SmallInteger(), nullable=False, server_default="0"))
    op.add_column("write_job", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("write_job") as batch:
        batch.drop_column("not_before")
        batch.drop_column("requeues")
