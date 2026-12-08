from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.models import (Campaign, CatalogCostVersion, LaborRole, OfferingBlueprint, OfferingCommercial, OfferingTemplateActivation,
                        OfferingVersion)
from app.models.estimation_evidence import ImmutablePayloadError
from app.models.quote import CatalogItem


def _saved(session, row):
    session.add(row); session.commit()
    return row

def _campaign(session): return _saved(session, Campaign(name="O", kind="offering", offering_key="o"))
def _item(session):
    return _saved(session, CatalogItem(name="I", kind="recurring_service", billing="monthly", unit_price=Decimal("0")))

def test_versions_and_cost_versions_are_immutable(db_session):
    campaign, item = _campaign(db_session), _item(db_session)
    version = OfferingVersion(offering_id=campaign.id, number=1, commercial_template="stub", template_version="1",
                              content_json="{}", content_hash="h")
    cost = CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal("12.3456"), effective_from=date(2026, 1, 1))
    db_session.add_all([version, cost]); db_session.commit()
    assert db_session.get(CatalogCostVersion, cost.id).unit_cost == Decimal("12.3456")
    for row, name, value in ((version, "content_json", '{"a":1}'), (cost, "unit_cost", Decimal("13"))):
        setattr(row, name, value)
        with pytest.raises(ImmutablePayloadError): db_session.commit()
        db_session.rollback(); db_session.delete(row)
        with pytest.raises(ImmutablePayloadError): db_session.commit()
        db_session.rollback()

def test_offering_children_restrict_the_campaign_and_keys_are_unique(db_session):
    campaign = _campaign(db_session)
    def refused(*rows):
        db_session.add_all(rows)
        with pytest.raises(IntegrityError): db_session.commit()
        db_session.rollback()
    first = _saved(db_session, OfferingCommercial(offering_id=campaign.id, commercial_template="stub", template_version="1", import_key="k"))
    assert (first.status, first.revision, first.config_json) == ("draft", 1, "{}")
    refused(OfferingCommercial(offering_id=campaign.id, commercial_template="stub", template_version="1"))
    other = _saved(db_session, Campaign(name="P", kind="offering", offering_key="p"))
    refused(OfferingCommercial(offering_id=other.id, commercial_template="stub", template_version="1", import_key="k"))
    refused(LaborRole(key="l1", name="A"), LaborRole(key="l1", name="B"))
    refused(OfferingTemplateActivation(commercial_template="stub"), OfferingTemplateActivation(commercial_template="stub"))
    refused(OfferingVersion(offering_id=campaign.id, number=1, commercial_template="stub", template_version="1", content_json="{}", content_hash="a"),
            OfferingVersion(offering_id=campaign.id, number=1, commercial_template="stub", template_version="1", content_json="{}", content_hash="b"))
    org_a, org_b = uuid4(), uuid4()
    db_session.add_all([LaborRole(key="l1", name="A", organization_id=org_a), LaborRole(key="l1", name="B", organization_id=org_b)])
    db_session.commit()
    db_session.delete(campaign)
    with pytest.raises(IntegrityError): db_session.commit()     # RESTRICT; make_engine turns SQLite foreign keys on

def test_deleting_a_catalog_item_takes_its_cost_versions_with_it(db_session):
    item = _item(db_session)
    _saved(db_session, CatalogCostVersion(catalog_item_id=item.id, unit_cost=Decimal("1"), effective_from=date(2026, 1, 1)))
    db_session.delete(item); db_session.commit()              # the database cascades; the listener guards ORM deletes only
    assert db_session.exec(select(CatalogCostVersion)).all() == []

def test_a_blueprint_defaults_to_private_and_active_and_outlives_its_offering(db_session):
    campaign = _campaign(db_session)
    blueprint = _saved(db_session, OfferingBlueprint(name="B", commercial_template="stub", template_version="1", content_json="{}",
                                                     content_hash="h", source_offering_key=campaign.offering_key))
    assert (blueprint.shared, blueprint.status, blueprint.description, blueprint.industry) == (False, "active", "", "")
    assert (blueprint.organization_id, blueprint.created_by) == (None, None) and blueprint.created_at.tzinfo is not None
    db_session.delete(campaign); db_session.commit()                            # no foreign key: the blueprint stays
    assert db_session.get(OfferingBlueprint, blueprint.id).source_offering_key == "o"
    indexes = {index.name: [c.name for c in index.columns] for index in OfferingBlueprint.__table__.indexes}
    assert indexes == {"ix_offering_blueprint_organization_status": ["organization_id", "status"], "ix_offering_blueprint_shared": ["shared"]}
