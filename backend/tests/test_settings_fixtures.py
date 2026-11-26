from app.services.org_settings_seed import seed_settings
from app.services.settings_store import get_org_settings
from tests.settings_fixtures import ACME, HOYACK_SETTINGS, with_commercial, with_internal_pricing
from tests.settings_fixtures import http, owner_client, signed_in  # noqa: F401


def test_hoyack_settings_equal_the_seed(db_session):
    assert get_org_settings(db_session, None) == HOYACK_SETTINGS == seed_settings(db_session)


def test_with_commercial_changes_one_field_and_keeps_the_rest(db_session):
    c = with_commercial(db_session, default_billing_rate=150)
    assert c.default_billing_rate == 150 and c.weekly_pace_hours == 15
    assert get_org_settings(db_session, None).commercial == c


def test_with_internal_pricing_changes_one_field_and_keeps_the_rest(db_session):
    p = with_internal_pricing(db_session, rate_floor=200)
    assert p.rate_floor == 200 and p.upwork_fee_percent == 10


def test_an_organization_is_seeded_with_the_hoyack_values(db_session):
    c = with_commercial(db_session, ACME, default_billing_rate=140)
    assert c.default_billing_rate == 140
    assert get_org_settings(db_session, ACME).internal_pricing == HOYACK_SETTINGS.internal_pricing
    assert get_org_settings(db_session, None) == HOYACK_SETTINGS  # the null row is untouched


def test_owner_client_is_signed_in_as_an_owner(owner_client):
    body = owner_client.get("/api/v1/settings").json()
    assert body["organization_id"] == str(ACME) and body["settings"]["internal_pricing"] is not None
