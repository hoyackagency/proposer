"""retire_thunderstaff: delete the unreferenced retired-variant campaigns and their agent config

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-05

Data only: no schema change. A campaign whose variant is the retired thunderstaff_subscription is deleted unless a
proposal names it (in campaign_ids_json, under any UUID spelling, or as its offering_id) or an offering item points at
it. Its organization's thunderstaff_writer agent config is deleted unless that organization still has a retired
campaign that is kept. The null organization counts as one organization. campaign.thunderstaff_defaults_json stays in
the table; it is inert.

downgrade restores nothing: the deleted rows are not recreated, because the previous build's init_db seeds them again.
Nothing in this revision imports app code. The constants and table handles are frozen here, as in 0025 and 0027.
"""
import sqlalchemy as sa
from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

RETIRED_VARIANT = "thunderstaff_subscription"
RETIRED_AGENT_KEY = "thunderstaff_writer"

campaign = sa.table("campaign", sa.column("id", sa.Uuid()), sa.column("organization_id", sa.Uuid()),
                    sa.column("variant", sa.String()))
proposal = sa.table("proposal", sa.column("offering_id", sa.Uuid()), sa.column("campaign_ids_json", sa.String()))
offering_item = sa.table("offering_item", sa.column("offering_id", sa.Uuid()))
agentconfig = sa.table("agentconfig", sa.column("id", sa.Uuid()), sa.column("organization_id", sa.Uuid()),
                       sa.column("agent_key", sa.String()))


def _hex(value) -> str:
    return str(value or "").replace("-", "").lower()


def upgrade() -> None:
    bind = op.get_bind()
    retired = bind.execute(sa.select(campaign.c.id, campaign.c.organization_id)
                           .where(campaign.c.variant == RETIRED_VARIANT)).all()
    kept_organizations = set()
    if retired:
        rows = bind.execute(sa.select(proposal.c.offering_id, proposal.c.campaign_ids_json)).all()
        referenced = {_hex(offering_id) for offering_id, _ in rows}
        referenced |= {_hex(offering_id) for (offering_id,) in bind.execute(sa.select(offering_item.c.offering_id))}
        id_lists = [_hex(ids) for _, ids in rows]  # the stored text: any UUID spelling matches, bad JSON cannot fail
        for campaign_id, organization_id in retired:
            needle = _hex(campaign_id)
            if needle in referenced or any(needle in ids for ids in id_lists):
                kept_organizations.add(organization_id)
            else:
                bind.execute(sa.delete(campaign).where(campaign.c.id == campaign_id))
    configs = bind.execute(sa.select(agentconfig.c.id, agentconfig.c.organization_id)
                           .where(agentconfig.c.agent_key == RETIRED_AGENT_KEY)).all()
    for config_id, organization_id in configs:
        if organization_id not in kept_organizations:  # nothing in its organization refers to the key any more
            bind.execute(sa.delete(agentconfig).where(agentconfig.c.id == config_id))


def downgrade() -> None:
    pass
