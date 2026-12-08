"""Give the clients and proposals that have no organization one (NRST-17). Run in backend/ with the app's
DATABASE_URL, once, after a database from before sign-in is brought to revision 0021:

    python -m scripts.assign_organization <organization id> [--dry-run]

A signed-in caller sees only their organization's rows, so rows left without one are seen by nobody. Rows that
already have an organization are not touched. Clients go first: a proposal's organization has to be its client's.
--campaigns also moves the offerings' commercial templates, published versions, template activations and saved
blueprints (a blueprint saved while sign-in was off has no organization, and no foreign key: it goes last), and
--catalog the catalog's cost versions and the labor roles, each after its parent table: a campaign delete checks
for a commercial row in the caller's organization, and one left behind would fail its foreign key instead.
"""

import argparse
from uuid import UUID

from sqlalchemy import update
from sqlmodel import Session

from app.core import db
from app.models import (AgentConfig, Campaign, CatalogCostVersion, Client, LaborRole, OfferingBlueprint, OfferingCommercial,
                        OfferingTemplateActivation, OfferingVersion, Proposal)
from app.models.quote import CatalogItem

CAMPAIGN_TABLES = (Campaign, OfferingCommercial, OfferingVersion, OfferingTemplateActivation, OfferingBlueprint)  # parents first
CATALOG_TABLES = (CatalogItem, CatalogCostVersion, LaborRole)


def assign(session: Session, organization_id: UUID) -> dict[str, int]:
    """Set organization_id where it is null; how many rows of each table were given it. The caller commits."""
    from app.services import owners

    # A proposal of an organization has an owner (alembic 0032): the organization's owner. None stops before any change.
    # A database without `core` (SQLite) has no owners and no check requiring one.
    owner = owners.require_owner(session, organization_id) if owners.has_core(session) else None
    counts = {}
    for model in (Client, Proposal):
        values = {"organization_id": organization_id}
        if model is Proposal:
            values["owner_membership_id"] = owner
        result = session.execute(update(model).where(model.organization_id.is_(None))  # type: ignore[union-attr]
                                 .values(**values))
        counts[model.__tablename__] = result.rowcount
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.assign_organization", description=__doc__.splitlines()[0])
    parser.add_argument("organization", type=UUID, help="the core.organizations id the rows are given")
    parser.add_argument("--dry-run", action="store_true", help="count the rows and change nothing")
    parser.add_argument("--campaigns", action="store_true",
                        help="also assign legacy campaigns and offerings, with their commercial templates, versions, "
                             "template activations and saved blueprints")
    parser.add_argument("--agent-configs", action="store_true", help="also assign legacy agent configuration")
    parser.add_argument("--catalog", action="store_true",
                        help="also assign the legacy catalog, with its cost versions and the labor roles")
    args = parser.parse_args(argv)
    with Session(db.engine) as session:
        counts = assign(session, args.organization)
        if args.campaigns:
            for model in CAMPAIGN_TABLES:
                result = session.execute(
                    update(model).where(model.organization_id.is_(None))  # type: ignore[union-attr]
                    .values(organization_id=args.organization)
                )
                counts[model.__tablename__] = result.rowcount
        if args.agent_configs:
            result = session.execute(
                update(AgentConfig).where(AgentConfig.organization_id.is_(None))
                .values(organization_id=args.organization)
            )
            counts["agentconfig"] = result.rowcount
        if args.catalog:
            for model in CATALOG_TABLES:
                result = session.execute(
                    update(model).where(model.organization_id.is_(None))  # type: ignore[union-attr]
                    .values(organization_id=args.organization)
                )
                counts[model.__tablename__] = result.rowcount
        if args.dry_run:
            session.rollback()
        else:
            session.commit()
    verb = "would be given" if args.dry_run else "given"
    for table, count in counts.items():
        print(f"{table}: {count} {verb} {args.organization}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
