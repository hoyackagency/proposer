"""Phase 14 private setup proposals. Never store uploaded files. Keep source text only while a model job needs it."""
import sqlalchemy as sa

from alembic import op

revision = "0041"
down_revision = "0040"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "setup_fill",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("path", sa.String(20), nullable=False),
        sa.Column("source_kind", sa.String(20), nullable=False),
        sa.Column("source_name", sa.String(200)),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("source_chars", sa.Integer(), nullable=False),
        sa.Column("source_text", sa.Text()),
        sa.Column("scope", sa.JSON(), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=False),
        sa.Column("warnings", sa.JSON(), nullable=False),
        sa.Column("error", sa.String(500)),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("waiting_since", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("applied_at", sa.DateTime(timezone=True)),
        sa.Column("apply_result_json", sa.JSON()),
        sa.Column("attachment", sa.LargeBinary()),
        sa.Column("attachment_type", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    for field in ("organization_id", "membership_id"):
        op.create_index(f"ix_setup_fill_{field}", "setup_fill", [field])


def downgrade():
    op.drop_table("setup_fill")
