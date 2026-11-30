"""write_job.membership_id: the member who queued a background write

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-30

The write worker runs one job at a time per member (app.services.write_jobs.claim_statement). Null on every job
queued before this revision and on any queued without a signed-in member; those are limited by the pipeline cap alone.
No foreign key: memberships are in the shared `core` schema, which a standalone installation does not have.
"""
import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("write_job", sa.Column("membership_id", sa.Uuid(), nullable=True))
    op.create_index("ix_write_job_membership_id", "write_job", ["membership_id"])


def downgrade() -> None:
    op.drop_index("ix_write_job_membership_id", table_name="write_job")
    op.drop_column("write_job", "membership_id")
