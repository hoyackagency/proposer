"""MCP access by plan and the owner's key routes (phase 3, plan 09: D-04, BILL-12, BILL-09, LIFE-02, T-03-31 to T-03-33).

Two halves:

* a request authenticated by an API key is admitted only while the key's workspace is entitled to MCP access
  (``mcp_access``, app.core.plan_features): Founder Edition and Sales Rep yes (Sales Rep since spine migration 0031,
  OD-2); no plan or trial in force, a canceled subscription or a failed payment no; a plan that sets the key to 0 (Sales
  Rep as 0023 made it, ``STARTER``) no. The check runs on every request, so a lapse stops the key at once and the same
  key works again when the plan returns. An internal workspace's keys (operator and service keys) are exempt;
* an owner of a workspace with a plan in force (either plan) makes, lists and revokes the workspace's MCP keys from the
  product
  (``GET/POST /api-keys``, ``DELETE /api-keys/{key_id}``): the value is returned once, at creation; afterwards a key is
  its name, prefix and dates. The key made there is an organization (machine) key: no ``membership_id``, the owner
  recorded as ``created_by``.

The first group runs on SQLite with a stand-in for the sign-in check (as tests/test_auth_routes.py does); the
``spine`` group runs against the real `core` (tests/spine_db.py) and needs AUTH_TEST_POSTGRES_URL and SPINE_PATH.
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from northstar_auth import Principal
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.main import app
from app.models.api_credential import ApiCredential
from app.services import api_credentials
from tests import spine_db
from tests.settings_fixtures import ACME, CLIENT_ORG, CLIENT_ORG_OWNER
from tests.test_plan_features import FOUNDER, INTERNAL, NONE, SALES_REP, STARTER
from tests.test_review_default import plan_of  # noqa: F401  (fixture: puts every workspace on a plan)

spine = pytest.mark.skipif(
    not spine_db.AVAILABLE,
    reason="needs AUTH_TEST_POSTGRES_URL and SPINE_PATH (a northstar-spine checkout with migrations 0023 to 0025)")

KEYS = "/api/v1/api-keys"


class _Auth:
    """Stands in for northstar-auth's check: the request is whoever ``principal`` says."""

    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    def get_principal(self, _request) -> Principal:
        return self.principal

    def check_app(self, principal: Principal, app_key: str, *_) -> None:
        pass


@pytest.fixture
def sign_in_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    get_auth = auth.get_auth  # a test puts its own in its place; the cache is the real one's
    get_auth.cache_clear()
    yield
    get_auth.cache_clear()


@pytest.fixture
def caller(sign_in_on, monkeypatch):
    """``caller("owner")`` signs the next requests in as a person of that role, ``caller("member", via="api_key")`` as a
    key; the workspace is the client organization of the suite unless told."""
    def put(role: str, via: str = "user", organization_id=CLIENT_ORG) -> Principal:
        principal = Principal(person=None, organization_id=organization_id, organization_slug="shop", role=role, via=via)
        monkeypatch.setattr(auth, "get_auth", lambda: _Auth(principal))
        return principal

    return put


@pytest.fixture
def api():
    return TestClient(app)


def _make(api, name: str = "Claude", **body):
    return api.post(KEYS, json={"name": name, **body})


def _rows(session) -> list[ApiCredential]:
    return list(session.exec(select(ApiCredential)).all())


# --- the key routes: who may call them -----------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["member", "viewer"])
def test_a_member_or_viewer_cannot_list_create_or_revoke_keys(api, caller, plan_of, role):
    plan_of(**FOUNDER)
    caller(role)
    assert api.get(KEYS).status_code in (403,)
    assert _make(api).status_code == 403
    assert api.delete(f"{KEYS}/{uuid4()}").status_code == 403
    for response in (api.get(KEYS), _make(api), api.delete(f"{KEYS}/{uuid4()}")):
        assert response.json()["code"] == "insufficient_role"


def test_an_api_key_cannot_manage_keys(api, caller, plan_of):
    plan_of(**FOUNDER)
    caller("member", via="api_key")
    for response in (api.get(KEYS), _make(api), api.delete(f"{KEYS}/{uuid4()}")):
        assert (response.status_code, response.json()["code"]) == (403, "machine_key_read_only")


