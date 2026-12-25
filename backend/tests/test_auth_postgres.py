"""Sign-in against the real thing (NRST-26): a scratch Postgres built the way the shared database is, with the
spine's `core` migrations and roles, then this app's migrations run as `proposer_app`, which the app connects as.

Needs a Postgres server and a northstar-spine checkout, and skips without them:

    AUTH_TEST_POSTGRES_URL   a superuser URL of the server, e.g. postgresql://postgres:postgres@127.0.0.1:5432
    SPINE_PATH               the checkout (default ../northstar-spine, beside this repo)
    AUTH_TEST_DATABASE       the scratch database's name (default proposer_auth_test); the suite drops and creates it
    AUTH_TEST_APP_PASSWORD   proposer_app's password on that server (default proposer_app_test; given only where the
                             role has none)
"""

import os
import re
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session, select

from tests.identity_fixtures import identity_body

REPO_ROOT = Path(__file__).resolve().parents[2]
SPINE_PATH = (REPO_ROOT / os.environ.get("SPINE_PATH", "../northstar-spine")).resolve()
SERVER = os.environ.get("AUTH_TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not SERVER or not (SPINE_PATH / "alembic.ini").is_file(),
    reason="needs AUTH_TEST_POSTGRES_URL and a northstar-spine checkout (SPINE_PATH)",
)

DATABASE = os.environ.get("AUTH_TEST_DATABASE", "proposer_auth_test")
if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", DATABASE):  # it is written into DROP and CREATE DATABASE as it is
    raise RuntimeError("AUTH_TEST_DATABASE has to be a plain lower-case database name")
APP_ROLE = "proposer_app"
APP_PASSWORD = os.environ.get("AUTH_TEST_APP_PASSWORD", "proposer_app_test")


def _urls():
    server = make_url(SERVER).set(drivername="postgresql+psycopg")
    superuser = server.set(database=DATABASE)
    return server.set(database="template1"), superuser, superuser.set(username=APP_ROLE, password=APP_PASSWORD)


@pytest.fixture(scope="module")
def superuser():
    """The scratch database as the server's superuser: how the tests set identities up and clean up."""
    from tests.spine_db import drop_database, fresh_spine_database

    engine = create_engine(fresh_spine_database(DATABASE, APP_PASSWORD))
    yield engine
    engine.dispose()
    drop_database(DATABASE)


@pytest.fixture(scope="module")
def app_engine(superuser):
    """The app's engine: `proposer_app`, whose search_path is its own schema, with this app's migrations applied."""
    from app.core import db

    engine = db.make_engine(_urls()[2].render_as_string(hide_password=False))
    db.run_migrations(engine)
    yield engine
    engine.dispose()


class World:
    """Identity rows, set up as the superuser through the `core` functions, the way the spine's own suite does."""

    def __init__(self, superuser) -> None:
        self._superuser = superuser
        self._admin = None

    def run(self, sql: str, **params) -> list[dict]:
        with self._superuser.begin() as conn:
            result = conn.execute(text(sql), params)
            return [dict(row) for row in result.mappings()] if result.returns_rows else []

    def person(self, email: str) -> uuid.UUID:
        user_id = self.run("INSERT INTO auth.users (email, email_confirmed_at) VALUES (:email, now()) RETURNING id",
                           email=email)[0]["id"]
        self.run("SELECT core.ensure_person(:id)", id=user_id)
        return user_id

    def organization(self, slug: str, *, kind: str = "internal", apps: tuple[str, ...] = ("proposer",)) -> uuid.UUID:
        """A new organization of the kind (internal unless told otherwise; only an internal one may have the
        `proposer` app, so any other kind passes `apps=()`) with the apps a platform admin turned on for it,
        `proposer` unless told otherwise; its only member so far is the admin, as owner."""
        assert kind == "internal" or not apps, "only an internal organization may have the proposer app"
        if self._admin is None:
            self._admin = self.person("platform-admin@hoyack.test")
            self.run("UPDATE core.people SET platform_role = 'admin' WHERE id = :id", id=self._admin)
        organization_id = self.run("SELECT o.id FROM core.create_organization(:admin, :slug, :name, :kind, false) o",
                                   admin=self._admin, slug=slug, name=slug.title(), kind=kind)[0]["id"]
        for app_key in apps:
            self.set_app(organization_id, app_key)
        return organization_id

    def set_app(self, organization_id: uuid.UUID, app_key: str = "proposer", min_role: str = "viewer") -> None:
        self.run("SELECT core.set_organization_app(:admin, :org, :app, :role)", admin=self._admin, org=organization_id,
                 app=app_key, role=min_role)

    def member(self, organization_id: uuid.UUID, email: str, role: str) -> uuid.UUID:
        person_id = self.person(email)
        # An invitation is never for owner: invite as a member, then the admin (an owner) makes the person one.
        self.run("SELECT core.invite_member(:admin, :org, :email, :role)", admin=self._admin, org=organization_id,
                 email=email, role="member" if role == "owner" else role)
        if role == "owner":
            self.run("SELECT core.set_member_role(:admin, :org, :person, 'owner')", admin=self._admin,
                     org=organization_id, person=person_id)
        return person_id


