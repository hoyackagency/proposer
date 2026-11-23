"""Private proposal/client ownership and organization catalogs."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

MEMBERSHIP_TABLES = ("client", "proposal", "api_credential")


def upgrade() -> None:
    bind = op.get_bind()
    # Standalone installations use no Spine. Signed-in deployments apply the
    # membership access revision before this migration.
    has_spine = bind.execute(sa.text("SELECT to_regclass('core.membership_harnesses') IS NOT NULL")).scalar()
    for table in MEMBERSHIP_TABLES:
        op.add_column(table, sa.Column("membership_id", sa.Uuid(), nullable=True))
        op.create_index(f"ix_{table}_membership_id", table, ["membership_id"])
        op.create_check_constraint(
            f"ck_{table}_membership_requires_org", table, "membership_id IS NULL OR organization_id IS NOT NULL",
        )
        if has_spine:
            op.create_foreign_key(
                f"fk_{table}_membership_owner", table, "membership_harnesses",
                ["organization_id", "membership_id"], ["organization_id", "id"], referent_schema="core",
            )
    op.create_unique_constraint("uq_client_membership_id", "client", ["organization_id", "membership_id", "id"])
    op.create_foreign_key(
        "fk_proposal_membership_client", "proposal", "client",
        ["organization_id", "membership_id", "client_id"], ["organization_id", "membership_id", "id"],
        deferrable=True, initially="DEFERRED",
    )
    op.add_column("catalog_item", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.drop_index("ix_catalog_item_sku", table_name="catalog_item")
    op.create_index("uq_catalog_org_sku", "catalog_item", ["organization_id", "sku"], unique=True)
    op.create_index(
        "uq_catalog_local_sku", "catalog_item", ["sku"],
        unique=True, postgresql_where=sa.text("organization_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_constraint("fk_proposal_membership_client", "proposal", type_="foreignkey")
    op.drop_constraint("uq_client_membership_id", "client", type_="unique")
    for table in reversed(MEMBERSHIP_TABLES):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS fk_{table}_membership_owner")
        op.drop_constraint(f"ck_{table}_membership_requires_org", table, type_="check")
        op.drop_index(f"ix_{table}_membership_id", table_name=table)
        op.drop_column(table, "membership_id")
    op.drop_index("uq_catalog_local_sku", table_name="catalog_item")
    op.drop_index("uq_catalog_org_sku", table_name="catalog_item")
    op.create_index("ix_catalog_item_sku", "catalog_item", ["sku"], unique=True)
    op.drop_column("catalog_item", "organization_id")
