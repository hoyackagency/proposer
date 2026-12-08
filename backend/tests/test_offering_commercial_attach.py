"""POST /offerings/{key}/commercial: attach a pricing model to an existing offering (Plan 2, B2; FT-04)."""
import pytest
from sqlalchemy import event, update
from sqlalchemy.dialects import postgresql
from sqlmodel import Session, select

from app.core import db, tenancy
from app.models import Campaign, OfferingCommercial, OfferingTemplateActivation
from app.services import offerings
from app.services.offer_templates import Refusal, lifecycle
from tests.offer_template_api import PRICED, clients, make_templated, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import StubConfig, stub_template  # noqa: F401
from tests.settings_fixtures import ACME, GLOBEX, http, signed_in  # noqa: F401

BODY = {"commercial_template": "stub"}
ACTIVATION = "/api/v1/offering-templates/stub/activation"


def plain(session, key, *, active=False, organization_id=ACME) -> Campaign:
    """An offering with no commercial row, as every offering made before the templates."""
    campaign = Campaign(kind="offering", offering_key=key, name=key, is_active=active, organization_id=organization_id)
    session.add(campaign); session.commit()
    return campaign


def url(key: str) -> str:
    return f"/api/v1/offerings/{key}/commercial"


def rows(session) -> int:
    session.expire_all()
    return len(session.exec(select(OfferingCommercial)).all())


def test_only_an_owner_attaches_and_the_result_is_a_draft_at_revision_one(signed_in, db_session, stub_template, offer_templates_on):
    plain(db_session, "plain")
    acme = clients(signed_in)
    assert acme.owner.put(ACTIVATION, json={"enabled": True}).status_code == 200
    for client in (acme.viewer, acme.member, acme.key):
        refused = client.post(url("plain"), json=BODY)
        assert refused.status_code == 403 and refused.json()["code"] == "insufficient_role"
    assert rows(db_session) == 0
    made = acme.owner.post(url("plain"), json=BODY)
    assert made.status_code == 201
    got = made.json()
    assert (got["offering_key"], got["status"], got["revision"], got["commercial_template"], got["template_version"]) == (
        "plain", "draft", 1, "stub", "1")
    assert (got["latest_version"], got["is_active"], got["sample_key"], got["has_unpublished_changes"]) == (None, False, None, True)
    assert got["config"] == StubConfig().model_dump(mode="json")              # the template's default configuration
    assert acme.member.get(url("plain")).json() == got and rows(db_session) == 1
    row = db_session.exec(select(OfferingCommercial)).one()
    assert (row.organization_id, row.import_key) == (ACME, None)
    again = acme.owner.post(url("plain"), json=BODY)
    assert again.status_code == 409 and again.json()["code"] == "offering_already_templated" and rows(db_session) == 1
    saved = acme.member.put(url("plain"), json={"config": PRICED, "expected_revision": 1})   # from here it is any draft
    assert saved.status_code == 200 and saved.json()["revision"] == 2
    assert acme.owner.post("/api/v1/offerings/plain/versions").status_code == 201
    assert acme.owner.get("/api/v1/offerings/plain").json()["is_active"] is True             # publishing activates, as always


def test_each_refusal(signed_in, db_session, stub_template, offer_templates_on):
    plain(db_session, "plain"); plain(db_session, "live", active=True); plain(db_session, "theirs", organization_id=GLOBEX)
    owner = clients(signed_in).owner

    def refused(key, body=BODY):
        answer = owner.post(url(key), json=body)
        return answer.status_code, answer.json().get("code")

    assert refused("nope") == (404, "offering_not_found")
    assert refused("theirs") == (404, "offering_not_found")                     # another organization's: as if it did not exist
    assert refused("plain", {"commercial_template": "consulting"}) == (404, "unknown_commercial_template")
    assert refused("plain") == (409, "commercial_template_disabled")           # no activation row means disabled (record 9.5)
    assert owner.put(ACTIVATION, json={"enabled": True}).status_code == 200
    live = owner.post(url("live"), json=BODY)
    assert (live.status_code, live.json()["code"]) == (409, "offering_active")
    assert "Deactivate the offering first, or clone it" in live.json()["detail"]
    assert owner.get("/api/v1/offerings/live").json()["is_active"] is True       # never silently pulled from the pickers
    for body in ({}, {"commercial_template": "stub", "config": {}}, {"commercial_template": 3}):
        assert owner.post(url("plain"), json=body).status_code == 422
    assert rows(db_session) == 0
    assert owner.patch("/api/v1/offerings/live", json={"is_active": False, "profile": {"key": "live"}}).status_code == 200
    assert refused("live") == (201, None) and rows(db_session) == 1              # deactivated first, as the refusal says