@pytest.fixture
def world(superuser, app_engine):
    yield World(superuser)
    with superuser.begin() as conn:
        conn.execute(text("TRUNCATE auth.users, core.people, core.organizations CASCADE"))
        conn.execute(text("UPDATE core.apps SET allowed_kinds = '{internal}' WHERE key = 'proposer'"))
        conn.execute(text("TRUNCATE proposer.api_credential, proposer.client CASCADE"))
        conn.execute(text("TRUNCATE proposer.org_settings, proposer.settings_event, proposer.generation_usage"))


@pytest.fixture(autouse=True)
def _organization_kinds():
    """Overrides tests/conftest.py's fake of the same name: here the kind is read from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: here the plan is read from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_owners():
    """Overrides tests/conftest.py's fake of the same name: here owners are read from the real `core`."""


@pytest.fixture
def client(app_engine, monkeypatch, world):
    """The app with sign-in on, on the scratch database, checking tokens against tests/auth_tokens.py."""
    from northstar_auth import AuthSettings, NorthstarAuth

    from app.core import auth, db
    from app.core.config import get_settings
    from app.main import app
    from app.services.api_credentials import KEY_PREFIX, resolve_key
    from tests import auth_tokens

    monkeypatch.setattr(db, "engine", app_engine)
    monkeypatch.setattr(get_settings(), "supabase_url", auth_tokens.SUPABASE_URL)
    northstar = NorthstarAuth(AuthSettings(supabase_url=auth_tokens.SUPABASE_URL), connect=app_engine.connect,
                              verifier=auth_tokens.verifier(), key_resolvers={KEY_PREFIX: resolve_key})
    monkeypatch.setattr(auth, "get_auth", lambda: northstar)
    return TestClient(app)  # not entered: no lifespan, so no seeding and no workers


def _bearer(user_id, organization_id=None) -> dict[str, str]:
    from tests import auth_tokens

    headers = {"Authorization": f"Bearer {auth_tokens.mint(user_id)}"}
    if organization_id is not None:
        headers["X-Organization-Id"] = str(organization_id)
    return headers


def test_a_member_is_known_by_name_and_reads_and_writes(client, world):
    acme = world.organization("acme")
    ana = world.member(acme, "ana@acme.test", "member")
    session = client.get("/api/v1/session", headers=_bearer(ana)).json()
    assert session == {"auth": "on", "via": "user", "role": "member",
                       "organization": {"id": str(acme), "slug": "acme"},
                       "person": {"id": str(ana), "email": "ana@acme.test", "display_name": session["person"]["display_name"]}}
    assert client.get("/api/v1/clients", headers=_bearer(ana)).json() == []
    made = client.post("/api/v1/clients", headers=_bearer(ana), json={"company_name": "Globex"})
    assert made.status_code < 300, made.text
    assert [each["company_name"] for each in client.get("/api/v1/clients", headers=_bearer(ana)).json()] == ["Globex"]


