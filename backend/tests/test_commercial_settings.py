"""The commercial and internal pricing groups (settings step 5): their shape, their seed and the pace rule."""

import json

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.models import AgentConfig
from app.schemas.org_settings import (
    CommercialSettings, FixedPriceTerms, HourlyTerms, InternalPricingSettings, SubscriptionTerms,
)
from app.schemas.quote import QuoteTerms
from app.services.settings_store import LATER_COMMERCIAL
from app.services.org_settings_seed import seed_commercial, seed_internal_pricing
from tests.settings_fixtures import http, person, signed_in  # noqa: F401


@pytest.fixture(scope="module")
def SEED_DICT() -> dict:  # noqa: N802  (the plan's name for the seed as JSON)
    return seed_commercial(None).model_dump(mode="json")


def _writer_config(session: Session, settings: dict) -> None:
    session.add(AgentConfig(name="Proposal writer", agent_key="proposal_writer", settings_json=json.dumps(settings),
                            is_active=True))
    session.commit()


def test_seed_is_todays_values(db_session):
    c = seed_commercial(db_session)  # no agent config rows
    assert (c.default_billing_rate, c.default_support_annual_percent) == (125, 15.0)
    assert c.payment_terms.hourly == HourlyTerms(advance_percent=20, net_days=None)
    assert c.payment_terms.fixed_price == FixedPriceTerms(deposit_percent=20, net_days=30)
    assert c.payment_terms.subscription == SubscriptionTerms(net_days=15)
    assert (c.weekly_pace_hours, c.max_pace_hours, c.short_bid_budget_max) == (15, 40, 10000)
    assert c.quote_defaults == QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only")
    assert c.validity_days is None
    assert seed_internal_pricing() == InternalPricingSettings(rate_floor=175, upwork_fee_percent=10, labor_cost_rates=None)


def test_seed_without_a_session_reads_no_agent_config(db_session):
    _writer_config(db_session, {"default_weekly_hours": 12, "short_bid_budget_max": 5000})
    c = seed_commercial(None)
    assert (c.weekly_pace_hours, c.short_bid_budget_max) == (15, 10000)


def test_seed_takes_pace_and_cutoff_from_the_writer_config(db_session):
    _writer_config(db_session, {"default_weekly_hours": 12, "short_bid_budget_max": 5000})
    c = seed_commercial(db_session)
    assert (c.weekly_pace_hours, c.short_bid_budget_max) == (12, 5000)


@pytest.mark.parametrize("stored", [
    {"default_weekly_hours": "fast", "short_bid_budget_max": -1},
    {"default_weekly_hours": 0, "short_bid_budget_max": "many"},
    {"default_weekly_hours": 41, "short_bid_budget_max": None},
    {"default_weekly_hours": True, "short_bid_budget_max": True},
])
def test_seed_ignores_unusable_writer_values(db_session, stored):
    _writer_config(db_session, stored)
    assert (seed_commercial(db_session).weekly_pace_hours, seed_commercial(db_session).short_bid_budget_max) == (15, 10000)


@pytest.mark.parametrize("weekly, maximum", [(41, 40), (0, 40), (15, 81)])
def test_inconsistent_paces_are_refused(weekly, maximum, SEED_DICT):  # noqa: N803
    with pytest.raises(ValidationError):
        CommercialSettings.model_validate({**SEED_DICT, "weekly_pace_hours": weekly, "max_pace_hours": maximum})


def test_unknown_commercial_key_is_refused(SEED_DICT):  # noqa: N803
    with pytest.raises(ValidationError):
        CommercialSettings.model_validate({**SEED_DICT, "default_payment_terms": None})


def test_the_seed_validates_as_the_group(SEED_DICT):  # noqa: N803
    assert CommercialSettings.model_validate(SEED_DICT) == seed_commercial(None)


def test_patch_commercial_with_bad_pace_answers_422_and_keeps_the_document(signed_in, SEED_DICT):  # noqa: F811, N803
    owner_client = signed_in(person("owner"))
    before = owner_client.get("/api/v1/settings")
    assert before.status_code == 200
    version = before.json()["version"]
    body = {**SEED_DICT, "weekly_pace_hours": 50, "max_pace_hours": 40}
    refused = owner_client.patch("/api/v1/settings/commercial", json=body, headers={"If-Match": f'"{version}"'})
    assert refused.status_code == 422
    after = owner_client.get("/api/v1/settings").json()
    assert after["version"] == version and after["settings"]["commercial"] == before.json()["settings"]["commercial"]


@pytest.mark.unseeded
def test_a_stored_profile_keeps_its_hand_set_terms_as_the_hourly_terms(db_session):
    """The SQLite copy of a leftover company profile row (0025 and 0027 on Postgres): a default_payment_terms of
    another type keeps its advance and due days, and the rest of the group is the seed."""
    from app.schemas.org_settings import OrgSettings
    from app.services import settings_store

    _writer_config(db_session, {"default_weekly_hours": 12})
    stored = {"default_payment_terms": {"type": "net", "advance_percent": 30, "net_days": 45}}
    db_session.add(AgentConfig(name="p", agent_key="company_profile", settings_json=json.dumps(stored)))
    db_session.commit()
    null = OrgSettings.model_validate(settings_store.ensure_null_row(db_session).settings).commercial
    assert null.payment_terms.hourly == HourlyTerms(advance_percent=30, net_days=45)
    assert (null.default_support_annual_percent, null.weekly_pace_hours, null.default_billing_rate) == (15.0, 12, 125)


def test_0027_follows_0026_and_freezes_the_seed():
    """Revision 0027 holds a frozen copy of the seed; it must give what seed_commercial gives with no writer config."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0027_commercial_settings.py"
    spec = importlib.util.spec_from_file_location("migration_0027", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert (m.revision, m.down_revision) == ("0027", "0026")
    seed = seed_commercial(None).model_dump(mode="json")
    frozen = {**m.SEED_FIELDS, "default_support_annual_percent": m.SEED_SUPPORT, "weekly_pace_hours": m.SEED_PACE,
              "short_bid_budget_max": m.SEED_CUTOFF, "payment_terms": {
                  "hourly": m.SEED_HOURLY, "fixed_price": m.FIXED_PRICE, "subscription": m.SUBSCRIPTION}}
    assert CommercialSettings.model_validate(frozen).model_dump(mode="json") == seed
    assert set(m.ADDED) | {"default_support_annual_percent"} | set(LATER_COMMERCIAL) == set(CommercialSettings.model_fields)