def test_the_key_routes_ask_for_a_caller(sign_in_on, api):
    for response in (api.get(KEYS), api.post(KEYS, json={"name": "x"}), api.delete(f"{KEYS}/{uuid4()}")):
        assert response.status_code == 401


def test_with_sign_in_off_there_is_no_workspace_to_hold_keys(api):
    assert api.get(KEYS).status_code == 409
    assert _make(api).status_code == 409


def test_the_operations_have_stable_ids():
    operations = {(method, path): item["operationId"] for path, methods in app.openapi()["paths"].items()
                  if path.startswith(KEYS) for method, item in methods.items()}
    assert operations == {("get", KEYS): "listApiKeys", ("post", KEYS): "createApiKey",
                          ("delete", f"{KEYS}/{{key_id}}"): "revokeApiKey"}


# --- an owner of a Founder workspace makes, lists and revokes keys -----------------------------------------------------

def test_an_owner_creates_a_key_and_the_value_is_returned_once(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")

    made = _make(api, "  Claude desktop  ")

    assert made.status_code == 201, made.text
    body = made.json()
    assert body["key"].startswith("prop_") and len(body["key"]) == 45
    assert (body["name"], body["role"]) == ("Claude desktop", "member")
    assert body["key_prefix"] == body["key"][:api_credentials.LOOKUP_LENGTH]
    [row] = _rows(db_session)
    assert str(row.id) == body["id"] and body["key"] not in (row.key_prefix, row.secret_hash)  # kept as a hash
    listed = api.get(KEYS)
    assert listed.status_code == 200
    assert body["key"] not in listed.text and row.secret_hash not in listed.text
    [item] = listed.json()
    assert set(item) == {"id", "name", "key_prefix", "role", "created_at", "last_used_at", "expires_at", "revoked_at"}
    assert (item["name"], item["key_prefix"], item["role"], item["revoked_at"]) == (
        "Claude desktop", body["key_prefix"], "member", None)
    assert "key" not in item and "secret_hash" not in item


def test_a_key_made_here_is_an_organization_key_created_by_the_owner(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")

    _make(api)

    [row] = _rows(db_session)
    assert row.membership_id is None  # not a person's key: the write routes would refuse it (private_only)
    assert row.created_by_membership_id == CLIENT_ORG_OWNER  # the workspace owner's membership, as the suite's core fake says
    assert row.organization_id == CLIENT_ORG


def test_the_creating_membership_is_passed_as_created_by_and_never_as_membership_id(api, caller, plan_of, monkeypatch):
    plan_of(**FOUNDER)
    caller("owner")
    seen = {}
    real = api_credentials.create
    monkeypatch.setattr(api_credentials, "resolve_membership", lambda *a, **k: object())  # the unit suite has no core

    def create(session, organization_id, name, role="member", expires_at=None, *, membership_id=None, created_by=None):
        seen.update(membership_id=membership_id, created_by=created_by)
        return real(session, organization_id, name, role, expires_at, membership_id=membership_id,
                    created_by=created_by)

    monkeypatch.setattr(api_credentials, "create", create)
    mine = uuid4()
    monkeypatch.setattr(auth, "get_auth", lambda: _Auth(Principal(
        person=None, organization_id=CLIENT_ORG, organization_slug="shop", role="owner", via="user")))
    original = auth.require_caller

    def with_membership(request: Request):
        principal = original(request)
        request.state.membership_id = mine  # what require_caller leaves for a signed-in person
        return principal

    app.dependency_overrides[auth.require_caller] = with_membership
    try:
        _make(api)
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)

    assert seen == {"membership_id": None, "created_by": mine}


def test_a_key_can_be_made_a_viewer_and_never_an_owner(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")
    assert _make(api, "Reader", role="viewer").json()["role"] == "viewer"
    assert _make(api, "Boss", role="owner").status_code == 422
    assert _make(api, "Odd", role="admin").status_code == 422
    assert [row.role for row in _rows(db_session)] == ["viewer"]


@pytest.mark.parametrize("name", ["", "   ", "x" * 81])
def test_a_key_needs_a_sensible_name(api, caller, plan_of, db_session, name):
    plan_of(**FOUNDER)
    caller("owner")
    assert _make(api, name).status_code == 422
    assert _rows(db_session) == []


def test_the_list_shows_the_workspaces_organization_keys_only(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")
    mine = _make(api, "Mine").json()
    api_credentials.create(db_session, uuid4(), "Another workspace", "member")
    api_credentials.create(db_session, CLIENT_ORG, "Another key", "member")
    db_session.commit()

    names = {item["name"] for item in api.get(KEYS).json()}

    assert names == {"Mine", "Another key"} and mine["name"] in names


def test_a_person_bound_key_is_not_listed_and_cannot_be_revoked_here(api, caller, plan_of, db_session, monkeypatch):
    plan_of(**FOUNDER)
    caller("owner")
    monkeypatch.setattr(api_credentials, "resolve_membership", lambda *a, **k: object())  # the unit suite has no core
    bound, _ = api_credentials.create(db_session, CLIENT_ORG, "Updraft", "member", membership_id=uuid4())
    db_session.commit()

    assert api.get(KEYS).json() == []
    assert api.delete(f"{KEYS}/{bound.id}").status_code == 404


def test_an_owner_revokes_a_key_and_it_stays_listed(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")
    made = _make(api).json()

    revoked = api.delete(f"{KEYS}/{made['id']}")

    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None and "key" not in revoked.json()
    assert api_credentials.resolve_key(made["key"]) is None  # the key stops working
    [item] = api.get(KEYS).json()
    assert item["revoked_at"] == revoked.json()["revoked_at"]
    again = api.delete(f"{KEYS}/{made['id']}")  # a second revoke keeps the first time
    assert again.status_code == 200 and again.json()["revoked_at"] == revoked.json()["revoked_at"]


def test_a_key_of_another_workspace_or_none_at_all_is_a_404(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")
    other, _ = api_credentials.create(db_session, uuid4(), "Not mine", "member")
    db_session.commit()

    assert api.delete(f"{KEYS}/{other.id}").status_code == 404
    assert api.delete(f"{KEYS}/{uuid4()}").status_code == 404
    assert api.delete(f"{KEYS}/not-a-uuid").status_code == 422
    db_session.expire_all()
    assert db_session.get(ApiCredential, other.id).revoked_at is None


def test_an_owner_of_a_sales_rep_workspace_makes_a_key_and_it_is_admitted(api, caller, plan_of):
    """OD-2: MCP is in both plans, so a Sales Rep owner makes a key and the key works."""
    plan_of(**SALES_REP)
    caller("owner")
    made = _make(api, "Claude desktop")
    assert made.status_code == 201, made.text
    caller("member", via="api_key")
    assert api.get("/api/v1/clients").status_code == 200


def test_an_owner_of_a_plan_without_mcp_cannot_make_a_key_but_can_list_and_revoke(api, caller, plan_of, db_session):
    plan_of(**FOUNDER)
    caller("owner")
    made = _make(api, "From the Founder days").json()
    plan_of(**STARTER)  # a plan that sets mcp_access to 0 (Sales Rep as 0023 made it)

    refused = _make(api, "New")
    assert refused.status_code == 403, refused.text
    assert (refused.json()["detail"]["code"], refused.json()["detail"]["feature"]) == ("feature_not_in_plan", "mcp_access")
    assert [item["name"] for item in api.get(KEYS).json()] == ["From the Founder days"]
    assert api.delete(f"{KEYS}/{made['id']}").status_code == 200
    assert len(_rows(db_session)) == 1  # nothing was made by the refused request


def test_a_failed_payment_refuses_making_a_key_with_payment_required(api, caller, plan_of):
    plan_of(**NONE, status="past_due")
    caller("owner")
    refused = _make(api)
    assert refused.status_code == 402 and refused.json()["detail"]["code"] == "payment_required"


def test_no_log_line_of_the_create_carries_the_key(api, caller, plan_of, caplog):
    plan_of(**FOUNDER)
    caller("owner")
    with caplog.at_level(logging.DEBUG):
        made = _make(api).json()
        api.get(KEYS)
        api.delete(f"{KEYS}/{made['id']}")
    assert made["key"] not in caplog.text
    assert made["key"][len(api_credentials.KEY_PREFIX):] not in caplog.text


def test_the_secret_does_not_come_back_from_any_read(api, caller, plan_of):
    plan_of(**FOUNDER)
    caller("owner")
    made = _make(api).json()
    assert made["key"] not in api.get(KEYS).text
    assert made["key"] not in api.get("/api/v1/session").text
    assert made["key"] not in api.delete(f"{KEYS}/{made['id']}").text


# --- every request of a key is judged by the workspace's plan ---------------------------------------------------------

def test_a_key_of_a_founder_workspace_is_admitted(api, caller, plan_of):
    plan_of(**FOUNDER)
    caller("member", via="api_key")
    assert api.get("/api/v1/session").status_code == 200
    assert api.get("/api/v1/clients").status_code == 200


def test_the_same_key_is_refused_after_a_downgrade_and_works_again_when_the_plan_returns(api, caller, plan_of):
    caller("member", via="api_key")
    plan_of(**FOUNDER)
    assert api.get("/api/v1/clients").status_code == 200
    plan_of(**SALES_REP)  # OD-2: moving to Sales Rep keeps MCP
    assert api.get("/api/v1/clients").status_code == 200

    plan_of(**STARTER)  # a plan that sets mcp_access to 0
    for response in (api.get("/api/v1/clients"), api.get("/api/v1/session"),
                     api.post("/api/v1/clients", json={"company_name": "Acme"})):
        assert response.status_code == 403, response.text
        assert (response.json()["detail"]["code"], response.json()["detail"]["feature"]) == (
            "feature_not_in_plan", "mcp_access")

    plan_of(**FOUNDER)  # entitlement returns: the same key, nothing re-issued
    assert api.get("/api/v1/clients").status_code == 200


@pytest.mark.parametrize("status, code, http", [("past_due", "payment_required", 402),
                                                ("unpaid", "payment_required", 402),
                                                ("canceled", "feature_not_in_plan", 403),
                                                (None, "feature_not_in_plan", 403)])
def test_a_key_stops_at_once_on_a_failed_payment_or_a_cancellation(api, caller, plan_of, status, code, http):
    caller("member", via="api_key")
    plan_of(**NONE, status=status)
    refused = api.get("/api/v1/clients")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (http, code)


def test_a_key_of_an_internal_workspace_is_exempt_from_the_plan(api, caller, plan_of):
    caller("member", via="api_key", organization_id=ACME)  # ACME is the suite's internal workspace
    plan_of(**NONE, status=None)
    assert api.get("/api/v1/clients").status_code == 200
    plan_of(**STARTER)
    assert api.get("/api/v1/clients").status_code == 200
    plan_of(**INTERNAL)
    assert api.get("/api/v1/clients").status_code == 200


def test_a_person_signed_in_to_the_app_is_not_asked_for_mcp_access(api, caller, plan_of):
    """Only keys are judged by ``mcp_access``: a member of a plan without it uses the app as before."""
    plan_of(**STARTER)
    caller("member", via="user")
    assert api.get("/api/v1/clients").status_code == 200
    assert api.post("/api/v1/clients", json={"company_name": "Acme"}).status_code == 200


def test_the_plan_is_read_on_every_request_not_at_issue_time(api, caller, plan_of, monkeypatch):
    caller("member", via="api_key")
    asked = []
    plan_of(**FOUNDER)
    real = auth.organization_entitlement
    monkeypatch.setattr(auth, "organization_entitlement", lambda organization_id: asked.append(organization_id)
                        or real(organization_id))
    api.get("/api/v1/clients")
    api.get("/api/v1/clients")
    assert asked.count(CLIENT_ORG) == 2


def test_a_refusal_comes_after_the_role_and_app_checks(api, caller, plan_of):
    """An unauthenticated or under-privileged request is told so, not that its plan lacks MCP."""
    caller("viewer", via="api_key")
    plan_of(**STARTER)
    refused = api.post("/api/v1/clients", json={"company_name": "Acme"})
    assert (refused.status_code, refused.json()["code"]) == (403, "insufficient_role")


# --- against the real `core` ---------------------------------------------------------------------------------------------

from tests.test_auth_postgres import _bearer, _work, app_engine, client, superuser, world  # noqa: E402,F401
from tests.test_generation_usage import _sync_writer  # noqa: E402
from tests.test_plan_windows import _client_workspace, _subscribe  # noqa: E402


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the ``spine`` tests read the plan from the real `core`.
    The unit tests above set plans through ``plan_of``, which replaces the reader."""


def _owner(world, organization, slug):
    """An owner of the workspace, signed in: the headers of a person who is its owner."""
    return _bearer(world.member(organization, f"olive@{slug}.test", "owner"))


def _founder_workspace(world, superuser, slug="founderco", status="trialing"):
    shop, member = _client_workspace(world, slug)
    now = datetime.now(timezone.utc)
    _subscribe(superuser, shop, "founder", status, now - timedelta(days=3), now + timedelta(days=27))
    return shop, member, _owner(world, shop, slug)


def _set_billing(superuser, shop, **columns) -> None:
    from sqlalchemy import text

    sets = ", ".join(f"{name} = :{name}" for name in columns)
    with superuser.begin() as conn:
        conn.execute(text(f"UPDATE core.organization_billing SET {sets} WHERE organization_id = :org"),
                     {"org": shop, **columns})


@spine
def test_an_owner_of_a_founder_workspace_makes_a_key_the_mcp_server_can_use(client, world, superuser, app_engine,
                                                                          monkeypatch):
    shop, _, olive = _founder_workspace(world, superuser)

    made = client.post(KEYS, headers=olive, json={"name": "Claude desktop"})

    assert made.status_code == 201, made.text
    key = made.json()["key"]
    machine = {"Authorization": f"Bearer {key}"}
    with Session(app_engine) as session:
        [row] = session.exec(select(ApiCredential)).all()
        owner_membership = world.run(
            "SELECT m.id FROM core.memberships m JOIN core.people p ON p.id = m.person_id "
            "JOIN auth.users u ON u.id = p.id WHERE m.organization_id = :org AND u.email = 'olive@founderco.test'",
            org=shop)[0]["id"]
        assert row.membership_id is None and row.created_by_membership_id == owner_membership
        assert row.organization_id == shop and row.secret_hash != key
    assert client.get("/api/v1/session", headers=machine).json()["via"] == "api_key"
    assert client.get("/api/v1/clients", headers=machine).status_code == 200  # a read route
    client_id, proposal_id = _work(client, machine, "Via MCP")  # create_client and create_proposal
    _sync_writer(monkeypatch)  # the model call faked, as in the existing suites
    written = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal", headers=machine)
    assert written.status_code not in (401, 403), written.text  # a write route outside UPDRAFT_WRITES
    assert written.status_code == 200, written.text
    queued = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", headers=machine,
                         json={"input_text": "Notes."})
    assert queued.status_code == 202, queued.text
    assert key not in client.get(KEYS, headers=olive).text  # listed with no value


@spine
def test_the_same_key_is_refused_after_a_downgrade_and_works_again_in_the_real_core(client, world, superuser,
                                                                                    app_engine):
    shop, _, olive = _founder_workspace(world, superuser)
    key = client.post(KEYS, headers=olive, json={"name": "Claude"}).json()["key"]
    machine = {"Authorization": f"Bearer {key}"}
    assert client.get("/api/v1/clients", headers=machine).status_code == 200

    _set_billing(superuser, shop, plan_key="starter")  # Sales Rep: MCP since 0031 (OD-2)
    assert client.get("/api/v1/clients", headers=machine).status_code == 200
    assert client.post("/api/v1/clients", headers=machine, json={"company_name": "Acme"}).status_code == 200

    _set_billing(superuser, shop, plan_key="founder")  # back
    assert client.get("/api/v1/clients", headers=machine).status_code == 200

    _set_billing(superuser, shop, status="past_due")  # a payment failed
    failed = client.get("/api/v1/clients", headers=machine)
    assert (failed.status_code, failed.json()["detail"]["code"]) == (402, "payment_required")

    _set_billing(superuser, shop, status="active")  # paid again
    assert client.get("/api/v1/clients", headers=machine).status_code == 200

    _set_billing(superuser, shop, status="canceled")  # canceled
    gone = client.get("/api/v1/clients", headers=machine)
    assert (gone.status_code, gone.json()["detail"]["code"]) == (403, "feature_not_in_plan")


@spine
def test_a_route_made_key_of_a_canceled_workspace_is_refused_on_a_write_route(client, world, superuser, app_engine,
                                                                              monkeypatch):
    shop, member, olive = _founder_workspace(world, superuser, "downco")
    key = client.post(KEYS, headers=olive, json={"name": "Claude"}).json()["key"]
    machine = {"Authorization": f"Bearer {key}"}
    _, proposal_id = _work(client, machine, "Before")
    _set_billing(superuser, shop, status="canceled")  # no plan in force: what refuses MCP since 0031 (OD-2)
    _sync_writer(monkeypatch)

    refused = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal", headers=machine)

    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "feature_not_in_plan"
    app_user = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal", headers=member)
    assert app_user.status_code == 402, app_user.text  # the app: no plan, so no generation either


@spine
def test_a_sales_rep_owner_makes_a_key_in_the_real_core(client, world, superuser):
    """OD-2: spine migration 0031 gives Sales Rep MCP, so its owner makes a key and the key works."""
    shop, _, olive = _founder_workspace(world, superuser, "salesco")
    _set_billing(superuser, shop, plan_key="starter")
    made = client.post(KEYS, headers=olive, json={"name": "Claude"})
    assert made.status_code == 201, made.text
    assert client.get("/api/v1/clients", headers={"Authorization": f"Bearer {made.json()['key']}"}).status_code == 200


@spine
def test_an_owner_whose_subscription_ended_cannot_make_a_key_but_can_list_and_revoke_in_the_real_core(client, world,
                                                                                                    superuser):
    shop, _, olive = _founder_workspace(world, superuser, "repco")
    made = client.post(KEYS, headers=olive, json={"name": "Old"}).json()
    _set_billing(superuser, shop, status="canceled")

    refused = client.post(KEYS, headers=olive, json={"name": "New"})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "feature_not_in_plan")
    assert [item["name"] for item in client.get(KEYS, headers=olive).json()] == ["Old"]
    assert client.delete(f"{KEYS}/{made['id']}", headers=olive).status_code == 200
    assert client.get("/api/v1/clients", headers={"Authorization": f"Bearer {made['key']}"}).status_code == 401


@spine
def test_a_member_and_a_viewer_of_a_founder_workspace_cannot_manage_keys_in_the_real_core(client, world, superuser):
    shop, member, olive = _founder_workspace(world, superuser, "roleco")
    viewer = _bearer(world.member(shop, "vera@roleco.test", "viewer"))
    made = client.post(KEYS, headers=olive, json={"name": "Claude"}).json()
    for headers in (member, viewer):
        assert client.get(KEYS, headers=headers).status_code == 403
        assert client.post(KEYS, headers=headers, json={"name": "Mine"}).status_code == 403
        assert client.delete(f"{KEYS}/{made['id']}", headers=headers).status_code == 403


@spine
def test_an_owner_cannot_revoke_a_key_of_another_workspace_in_the_real_core(client, world, superuser):
    _, _, olive = _founder_workspace(world, superuser, "oneco")
    _, _, other_owner = _founder_workspace(world, superuser, "twoco")
    theirs = client.post(KEYS, headers=other_owner, json={"name": "Theirs"}).json()

    assert client.delete(f"{KEYS}/{theirs['id']}", headers=olive).status_code == 404
    assert client.get(KEYS, headers=olive).json() == []
    assert client.get("/api/v1/clients", headers={"Authorization": f"Bearer {theirs['key']}"}).status_code == 200


@spine
def test_the_keys_of_an_internal_workspace_work_without_a_plan_in_the_real_core(client, world, app_engine):
    acme = world.organization("hoyack-ops")
    with Session(app_engine) as session:
        _, key = api_credentials.create(session, acme, "operator", "member")
        session.commit()
    assert client.get("/api/v1/clients", headers={"Authorization": f"Bearer {key}"}).status_code == 200