def test_membership_key_creates_only_private_records_and_stops_after_removal(client, world, app_engine):
    from app.services.api_credentials import create

    org = world.organization("private-bid", apps=("updraft", "proposer"))
    person = world.member(org, "writer@private-bid.test", "member")
    peer = world.member(org, "peer@private-bid.test", "member")
    membership = world.run(
        "SELECT id FROM core.memberships WHERE organization_id=:org AND person_id=:person", org=org, person=person,
    )[0]["id"]
    with Session(app_engine) as session:
        _, raw = create(session, org, "Updraft test", membership_id=membership)
        session.commit()
    machine = {"Authorization": f"Bearer {raw}"}
    org_header = _bearer(peer, org)
    commercial = client.post("/api/v1/clients", headers=org_header, json={"company_name": "Shared"}).json()
    own = client.post("/api/v1/clients", headers=machine, json={"company_name": "Private"}).json()
    assert [row["id"] for row in client.get("/api/v1/clients", headers=machine).json()] == [own["id"]]
    assert client.get(f"/api/v1/clients/{own['id']}", headers=org_header).status_code == 404
    assert client.get(f"/api/v1/clients/{own['id']}", headers=_bearer(person, org)).status_code == 200
    made = client.post("/api/v1/proposals", headers=machine, json={"client_id": own["id"], "title": "Private bid"})
    assert made.status_code == 200, made.text
    pid = made.json()["id"]
    assert client.get(f"/api/v1/proposals/{pid}", headers=org_header).status_code == 404
    assert client.post("/api/v1/proposals", headers=machine,
                       json={"client_id": commercial["id"], "title": "Cannot attach"}).status_code == 404
    assert client.post(f"/api/v1/proposals/{pid}/visuals/generate", headers=machine).status_code == 403
    assert client.post(f"/api/v1/proposals/{pid}/visuals/generate", headers=_bearer(person, org)).status_code == 409
    assert client.post("/api/v1/catalog/items", headers=_bearer(person, org), json={}).status_code == 403

    world.run("DELETE FROM core.memberships WHERE id=:mid", mid=membership)
    world.run("INSERT INTO core.memberships (organization_id,person_id,role) VALUES (:org,:person,'member')",
              org=org, person=person)
    assert client.get("/api/v1/clients", headers=machine).status_code == 401
    assert client.get(f"/api/v1/proposals/{pid}", headers=_bearer(person, org)).status_code == 404


def test_a_viewer_reads_and_cannot_write(client, world):
    acme = world.organization("acme")
    vera = world.member(acme, "vera@acme.test", "viewer")
    assert client.get("/api/v1/clients", headers=_bearer(vera)).status_code == 200
    refused = client.post("/api/v1/clients", headers=_bearer(vera), json={"company_name": "Globex"})
    assert (refused.status_code, refused.json()["code"]) == (403, "insufficient_role")


def test_someone_in_no_organization_is_refused(client, world):
    nobody = world.person("nobody@nowhere.test")
    refused = client.get("/api/v1/clients", headers=_bearer(nobody))
    assert (refused.status_code, refused.json()["code"]) == (403, "no_organization")


def test_a_token_that_is_not_ours_is_a_401(client, world):
    refused = client.get("/api/v1/clients", headers={"Authorization": "Bearer not-a-token"})
    assert (refused.status_code, refused.json()["code"]) == (401, "invalid_token")


def test_someone_in_two_organizations_says_which(client, world):
    acme, globex = world.organization("acme"), world.organization("globex")
    ana = world.member(acme, "ana@acme.test", "member")
    world.run("SELECT core.invite_member(:admin, :org, 'ana@acme.test', 'viewer')", admin=world._admin, org=globex)
    asked = client.get("/api/v1/session", headers=_bearer(ana))
    assert (asked.status_code, asked.json()["code"]) == (409, "organization_required")
    assert {each["slug"]: each["role"] for each in asked.json()["organizations"]} == {"acme": "member", "globex": "viewer"}
    assert client.get("/api/v1/session", headers=_bearer(ana, globex)).json()["role"] == "viewer"
    other = world.organization("initech")
    refused = client.get("/api/v1/session", headers=_bearer(ana, other))
    assert (refused.status_code, refused.json()["code"]) == (403, "not_a_member")


def test_a_machine_key_acts_for_its_organization_until_revoked(client, world, app_engine):
    from app.services import api_credentials

    acme = world.organization("acme")
    with Session(app_engine) as session:
        credential, key = api_credentials.create(session, acme, "updraft", "member")
        session.commit()
        credential_id = credential.id
    headers = {"Authorization": f"Bearer {key}"}
    session_body = client.get("/api/v1/session", headers=headers).json()
    assert (session_body["via"], session_body["role"], session_body["person"]) == ("api_key", "member", None)
    assert session_body["organization"]["id"] == str(acme)
    assert client.post("/api/v1/clients", headers=headers, json={"company_name": "Globex"}).status_code < 300

    with Session(app_engine) as session:
        api_credentials.revoke(session, credential_id)
        session.commit()
    refused = client.get("/api/v1/session", headers=headers)
    assert (refused.status_code, refused.json()["code"]) == (401, "invalid_api_key")


