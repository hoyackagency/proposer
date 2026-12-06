"""Migration 0032 against a real `core` (staging plan 4): the owner backfill, its refusal, the CHECK and the composite
foreign keys. Needs AUTH_TEST_POSTGRES_URL and a spine checkout at revision 0020 or later (tests/spine_db.py); skips
without them."""

import os
import uuid

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests import spine_db

pytestmark = pytest.mark.skipif(not spine_db.AVAILABLE,
                                reason="needs AUTH_TEST_POSTGRES_URL and a northstar-spine checkout (SPINE_PATH)")

DATABASE = "proposer_owner_test"
APP_PASSWORD = os.environ.get("AUTH_TEST_APP_PASSWORD", "proposer_app_test")


@pytest.fixture(autouse=True)
def _organization_owners():
    """Overrides tests/conftest.py's fake: here owners are read from the real `core`."""


@pytest.fixture
def world():
    from app.core import db

    superuser = create_engine(spine_db.fresh_spine_database(DATABASE, APP_PASSWORD))
    app = db.make_engine(spine_db.app_url(DATABASE, APP_PASSWORD).render_as_string(hide_password=False))

    class World:
        def run(self, sql, **params):
            with superuser.begin() as conn:
                result = conn.execute(text(sql), params)
                return [dict(r) for r in result.mappings()] if result.returns_rows else []

        def app(self, sql, **params):
            with app.begin() as conn:
                result = conn.execute(text(sql), params)
                return [dict(r) for r in result.mappings()] if result.returns_rows else []

        def alembic(self, action, revision):
            config = db.alembic_config()
            with app.begin() as connection:
                config.attributes["connection"] = connection
                getattr(command, action)(config, revision)

        def revision(self):
            return self.app("SELECT version_num FROM alembic_version")[0]["version_num"]

        def person(self):
            user = self.run("INSERT INTO auth.users (email, email_confirmed_at) VALUES (:e, now()) RETURNING id",
                            e=f"{uuid.uuid4().hex[:8]}@owner.test")[0]["id"]
            self.run("SELECT core.ensure_person(:id)", id=user)
            return user

        def organization(self, *, owner=True):
            org = self.run("INSERT INTO core.organizations (slug, name, kind) VALUES (:s, 'O', 'internal') "
                           "RETURNING id", s=f"o-{uuid.uuid4().hex[:8]}")[0]["id"]
            return org, (self.member(org, "owner") if owner else None)

        def member(self, org, role="member"):
            person = self.person()
            return self.run("INSERT INTO core.memberships (organization_id, person_id, role) VALUES (:o, :p, :r) "
                            "RETURNING id", o=org, p=person, r=role)[0]["id"]

        def proposal(self, org, membership=None, owner=None, **extra):
            client = uuid.uuid4()
            self._insert("client", {"id": client, "company_name": "C", "organization_id": org,
                                    "membership_id": membership})
            proposal = uuid.uuid4()
            values = {"id": proposal, "client_id": client, "title": "P", "organization_id": org,
                      "membership_id": membership, **extra}
            if owner is not None:
                values["owner_membership_id"] = owner
            self._insert("proposal", values)
            return proposal

        def _insert(self, table, values):
            from tests.pipeline.test_migrations import _insert_minimal

            with app.begin() as conn:
                _insert_minimal(conn, table, values)

    yield World()
    app.dispose()
    superuser.dispose()
    spine_db.drop_database(DATABASE)


def test_backfill_private_proposal_owned_by_its_member(world):
    org, _ = world.organization()
    member = world.member(org)
    world.alembic("upgrade", "0031")
    proposal = world.proposal(org, membership=member)
    world.alembic("upgrade", "head")
    assert world.app("SELECT owner_membership_id FROM proposal WHERE id=:id", id=proposal)[0][
        "owner_membership_id"] == member


def test_backfill_shared_proposal_owned_by_earliest_org_owner(world):
    org, owner = world.organization()
    world.member(org, "owner")  # a later owner
    world.alembic("upgrade", "0031")
    proposal = world.proposal(org)
    world.alembic("upgrade", "head")
    assert world.app("SELECT owner_membership_id FROM proposal WHERE id=:id", id=proposal)[0][
        "owner_membership_id"] == owner


def test_backfill_refuses_org_without_owner_and_changes_nothing(world):
    org_a, _ = world.organization()
    org_b, _ = world.organization(owner=False)
    world.alembic("upgrade", "0031")
    world.proposal(org_a)
    world.proposal(org_b)
    with pytest.raises(RuntimeError) as refused:
        world.alembic("upgrade", "head")
    assert str(org_b) in str(refused.value) and str(org_a) not in str(refused.value)
    assert world.revision() == "0031"
    assert world.app("SELECT count(*) AS n FROM information_schema.columns WHERE table_name='proposal' "
                     "AND column_name='owner_membership_id'")[0]["n"] == 0


def test_check_refuses_org_proposal_without_owner(world):
    org, _ = world.organization()
    world.alembic("upgrade", "head")
    with pytest.raises(IntegrityError, match="ck_proposal_owner_required"):
        world.proposal(org)


def test_owner_must_be_a_membership_of_the_same_org(world):
    org, _ = world.organization()
    _, stranger = world.organization()
    world.alembic("upgrade", "head")
    with pytest.raises(IntegrityError, match="fk_proposal_owner_membership"):
        world.proposal(org, owner=stranger)


def test_api_credential_creator_backfilled(world):
    org, owner = world.organization()
    member = world.member(org)
    world.alembic("upgrade", "0031")
    org_key, bound_key = uuid.uuid4(), uuid.uuid4()
    for key, membership in ((org_key, None), (bound_key, member)):
        world._insert("api_credential", {"id": key, "organization_id": org, "membership_id": membership,
                                         "name": "k", "key_prefix": key.hex[:12], "secret_hash": "x",
                                         "role": "member"})
    world.alembic("upgrade", "head")
    creators = {r["id"]: r["created_by_membership_id"]
                for r in world.app("SELECT id, created_by_membership_id FROM api_credential")}
    assert creators == {org_key: owner, bound_key: member}
    assert "fk_api_credential_creator" in {
        fk["name"] for fk in inspect(create_engine(spine_db.app_url(DATABASE, APP_PASSWORD))).get_foreign_keys(
            "api_credential")}