def test_a_templated_offering_is_already_templated_whatever_its_state(signed_in, db_session, stub_template, offer_templates_on):
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    owner = clients(signed_in).owner
    assert owner.post("/api/v1/offerings/one/versions").status_code == 201       # published, so active
    refused = owner.post(url("one"), json=BODY)
    assert (refused.status_code, refused.json()["code"]) == (409, "offering_already_templated")
    assert owner.get(url("one")).json()["revision"] == 1 and rows(db_session) == 1


def test_the_route_is_404_while_the_setting_is_off(http, db_session, stub_template):
    plain(db_session, "plain", organization_id=None)
    answer = http.post(url("plain"), json=BODY)
    assert answer.status_code == 404 and answer.json()["code"] == "offer_templates_disabled" and rows(db_session) == 0


def test_sign_in_off_attaches_with_the_setting_on(http, db_session, stub_template, offer_templates_on):
    plain(db_session, "plain", organization_id=None)
    assert http.put(ACTIVATION, json={"enabled": True}).status_code == 200
    made = http.post(url("plain"), json=BODY)
    assert made.status_code == 201 and made.json()["status"] == "draft" and rows(db_session) == 1


def test_an_offering_activated_while_the_attach_was_running_is_refused(signed_in, db_session, stub_template, offer_templates_on,
                                                                       monkeypatch):
    """The PATCH that activates the offering commits after attach loaded it and before attach looks at `is_active`. attach
    reads the row again under the campaign's row lock, so it sees the activation, refuses and stores nothing. SQLite has
    no row locks: this proves the second read, not the waiting, which only Postgres does."""
    plain(db_session, "racy")
    owner = clients(signed_in).owner
    assert owner.put(ACTIVATION, json={"enabled": True}).status_code == 200
    load, loads = offerings.get_offering, []

    def load_then_lose_the_race(session, key):
        loaded = load(session, key)
        loads.append(loaded.is_active)
        with Session(db.engine) as other:                                       # the activation, committed by another request
            other.exec(update(Campaign).where(Campaign.id == loaded.id).values(is_active=True)); other.commit()
        return loaded

    monkeypatch.setattr(offerings, "get_offering", load_then_lose_the_race)
    refused = owner.post(url("racy"), json=BODY)
    assert loads == [False]                                                     # it was inactive when attach loaded it
    assert (refused.status_code, refused.json().get("code")) == (409, "offering_active") and rows(db_session) == 0


def test_attach_and_activation_lock_the_campaign_before_they_check_it(db_session, stub_template):
    """Both paths ask for the campaign's row lock (FOR UPDATE on Postgres) before they read the commercial row, so one
    waits for the other's commit. The lock is an ORM select: a session held to another organization locks nothing."""
    campaign_id = plain(db_session, "plain").id
    db_session.add(OfferingTemplateActivation(organization_id=ACME, commercial_template="stub", enabled=True)); db_session.commit()
    with Session(db.engine) as ours, Session(db.engine) as theirs:
        tenancy.scope(ours, ACME); tenancy.scope(theirs, GLOBEX)
        seen = []

        @event.listens_for(ours, "do_orm_execute")
        def record(state):
            if state.is_select and not state.is_column_load and not state.is_relationship_load:
                seen.append((state.bind_mapper.class_.__name__,
                             "FOR UPDATE" in str(state.statement.compile(dialect=postgresql.dialect()))))

        _campaign, commercial = lifecycle.attach(ours, "plain", "stub")
        assert commercial.status == "draft"
        assert seen.index(("Campaign", True)) < seen.index(("OfferingCommercial", False))
        seen.clear()
        with pytest.raises(Refusal) as refused:
            lifecycle.refuse_activation(ours, ours.get(Campaign, campaign_id))
        assert refused.value.code == "offering_not_published"
        assert seen.index(("Campaign", True)) < seen.index(("OfferingCommercial", False))
        assert lifecycle.lock_campaign(theirs, campaign_id) is None and lifecycle.lock_campaign(ours, campaign_id).id == campaign_id