def test_a_key_whose_organization_is_gone_is_refused(client, world, app_engine):
    from app.services import api_credentials

    with Session(app_engine) as session:
        _, key = api_credentials.create(session, uuid.uuid4(), "orphan", "viewer")
        session.commit()
    refused = client.get("/api/v1/session", headers={"Authorization": f"Bearer {key}"})
    assert (refused.status_code, refused.json()["code"]) == (401, "invalid_api_key")


def _work(client, headers, title: str) -> tuple[str, str]:
    """A client and a proposal made by this caller: their ids."""
    made = client.post("/api/v1/clients", headers=headers, json={"company_name": f"{title} Co"})
    assert made.status_code < 300, made.text
    proposal = client.post("/api/v1/proposals", headers=headers, json={"client_id": made.json()["id"], "title": title, "msa_template": "none"})
    assert proposal.status_code < 300, proposal.text
    return made.json()["id"], proposal.json()["id"]


def test_dashboard_totals_only_counts_the_callers_prices_and_documents(client, world, app_engine):
    from app.models import AgentRun, GeneratedDocument, PricingModel
    from tests.quote_fixtures import draft_with, pricing_model

    acme, globex = world.organization("acme"), world.organization("globex")
    ana = _bearer(world.member(acme, "ana@acme.test", "member"))
    gil = _bearer(world.member(globex, "gil@globex.test", "member"))
    _, ours = _work(client, ana, "Website")
    _, theirs = _work(client, gil, "Store")
    with Session(app_engine) as session:
        for proposal_id, budget in ((ours, 2500), (theirs, 9000)):
            session.add(PricingModel(proposal_id=uuid.UUID(proposal_id), model_type="fixed",
                                     total_project_budget=budget))
            # The totals count what the quote shows: the hours-based price of the written draft.
            model = pricing_model(total_budget=budget, total_hours=budget / 125, milestones=[
                dict(milestone="Work", scope="All of it", hours=budget / 125, estimate=budget)])
            session.add(AgentRun(proposal_id=uuid.UUID(proposal_id), agent_name="proposal_writer", input_json="{}",
                                 output_json=draft_with(model).model_dump_json()))
            session.add(GeneratedDocument(proposal_id=uuid.UUID(proposal_id), format="pdf",
                                          storage_key=proposal_id, filename="Proposal.pdf"))
        session.commit()

    url = "/api/v1/dashboard/summary"
    for headers, budget in ((ana, 2500), (gil, 9000)):
        full = client.get(url, headers=headers).json()
        compact = client.get(url + "?totals_only=true", headers=headers).json()
        assert compact == {"totals": full["totals"], "pipeline": full["pipeline"]}
        assert compact["totals"]["pipeline_value"] == budget
        assert compact["totals"]["client_count"] == compact["totals"]["generated_document_count"] == 1


def test_two_organizations_do_not_see_each_others_work(client, world, superuser):
    acme, globex = world.organization("acme"), world.organization("globex")
    ana = _bearer(world.member(acme, "ana@acme.test", "member"))
    gil = _bearer(world.member(globex, "gil@globex.test", "member"))
    acme_client, acme_proposal = _work(client, ana, "Acme site")
    globex_client, globex_proposal = _work(client, gil, "Globex app")

    with superuser.connect() as conn:  # each row was given its maker's organization
        owners = dict(conn.execute(text("select title, organization_id from proposer.proposal")).all())
    assert owners == {"Acme site": acme, "Globex app": globex}

    assert [each["title"] for each in client.get("/api/v1/proposals", headers=ana).json()] == ["Acme site"]
    assert [each["company_name"] for each in client.get("/api/v1/clients", headers=gil).json()] == ["Globex app Co"]
    assert client.get("/api/v1/dashboard/summary", headers=ana).json()["totals"]["proposal_count"] == 1

    # Another organization's ids answer as ids that do not exist: read, write, nested, in the query, in the body.
    for method, path in (
        ("GET", f"/api/v1/proposals/{globex_proposal}"),
        ("PATCH", f"/api/v1/proposals/{globex_proposal}"),
        ("DELETE", f"/api/v1/proposals/{globex_proposal}"),
        ("GET", f"/api/v1/proposals/{globex_proposal}/documents"),
        ("POST", f"/api/v1/proposals/{globex_proposal}/qa"),
        ("GET", f"/api/v1/clients/{globex_client}"),
        ("DELETE", f"/api/v1/clients/{globex_client}"),
        ("GET", f"/api/v1/llm/usage?proposal_id={globex_proposal}"),
        ("GET", f"/api/v1/proposals?client_id={globex_client}"),
    ):
        refused = client.request(method, path, headers=ana, json={})
        assert refused.status_code == 404, (method, path, refused.status_code, refused.text)
    borrowed = client.post("/api/v1/proposals", headers=ana, json={"client_id": globex_client, "title": "Borrowed", "msa_template": "none"})
    assert (borrowed.status_code, borrowed.json()["detail"]) == (404, "Client not found")

    # Nothing of Globex's was touched, and Globex still reads it.
    assert client.get(f"/api/v1/proposals/{globex_proposal}", headers=gil).status_code == 200
    assert client.get(f"/api/v1/proposals/{acme_proposal}", headers=ana).status_code == 200


