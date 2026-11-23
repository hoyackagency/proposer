"""A new client has no rate of its own; it follows the organization default (Unified Settings step 5, Task 4)."""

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


def test_a_rate_of_zero_is_refused(owner_client):
    assert owner_client.post("/api/v1/clients", json={"company_name": "Acme", "billing_rate": 0}).status_code == 422
