"""proposal.owner_membership_id and api_credential.created_by_membership_id (staging plan 4)

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-06

Every proposal of an organization has an owner membership: whose Hermes runtime writes and reviews it in a staging
deployment (app/services/runtime_resolver.py). A private proposal is owned by its member; a shared one (a
Sales-Funnel-Hub handoff, an organization key) by the person who made it or, failing that, the organization's owner
(`core.organization_owner`, spine revision 0020). An API key records the membership that created it.

Backfill: owner = membership_id where set, else core.organization_owner(organization_id). An organization with
proposals and no owner stops the upgrade with the organizations named, and the transaction rolls back, so nothing
changes: give it an owner membership and run the migration again. A database without `core` (standalone, sign-in
off) may hold proposals only without an organization.

Where `core` exists both columns get a composite foreign key to core.membership_harnesses(organization_id, id), so an
owner is always a membership of the same organization. CHECK ck_proposal_owner_required: a proposal with an
organization has an owner.
"""
import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

OWNERLESS = (
    "Proposals of organization(s) {ids} have no owner: give each organization an owner membership "
    "(core.memberships role 'owner') and run the migration again."
)
NO_CORE = "Proposals have organizations but this database has no core schema to find their owners."
INDEX = "ix_proposal_owner_membership_id"
CHECK = "ck_proposal_owner_required"
PROPOSAL_FK = "fk_proposal_owner_membership"
CREDENTIAL_FK = "fk_api_credential_creator"


def upgrade() -> None:
    bind = op.get_bind()
    op.add_column("proposal", sa.Column("owner_membership_id", sa.Uuid(), nullable=True))
    op.create_index(INDEX, "proposal", ["owner_membership_id"])
    op.add_column("api_credential", sa.Column("created_by_membership_id", sa.Uuid(), nullable=True))

    has_spine = bind.execute(sa.text("SELECT to_regclass('core.membership_harnesses') IS NOT NULL")).scalar()
    if has_spine:
        bind.execute(sa.text(
            "UPDATE proposal SET owner_membership_id = membership_id WHERE membership_id IS NOT NULL"))
        ownerless = bind.execute(sa.text(
            "SELECT DISTINCT organization_id::text FROM proposal "
            "WHERE organization_id IS NOT NULL AND owner_membership_id IS NULL "
            "AND core.organization_owner(organization_id) IS NULL")).scalars().all()
        if ownerless:
            raise RuntimeError(OWNERLESS.format(ids=", ".join(sorted(ownerless))))
        bind.execute(sa.text(
            "UPDATE proposal SET owner_membership_id = core.organization_owner(organization_id) "
            "WHERE organization_id IS NOT NULL AND owner_membership_id IS NULL"))
        bind.execute(sa.text(
            "UPDATE api_credential "
            "SET created_by_membership_id = COALESCE(membership_id, core.organization_owner(organization_id))"))
        op.create_foreign_key(
            PROPOSAL_FK, "proposal", "membership_harnesses",
            ["organization_id", "owner_membership_id"], ["organization_id", "id"], referent_schema="core",
        )
        op.create_foreign_key(
            CREDENTIAL_FK, "api_credential", "membership_harnesses",
            ["organization_id", "created_by_membership_id"], ["organization_id", "id"], referent_schema="core",
        )
    elif bind.execute(sa.text("SELECT EXISTS (SELECT FROM proposal WHERE organization_id IS NOT NULL)")).scalar():
        raise RuntimeError(NO_CORE)
    op.create_check_constraint(CHECK, "proposal", "organization_id IS NULL OR owner_membership_id IS NOT NULL")


def downgrade() -> None:
    op.drop_constraint(CHECK, "proposal", type_="check")
    op.execute(f"ALTER TABLE api_credential DROP CONSTRAINT IF EXISTS {CREDENTIAL_FK}")
    op.execute(f"ALTER TABLE proposal DROP CONSTRAINT IF EXISTS {PROPOSAL_FK}")
    op.drop_column("api_credential", "created_by_membership_id")
    op.drop_index(INDEX, table_name="proposal")
    op.drop_column("proposal", "owner_membership_id")