def test_a_machine_key_works_in_its_own_organization_only(client, world, app_engine):
    from app.services import api_credentials

    acme, globex = world.organization("acme"), world.organization("globex")
    gil = _bearer(world.member(globex, "gil@globex.test", "member"))
    _, globex_proposal = _work(client, gil, "Globex app")
    with Session(app_engine) as session:
        _, key = api_credentials.create(session, acme, "updraft", "member")
        session.commit()
    updraft = {"Authorization": f"Bearer {key}"}
    assert client.get("/api/v1/proposals", headers=updraft).json() == []
    assert client.get(f"/api/v1/proposals/{globex_proposal}", headers=updraft).status_code == 404
    _, made = _work(client, updraft, "Bid")
    assert client.get(f"/api/v1/proposals/{made}", headers=updraft).status_code == 200
    assert client.get(f"/api/v1/proposals/{made}", headers=gil).status_code == 404


def test_keys_to_tenant_tables_carry_the_organization(app_engine):
    """The spine's rule for an app schema (northstar-auth README, "Checking the app's foreign keys")."""
    from northstar_auth.testing import single_column_references_to_tenant_tables

    with app_engine.connect() as conn:
        assert conn.scalar(text("select to_regclass('proposer.api_credential') is not null"))
        assert single_column_references_to_tenant_tables(conn, "proposer") == []


def test_a_route_is_refused_to_an_organization_without_the_proposer_app(client, world):
    bare = world.organization("bare", apps=())
    ben = world.member(bare, "ben@bare.test", "member")
    for method, path in (("GET", "/api/v1/clients"), ("GET", "/api/v1/session"), ("POST", "/api/v1/clients")):
        refused = client.request(method, path, headers=_bearer(ben), json={"company_name": "Globex"})
        assert (refused.status_code, refused.json()["code"], refused.json()["app"]) == (403, "app_not_enabled", "proposer")
        assert refused.json()["error"] == refused.json()["detail"] and refused.json()["error"]  # `detail` stays for the UI
    assert client.get("/health").status_code == 200  # open routes are untouched


def test_a_route_is_allowed_to_an_organization_with_the_proposer_app(client, world):
    acme = world.organization("acme")
    ana = world.member(acme, "ana@acme.test", "member")
    assert client.get("/api/v1/clients", headers=_bearer(ana)).status_code == 200
    # Turning the app off applies to the very next request; turning it on again restores it.
    world.run("SELECT core.unset_organization_app(:admin, :org, 'proposer')", admin=world._admin, org=acme)
    refused = client.get("/api/v1/clients", headers=_bearer(ana))
    assert (refused.status_code, refused.json()["code"]) == (403, "app_not_enabled")
    world.set_app(acme)
    assert client.get("/api/v1/clients", headers=_bearer(ana)).status_code == 200


def test_the_app_can_need_a_higher_role_than_the_one_the_route_needs(client, world):
    acme = world.organization("acme", apps=())  # a fresh row, so the role is set whether or not set_app upserts
    world.set_app(acme, "proposer", "member")
    vera = world.member(acme, "vera@acme.test", "viewer")
    refused = client.get("/api/v1/clients", headers=_bearer(vera))
    assert (refused.status_code, refused.json()["code"]) == (403, "app_not_enabled")


def test_a_machine_key_needs_the_proposer_app(client, world, app_engine):
    from app.services import api_credentials

    bare = world.organization("bare", apps=())
    with Session(app_engine) as session:
        _, key = api_credentials.create(session, bare, "updraft", "member")
        session.commit()
    headers = {"Authorization": f"Bearer {key}"}
    refused = client.get("/api/v1/clients", headers=headers)
    assert (refused.status_code, refused.json()["code"]) == (403, "app_not_enabled")
    world.set_app(bare)
    assert client.get("/api/v1/clients", headers=headers).status_code == 200


