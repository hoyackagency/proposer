"""Scope Sales-Funnel-Hub uniqueness to an organization.

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: Union[str, Sequence[str], None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "sales_funnel_handoff",
        "idempotency_key",
        existing_type=sa.String(),
        type_=sa.String(length=255),
        existing_nullable=False,
    )
    op.drop_index(
        "ix_sales_funnel_handoff_idempotency_key", table_name="sales_funnel_handoff"
    )
    op.drop_index("ix_sales_funnel_handoff_source_id", table_name="sales_funnel_handoff")
    op.drop_constraint(
        "uq_sales_funnel_handoff_revision", "sales_funnel_handoff", type_="unique"
    )
    op.create_unique_constraint(
        "uq_sales_funnel_handoff_organization_idempotency",
        "sales_funnel_handoff",
        ["organization_id", "idempotency_key"],
    )
    op.create_unique_constraint(
        "uq_sales_funnel_handoff_organization_revision",
        "sales_funnel_handoff",
        ["organization_id", "source_id", "submission_revision"],
    )
    op.create_index(
        "ix_sales_funnel_handoff_organization_source",
        "sales_funnel_handoff",
        ["organization_id", "source_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_sales_funnel_handoff_organization_source", table_name="sales_funnel_handoff"
    )
    op.drop_constraint(
        "uq_sales_funnel_handoff_organization_revision",
        "sales_funnel_handoff",
        type_="unique",
    )
    op.drop_constraint(
        "uq_sales_funnel_handoff_organization_idempotency",
        "sales_funnel_handoff",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_sales_funnel_handoff_revision",
        "sales_funnel_handoff",
        ["source_id", "submission_revision"],
    )
    op.create_index(
        "ix_sales_funnel_handoff_source_id",
        "sales_funnel_handoff",
        ["source_id"],
    )
    op.create_index(
        "ix_sales_funnel_handoff_idempotency_key",
        "sales_funnel_handoff",
        ["idempotency_key"],
        unique=True,
    )
    op.alter_column(
        "sales_funnel_handoff",
        "idempotency_key",
        existing_type=sa.String(length=255),
        type_=sa.String(),
        existing_nullable=False,
    )
