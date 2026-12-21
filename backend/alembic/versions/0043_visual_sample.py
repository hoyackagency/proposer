"""Keep paid settings samples separate from proposals and private to the requesting owner."""

import sqlalchemy as sa
from alembic import op

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "visual_sample",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=False),
        sa.Column("request_key", sa.Uuid(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("prompt", sa.Text()),
        sa.Column("job_id", sa.String()),
        sa.Column("image", sa.LargeBinary()),
        sa.Column("error", sa.String()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_check", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("organization_id", "membership_id", "request_key", name="uq_visual_sample_request"),
    )
    active = sa.text("status IN ('queued','running')")
    op.create_index("uq_visual_sample_active", "visual_sample", ["organization_id", "membership_id"],
                    unique=True, postgresql_where=active, sqlite_where=active)
    op.create_index("ix_visual_sample_created_at", "visual_sample", ["created_at"])
    op.create_index("ix_visual_sample_work", "visual_sample", ["status", "next_check"])


def downgrade():
    op.drop_table("visual_sample")