def test_the_signed_sfh_integration_route_does_not_check_the_app(client, world, monkeypatch):
    """The signed handoff is its own auth mode (CONTRACTS.md section 3): the signature, replay protection and the
    organization in it are the check, not the `proposer` app. This pins that policy."""
    from app.core.config import get_settings
    from tests import test_sales_funnel as sfh

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", sfh.SECRET)
    bare = world.organization("bare", apps=())
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", bare)
    body = sfh.brief(organization_id=bare)
    received = client.post("/api/v1/integrations/sales-funnel-hub/handoffs", content=body,
                           headers=sfh.headers(body, organization_id=bare))
    assert received.status_code == 202, received.text


def saved_display_name(world, person_id) -> str:
    return world.run("SELECT display_name FROM core.people WHERE id = :id", id=person_id)[0]["display_name"]


def test_only_an_owner_changes_settings_and_a_key_only_reads_them(client, world, app_engine):
    from app.services import api_credentials

    acme = world.organization("acme")
    olive, mo, vi = (world.member(acme, f"{n}@acme.test", r) for n, r in (("olive", "owner"), ("mo", "member"), ("vi", "viewer")))
    first = client.get("/api/v1/settings", headers=_bearer(olive, acme)).json()
    assert first["organization_id"] == str(acme) and first["version"] == 1
    saved = client.patch("/api/v1/settings/identity", headers=_bearer(olive, acme) | {"If-Match": "1"}, json=identity_body(prepared_by="Acme Desk"))
    assert saved.status_code == 200 and saved.json()["version"] == 2
    assert client.get("/api/v1/settings/history", headers=_bearer(olive, acme)).json()[0]["actor_name"] == saved_display_name(world, olive)
    for who in (mo, vi):
        assert client.get("/api/v1/settings", headers=_bearer(who, acme)).json()["settings"]["internal_pricing"] is None
    assert client.patch("/api/v1/settings/identity", headers=_bearer(mo, acme) | {"If-Match": "2"},
                        json=identity_body(prepared_by="X")).json()["code"] == "insufficient_role"
    with Session(app_engine) as session:
        _, key = api_credentials.create(session, acme, "updraft", "member")
        session.commit()
    as_key = {"Authorization": f"Bearer {key}"}
    assert client.get("/api/v1/company-profile", headers=as_key).json()["rate_floor"] == 175.0
    assert client.put("/api/v1/company-profile", headers=as_key, json={}).json()["code"] == "machine_key_read_only"


def test_a_bound_key_reads_internal_pricing_only_through_an_owners_membership(client, world, app_engine):
    from app.schemas.org_settings import INTERNAL_PROFILE_FIELDS
    from app.services import api_credentials

    org = world.organization("bound-keys", apps=("updraft", "proposer"))
    olive, mo, vi = (world.member(org, f"{n}@bound-keys.test", r) for n, r in (("olive", "owner"), ("mo", "member"), ("vi", "viewer")))
    keys = {}
    for who, role in ((olive, "owner"), (mo, "member"), (vi, "viewer")):
        membership = world.run("SELECT id FROM core.memberships WHERE organization_id=:org AND person_id=:person",
                               org=org, person=who)[0]["id"]
        with Session(app_engine) as session:
            _, keys[role] = api_credentials.create(session, org, f"updraft {role}", "member", membership_id=membership)
            session.commit()
    for role in ("member", "viewer"):
        as_key = {"Authorization": f"Bearer {keys[role]}"}
        read = client.get("/api/v1/settings", headers=as_key)
        assert read.status_code == 200 and read.json()["settings"]["internal_pricing"] is None, read.text
        profile = client.get("/api/v1/company-profile", headers=as_key)
        assert profile.status_code == 200 and INTERNAL_PROFILE_FIELDS.isdisjoint(profile.json()), profile.text
    as_owner = {"Authorization": f"Bearer {keys['owner']}"}
    assert client.get("/api/v1/settings", headers=as_owner).json()["settings"]["internal_pricing"]["rate_floor"] == 175.0
    assert client.get("/api/v1/company-profile", headers=as_owner).json()["rate_floor"] == 175.0


def test_one_organizations_settings_are_not_anothers(client, world):
    acme, globex = world.organization("acme"), world.organization("globex")
    olive = world.member(acme, "olive@acme.test", "owner"); gus = world.member(globex, "gus@globex.test", "owner")
    client.get("/api/v1/settings", headers=_bearer(olive, acme))
    client.patch("/api/v1/settings/identity", headers=_bearer(olive, acme) | {"If-Match": "1"}, json=identity_body(prepared_by="Acme Desk"))
    assert client.get("/api/v1/settings", headers=_bearer(gus, globex)).json()["settings"]["identity"]["prepared_by"] == "Brandon Cross"


