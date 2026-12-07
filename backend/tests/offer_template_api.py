"""Helpers for the offer-template API tests (Part A2). Import the fixtures a test uses by name."""
from types import SimpleNamespace

import pytest
from sqlmodel import SQLModel, func, select

from app.core.config import get_settings
from app.models import Campaign, OfferingTemplateActivation
from app.services.offer_templates import lifecycle
from tests.offer_template_fixtures import STUB_KEY
from tests.settings_fixtures import ACME, key, person


@pytest.fixture
def offer_templates_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "offer_templates_enabled", True)


def clients(signed_in, organization_id=ACME) -> SimpleNamespace:
    """Four signed-in callers of one organization: three people and an organization-wide machine key."""
    return SimpleNamespace(viewer=signed_in(person("viewer", organization_id)), member=signed_in(person("member", organization_id)),
                           owner=signed_in(person("owner", organization_id)), key=signed_in(key("member", organization_id)))

JSON = {"content-type": "application/json"}
# Each is a JSON value written into a raw body (the test client cannot encode NaN itself). The last two are exponents a
# Decimal cannot round or hold: a 422 only with the to_decimal and _exact_input of Part A1; a 500 means that code differs.
BAD_JSON_NUMBERS = ("NaN", "Infinity", "-Infinity", "1e400", "0.30000000000000004", '" 10 "', '"1 0"', '"1_000"', '"abc"',
                    '"1e1000000"', '"1e1000000000000000000"')


ASK = {"quantities": {"units": {"value": "3", "source": "confirmed"}}, "as_of": "2026-03-01"}


def table_counts(session) -> dict[str, int]:
    return {table.name: session.exec(select(func.count()).select_from(table)).one() for table in SQLModel.metadata.sorted_tables}


PRICED = {"commercial_template": "stub", "unit_price": "100"}


def make_templated(session, key, *, organization_id=None, config=None, commercial_template=STUB_KEY, template_version="1"):
    """An inactive draft templated offering whose template is enabled for the organization; committed."""
    campaign = Campaign(kind="offering", offering_key=key, name=key, is_active=False, organization_id=organization_id)
    session.add(campaign); session.flush()
    commercial = lifecycle.create_commercial(session, campaign, commercial_template=commercial_template,
                                             template_version=template_version, config=config or {"commercial_template": commercial_template})
    Activation = OfferingTemplateActivation
    if session.exec(select(Activation).where(Activation.organization_id == organization_id,
                                             Activation.commercial_template == commercial_template)).first() is None:
        session.add(Activation(organization_id=organization_id, commercial_template=commercial_template, enabled=True))
    session.commit(); session.refresh(commercial)
    return commercial
