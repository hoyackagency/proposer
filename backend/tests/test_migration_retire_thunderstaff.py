import importlib.util
import json
from decimal import Decimal
from pathlib import Path

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlmodel import Session, SQLModel, select

import app.core.db as db
from app.models import AgentConfig, Campaign, Client, Proposal
from app.models.quote import CatalogItem, OfferingItem

RETIRED = "thunderstaff_subscription"


def _migration():
    (path,) = (Path(__file__).parents[1] / "alembic" / "versions").glob("*_retire_thunderstaff.py")
    spec = importlib.util.spec_from_file_location("retire_thunderstaff", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _state(tmp_path, referenced: bool):
    engine = db.make_engine(f"sqlite:///{tmp_path / 't.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        client = Client(company_name="Acme")
        item = CatalogItem(name="Seat", kind="service", billing="one_time", unit_price=Decimal("1"))
        free, plain = Campaign(name="free", variant=RETIRED), Campaign(name="plain")
        s.add_all([client, item, free, plain, AgentConfig(name="TS", agent_key="thunderstaff_writer"),
                   AgentConfig(name="W", agent_key="proposal_writer")])
        if referenced:
            by_ids, by_offering, with_items = (Campaign(name=n, variant=RETIRED) for n in ("by_ids", "by_offering", "with_items"))
            s.add_all([by_ids, by_offering, with_items])
            s.commit()
            s.add_all([Proposal(client_id=client.id, title="A", campaign_ids_json=json.dumps([str(by_ids.id).upper()])),
                       Proposal(client_id=client.id, title="B", offering_id=by_offering.id),
                       OfferingItem(offering_id=with_items.id, item_id=item.id)])
        s.commit()
    return engine


def _run(engine, step):
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        step()


def _names(engine):
    with Session(engine) as s:
        return set(s.exec(select(Campaign.name)).all()), set(s.exec(select(AgentConfig.agent_key)).all())


def test_referenced_retired_rows_are_kept(tmp_path):
    migration, engine = _migration(), _state(tmp_path, referenced=True)
    _run(engine, migration.upgrade)
    _run(engine, migration.upgrade)  # a second run changes nothing
    assert _names(engine) == ({"by_ids", "by_offering", "with_items", "plain"}, {"thunderstaff_writer", "proposal_writer"})
    engine.dispose()


def test_unreferenced_retired_rows_and_the_agent_config_are_deleted(tmp_path):
    migration, engine = _migration(), _state(tmp_path, referenced=False)
    _run(engine, migration.upgrade)
    assert _names(engine) == ({"plain"}, {"proposal_writer"})
    _run(engine, migration.downgrade)
    assert _names(engine) == ({"plain"}, {"proposal_writer"})
    engine.dispose()