def test_organization_kind_reads_core_and_a_client_organization_starts_neutral(client, world, app_engine):
    from app.core import auth
    from app.models import OrgSettingsRow
    from app.services import company_profile

    acme, shop = world.organization("acme"), world.organization("shop", kind="client", apps=())
    assert (auth.organization_kind(acme), auth.organization_kind(shop), auth.organization_kind(uuid.uuid4())) == ("internal", "client", None)
    with Session(app_engine) as session:   # unscoped, as a job's session is
        assert company_profile.get_profile(session, shop).prepared_by == "Proposal team"
        assert company_profile.get_profile(session, acme).prepared_by == "Brandon Cross"
        assert session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id.in_([acme, shop]))).all() == []


def test_the_cover_prints_the_workspaces_name_from_core_until_somebody_types_one(client, world, app_engine):
    from app.models import Proposal
    from app.services import company_profile

    acme, shop = world.organization("acme"), world.organization("shop", kind="client", apps=())
    of = lambda organization_id: Proposal(title="T", organization_id=organization_id)  # noqa: E731
    assert company_profile.prepared_by(of(shop)) == company_profile.workspace_name(shop) == "Shop"
    assert company_profile.prepared_by(of(acme)) == "Brandon Cross"  # a typed name
    assert company_profile.prepared_by(of(uuid.uuid4())) == "Proposal team"  # no such workspace
    world.run("UPDATE core.organizations SET name = :name WHERE id = :id", name="  Corner \n Shop ", id=shop)
    with Session(app_engine) as session:   # unscoped, as a job's session is
        assert company_profile.printed_identity(session, shop).prepared_by == "Corner Shop"
        assert company_profile.get_profile(session, shop).prepared_by == "Proposal team"


def test_the_plan_in_core_limits_proposals_and_revisions_and_a_subscription_sets_them(client, world, app_engine,
                                                                                       superuser):
    """NRST-122 end to end against `core` 0018: an internal organization is on `internal`, which limits nothing; an
    organization that has not subscribed is on `none` and is refused with plan_required; on `free` the fourth proposal
    of the month and a proposal's fourth revision are refused; a live subscription to `enterprise` lifts both."""
    from app.core import auth
    from app.models import GenerationUsage

    acme = world.organization("acme")
    assert (auth.organization_plan(acme).key, dict(auth.organization_plan(acme).limits)) == ("internal", {})
    # Proposer for an outside organization (seeded for internal ones only in 0010).
    world.run("UPDATE core.apps SET allowed_kinds = '{internal,client}' WHERE key = 'proposer'")
    shop = world.organization("shop", kind="client", apps=())
    world.set_app(shop)
    sam = _bearer(world.member(shop, "sam@shop.test", "member"))
    _, proposal_id = _work(client, sam, "Portal")
    write = f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true"

    usage = client.get("/api/v1/usage", headers=sam).json()
    assert (usage["plan"], usage["plan_required"], usage["proposals"]["limit"]) == ("none", True, 0)
    refused = client.post(write, headers=sam, json={"input_text": "Notes."})
    assert refused.status_code == 402, refused.text
    assert (refused.json()["detail"]["code"], refused.json()["detail"]["limit_kind"]) == (
        "plan_required", "proposals_per_month")

    with superuser.begin() as conn:
        conn.execute(text("INSERT INTO core.organization_billing (organization_id, plan_key, status) "
                          "VALUES (:org, 'free', 'active')"), {"org": shop})
    plan = auth.organization_plan(shop)
    assert (plan.key, plan.limit("proposals_per_month"), plan.limit("revisions_per_proposal")) == ("free", 3, 3)
    with Session(app_engine) as session:  # the proposal written and revised three times, and two more proposals
        for written in [uuid.UUID(proposal_id)] * 4 + [uuid.uuid4(), uuid.uuid4()]:
            session.add(GenerationUsage(organization_id=shop, written_proposal_id=written, agent_run_id=uuid.uuid4()))
        session.commit()
    usage = client.get("/api/v1/usage", headers=sam).json()
    assert (usage["plan"], usage["plan_required"], usage["revisions_per_proposal"]) == ("free", False, 3)
    assert usage["proposals"] == {"used": 3, "in_progress": 0, "limit": 3, "reached": True}
    assert client.get(f"/api/v1/proposals/{proposal_id}/usage", headers=sam).json() == {
        "revisions": {"used": 3, "in_progress": 0, "limit": 3, "reached": True}, "written": True}

    refused = client.post(write, headers=sam, json={"input_text": "Notes."})
    assert refused.status_code == 402, refused.text
    assert (refused.json()["detail"]["code"], refused.json()["detail"]["limit_kind"]) == (
        "generation_limit_reached", "revisions_per_proposal")
    _, other = _work(client, sam, "Intranet")
    refused = client.post(f"/api/v1/proposals/{other}/agents/write-from-input?background=true", headers=sam,
                          json={"input_text": "Notes."})
    assert refused.status_code == 402, refused.text
    assert refused.json()["detail"]["limit_kind"] == "proposals_per_month"

    with superuser.begin() as conn:
        conn.execute(text("UPDATE core.organization_billing SET plan_key = 'enterprise' WHERE organization_id = :org"),
                     {"org": shop})
    queued = client.post(write, headers=sam, json={"input_text": "Notes."})
    assert queued.status_code == 202, queued.text
    usage = client.get("/api/v1/usage", headers=sam).json()
    assert (usage["plan"], usage["proposals"]["limit"], usage["revisions_per_proposal"]) == ("enterprise", None, None)


