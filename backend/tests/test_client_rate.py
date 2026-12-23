"""A new client has no rate of its own; it follows the organization default (Unified Settings step 5, Task 4)."""

import pytest

from app.models import Client

from tests.settings_fixtures import http, owner_client, signed_in  # noqa: F401


def test_new_client_starts_with_no_rate(owner_client):
    body = owner_client.post("/api/v1/clients", json={"company_name": "Acme"}).json()
    assert body["billing_rate"] is None
    assert owner_client.get(f"/api/v1/clients/{body['id']}").json()["billing_rate"] is None


def test_existing_rate_is_kept_and_can_be_cleared(owner_client):
    created = owner_client.post("/api/v1/clients", json={"company_name": "Acme", "billing_rate": 175}).json()
    assert created["billing_rate"] == 175
    cleared = owner_client.patch(f"/api/v1/clients/{created['id']}", json={"billing_rate": None})
    assert cleared.status_code == 200 and cleared.json()["billing_rate"] is None
    kept = owner_client.patch(f"/api/v1/clients/{created['id']}", json={"contact_name": "Ann"}).json()
    assert kept["billing_rate"] is None


def test_a_rate_of_zero_is_saved_and_a_negative_one_is_refused(owner_client):
    created = owner_client.post("/api/v1/clients", json={"company_name": "Acme", "billing_rate": 0})
    assert created.status_code == 200 and created.json()["billing_rate"] == 0
    assert owner_client.post("/api/v1/clients", json={"company_name": "Acme", "billing_rate": -1}).status_code == 422
    assert owner_client.patch(f"/api/v1/clients/{created.json()['id']}", json={"billing_rate": -1}).status_code == 422


def test_t_and_m_without_a_rate_uses_the_resolved_rate(db_session):
    session = db_session
    """No request rate: the client's rate, else the organization default; with neither, a refusal (no hardcoded 125)."""
    from app.schemas.pricing import TAndMPricingRequest
    from app.services.commercial import BillingRateMissing
    from app.services.pricing_service import create_t_and_m_pricing
    from tests.settings_fixtures import make_proposal, seed_hoyack_settings, with_commercial

    seed_hoyack_settings(session)
    proposal = make_proposal(session, None)
    with_commercial(session, default_billing_rate=140)
    assert create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest()).hourly_rate == 140
    explicit = create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest(hourly_rate=90))
    assert (explicit.hourly_rate, explicit.total_project_budget) == (90, 9000)
    client = session.get(Client, proposal.client_id)
    client.billing_rate = 175
    session.add(client)
    session.commit()
    assert create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest()).hourly_rate == 175
    client.billing_rate = None
    session.add(client)
    session.commit()
    with_commercial(session, default_billing_rate=None)
    with pytest.raises(BillingRateMissing):
        create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest())


def test_t_and_m_route_takes_no_rate_and_refuses_when_none_applies(owner_client, db_session):
    from tests.settings_fixtures import ACME, make_proposal, with_commercial

    proposal = make_proposal(db_session, ACME)
    url = f"/api/v1/proposals/{proposal.id}/pricing/t-and-m"
    body = {"sprint_blocks": 1, "hourly_rate": None, "deposit_percentage": 0.25}
    assert owner_client.post(url, json=body).json()["hourly_rate"] == 125  # the seeded organization default
    with_commercial(db_session, ACME, default_billing_rate=None)
    assert owner_client.post(url, json=body).status_code == 422