def test_another_organizations_capped_proposal_is_not_found_and_tells_nothing_of_its_plan(client, world, app_engine,
                                                                                         superuser):
    """A section regeneration or the usage of another organization's proposal is a 404, before any limit is asked:
    the body names neither the proposal's plan nor its usage."""
    from app.models import GenerationUsage

    world.run("UPDATE core.apps SET allowed_kinds = '{internal,client}' WHERE key = 'proposer'")
    shop = world.organization("shop", kind="client", apps=())
    world.set_app(shop)
    sam = _bearer(world.member(shop, "sam@shop.test", "member"))
    with superuser.begin() as conn:
        conn.execute(text("INSERT INTO core.organization_billing (organization_id, plan_key, status) "
                          "VALUES (:org, 'free', 'active')"), {"org": shop})
    _, proposal_id = _work(client, sam, "Portal")
    with Session(app_engine) as session:  # written and revised three times: capped
        for _ in range(4):
            session.add(GenerationUsage(organization_id=shop, written_proposal_id=uuid.UUID(proposal_id),
                                        agent_run_id=uuid.uuid4()))
        session.commit()
    regenerate = f"/api/v1/proposals/{proposal_id}/agents/draft/regenerate-section"
    assert client.post(regenerate, headers=sam, json={"section_key": "pricing"}).status_code == 402

    acme = world.organization("acme")
    ana = _bearer(world.member(acme, "ana@acme.test", "member"))
    for response in (client.post(regenerate, headers=ana, json={"section_key": "pricing"}),
                     client.get(f"/api/v1/proposals/{proposal_id}/usage", headers=ana)):
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Proposal not found"}


def test_managed_signed_sfh_handoff_isolated_per_entitled_org(client, world, monkeypatch):
    from app.core.config import get_settings
    from app.services.sales_funnel import handoff_signing_key
    from tests import test_sales_funnel as sfh

    settings = get_settings()
    monkeypatch.setattr(settings, "sales_proposer_master_key", "test-handoff-master")
    acme = world.organization("acme-handoff", apps=("sales-funnel-hub", "proposer"))
    beta = world.organization("beta-handoff", apps=("sales-funnel-hub",))
    first_key, second_key = [handoff_signing_key("test-handoff-master", org) for org in (acme, beta)]
    endpoint = "/api/v1/integrations/sales-funnel-hub/handoffs"

    def send(org, secret):
        body = sfh.brief(organization_id=org)
        return client.post(endpoint, content=body, headers=sfh.headers(body, organization_id=org, secret=secret))

    first = send(acme, first_key)
    assert first.status_code == 202, first.text
    assert send(beta, first_key).status_code == 401
    assert send(beta, second_key).status_code == 403
    world.set_app(beta, "proposer")
    assert send(beta, second_key).status_code == 202
    status_path = first.json()["statusPath"]

    def status(org, secret):
        return client.get(status_path, headers=sfh.headers(b"", method="GET", path=status_path,
                                                          organization_id=org, idempotency=False, secret=secret))

    assert status(beta, second_key).status_code == 404
    assert status(acme, first_key).status_code == 200
    world.run("select core.unset_organization_app(:admin,:org,'sales-funnel-hub')", admin=world._admin, org=acme)
    assert status(acme, first_key).status_code == 403
