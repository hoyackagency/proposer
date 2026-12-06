import hashlib
import json
from decimal import Decimal

import pytest
from sqlmodel import Session, select

from app.models import OfferingVersion
from app.schemas.offering import OfferingRead
from app.services.offer_templates import Refusal, lifecycle
from tests.offer_template_api import PRICED, clients, make_templated, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import ACME, http, signed_in  # noqa: F401
from tests.test_offerings_api import body as offering_body

V, C = "/api/v1/offerings/one/versions", "/api/v1/offerings/one/commercial"

def test_publish_edit_republish(signed_in, db_session, stub_template, offer_templates_on):   # AC-03, FT-11
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    acme = clients(signed_in)
    assert acme.member.post(V).status_code == 403 and acme.key.post(V).status_code == 403
    first = acme.owner.post(V)
    v1 = first.json()
    assert first.status_code == 201 and (v1["number"], v1["commercial_template"], v1["template_version"]) == (1, "stub", "1")
    assert set(v1["content"]) == {"offering", "profile", "items", "commercial_template", "template_version", "config"}
    assert set(v1["content"]["offering"]) == {"key", "name", "description", "deliverables", "exclusions", "default_pricing_method"}
    row = db_session.exec(select(OfferingVersion)).one()
    assert hashlib.sha256(row.content_json.encode()).hexdigest() == row.content_hash == v1["content_hash"]
    assert row.content_json == json.dumps(json.loads(row.content_json), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert "unit_cost" not in row.content_json and row.organization_id == ACME
    state = acme.owner.get(C).json()
    assert (state["status"], state["is_active"], state["has_unpublished_changes"], state["latest_version"]) == ("published", True, False, 1)
    again = acme.owner.post(V)
    assert again.status_code == 200 and again.json()["number"] == 1                    # unchanged content: no new version
    # the shipped editor's full-profile PATCH on a published templated offering
    assert acme.owner.patch("/api/v1/offerings/one", json={"name": "Renamed", "is_active": True, "profile": {"key": "one"}}).status_code == 200
    assert acme.owner.get(C).json()["has_unpublished_changes"] is True
    assert acme.member.put(C, json={"config": {**PRICED, "unit_price": "120"}, "expected_revision": 1}).status_code == 200
    assert acme.owner.get(V + "/1").json() == v1                                       # version 1 is unchanged
    second = acme.owner.post(V)
    assert second.status_code == 201 and second.json()["number"] == 2
    assert [v["number"] for v in acme.viewer.get(V).json()] == [2, 1]
    assert acme.viewer.get(V + "/1").json()["content"]["config"] is None
    assert Decimal(acme.member.get(V + "/1").json()["content"]["config"]["unit_price"]) == 100
    assert acme.owner.get(V + "/9").json()["code"] == "version_not_found"

def test_publishing_needs_a_valid_configuration(signed_in, db_session, stub_template, offer_templates_on):   # FT-11
    make_templated(db_session, "one", organization_id=ACME)
    refused = clients(signed_in).owner.post(V)
    assert refused.status_code == 422 and refused.json()["code"] == "offering_invalid"
    assert refused.json()["issues"][0]["code"] == "missing_price" and "\nunit_price: " in refused.json()["detail"]
    assert db_session.exec(select(OfferingVersion)).all() == []

def test_archive_keeps_history_and_stops_changes(signed_in, db_session, stub_template, offer_templates_on):   # AC-19, FT-12
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    acme = clients(signed_in); acme.owner.post(V)
    assert acme.member.post("/api/v1/offerings/one/archive").status_code == 403
    archived = acme.owner.post("/api/v1/offerings/one/archive")
    assert archived.status_code == 200 and (archived.json()["status"], archived.json()["is_active"]) == ("archived", False)
    assert acme.viewer.get(V + "/1").status_code == 200 and acme.owner.post("/api/v1/offerings/one/archive").status_code == 200
    for refused in (acme.owner.post(V), acme.member.put(C, json={"config": PRICED, "expected_revision": 1})):
        assert refused.status_code == 409 and refused.json()["code"] == "offering_archived"
    assert acme.owner.get("/api/v1/offerings").json() == []

def test_only_publishing_activates_a_templated_offering(signed_in, db_session, stub_template, offer_templates_on):   # record 9.5
    draft = make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    owner = clients(signed_in).owner
    by_key, by_id = "/api/v1/offerings/one", f"/api/v1/campaigns/{draft.offering_id}"
    def activation_is_refused():
        for answer in (owner.patch(by_key, json={"is_active": True}), owner.patch(by_id, json={"is_active": True})):
            assert answer.status_code == 409
            assert answer.json() == {"detail": "Publish this offering to make it active.", "code": "offering_not_published"}
        assert owner.get("/api/v1/offerings").json() == []
    activation_is_refused()                                                            # a draft
    saved = owner.patch(by_key, json={"name": "Renamed", "is_active": False, "profile": {"key": "one"}})   # what the editor sends
    assert saved.status_code == 200 and (saved.json()["name"], saved.json()["is_active"]) == ("Renamed", False)
    assert owner.patch(by_id, json={"description": "D", "is_active": False}).json()["description"] == "D"
    assert owner.post(V).status_code == 201                                            # published: both routes accept it
    assert owner.patch(by_key, json={"is_active": True}).status_code == 200 and owner.patch(by_id, json={"is_active": True}).status_code == 200
    owner.post("/api/v1/offerings/one/archive")
    activation_is_refused()                                                            # archived
    owner.post("/api/v1/offerings", json=offering_body("legacy_one", is_active=False))
    assert owner.patch("/api/v1/offerings/legacy_one", json={"is_active": True}).json()["is_active"] is True   # no commercial row: as before
    assert owner.patch("/api/v1/offerings/missing_one", json={"is_active": True}).status_code == 404           # the guard's lookup is not a 500

def test_campaign_delete_and_legacy_offerings(signed_in, db_session, stub_template, offer_templates_on):      # AC-18
    draft = make_templated(db_session, "one", organization_id=ACME)
    owner = clients(signed_in).owner
    refused = owner.delete(f"/api/v1/campaigns/{draft.offering_id}")
    assert refused.status_code == 409 and refused.json()["code"] == "offering_has_commercial"
    legacy = owner.post("/api/v1/offerings", json=offering_body("legacy_one")).json()
    listed = owner.get("/api/v1/offerings").json()                   # the inactive draft is not listed; shape unchanged
    assert listed == [legacy] and set(legacy) == set(OfferingRead.model_fields)
    assert {o["profile"]["key"] for o in owner.get("/api/v1/offerings?include_inactive=true").json()} == {"legacy_one", "one"}
    assert owner.delete(f"/api/v1/campaigns/{legacy['id']}").json() == {"status": "deleted", "campaign_id": legacy["id"]}

@pytest.mark.parametrize("rival_price, outcome", [(None, "one version"), ("120", "conflict")])
def test_two_publishes_at_once_never_make_two_versions(db_session, stub_template, monkeypatch, rival_price, outcome):
    make_templated(db_session, "one", config=PRICED)
    read_latest, raced = lifecycle.latest_version, []
    def a_stale_read(session, offering_id):       # this publisher reads "no version yet"; the rival commits before it inserts
        if raced:
            return read_latest(session, offering_id)
        raced.append(True)
        with Session(db_session.get_bind()) as other:
            if rival_price:
                lifecycle.put_config(other, "one", {**PRICED, "unit_price": rival_price}, 1)
            assert lifecycle.publish(other, "one", actor="rival")[1] is True
        return None
    monkeypatch.setattr(lifecycle, "latest_version", a_stale_read)
    if outcome == "one version":                  # the same content: the rival's version is the answer
        version, created = lifecycle.publish(db_session, "one", actor="me")
        assert (version.number, created) == (1, False)
    else:                                         # other content went out first: 409, never a 500
        with pytest.raises(Refusal) as refused:
            lifecycle.publish(db_session, "one", actor="me")
        assert (refused.value.status, refused.value.code) == (409, "publish_conflict")
    assert [v.number for v in db_session.exec(select(OfferingVersion)).all()] == [1]

def test_plain_text_deliverables_and_exclusions_read_as_empty_lists(signed_in, db_session, stub_template, offer_templates_on):
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    acme = clients(signed_in)
    assert acme.owner.post(V).status_code == 201                                  # a version exists: reads compare content
    for text in ({"default_deliverables_json": "a site survey", "default_exclusions_json": "none"},   # the legacy routes
                 {"default_deliverables_json": '{"not": "a list"}', "default_exclusions_json": "42"}):  # store any string
        assert acme.owner.patch("/api/v1/offerings/one", json=text).status_code == 200
        assert acme.member.get(C).json()["has_unpublished_changes"] is False   # [] as before: nothing visible changed
    put = acme.member.put(C, json={"config": {**PRICED, "unit_price": "120"}, "expected_revision": 1})
    assert put.status_code == 200 and put.json()["has_unpublished_changes"] is True
    published = acme.owner.post(V)
    assert published.status_code == 201
    assert (published.json()["content"]["offering"]["deliverables"], published.json()["content"]["offering"]["exclusions"]) == ([], [])
    archived = acme.owner.post("/api/v1/offerings/one/archive")
    assert archived.status_code == 200 and archived.json()["status"] == "archived"

def test_a_viewer_gets_the_hash_of_the_content_it_sees(signed_in, db_session, stub_template, offer_templates_on):   # as SEC1
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    acme = clients(signed_in)
    assert acme.owner.post(V).status_code == 201
    assert acme.member.put(C, json={"config": {**PRICED, "unit_price": "87.50"}, "expected_revision": 1}).status_code == 200
    assert acme.owner.post(V).json()["number"] == 2                            # differs from version 1 only in config
    stored = {row.number: row.content_hash for row in db_session.exec(select(OfferingVersion)).all()}
    shown = lambda content: hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    seen = {}
    for number in (1, 2):
        viewer, member = acme.viewer.get(f"{V}/{number}").json(), acme.member.get(f"{V}/{number}").json()
        assert viewer["content"]["config"] is None and member["content_hash"] == stored[number]
        assert viewer["content_hash"] != stored[number] and viewer["content_hash"] == shown(viewer["content"])
        seen[number] = viewer["content_hash"]
    assert stored[1] != stored[2] and seen[1] == seen[2]                        # the hidden config changes nothing a viewer holds
    assert {v["number"]: v["content_hash"] for v in acme.viewer.get(V).json()} == seen
    assert {v["number"]: v["content_hash"] for v in acme.member.get(V).json()} == stored
    assert acme.owner.patch("/api/v1/offerings/one", json={"name": "Renamed"}).status_code == 200
    assert acme.owner.post(V).json()["number"] == 3                            # visible content changed: so does its hash
    assert acme.viewer.get(f"{V}/3").json()["content_hash"] not in seen.values()

def test_publish_refuses_a_disabled_template_and_a_stored_config_that_drifted(signed_in, db_session, stub_template, offer_templates_on):
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)        # record 9.5, AC-19
    make_templated(db_session, "two", organization_id=ACME, config={"commercial_template": "stub", "surprise": 1})
    owner = clients(signed_in).owner
    drifted = owner.post("/api/v1/offerings/two/versions")                       # stored before the template refused the field
    assert drifted.status_code == 409 and drifted.json()["code"] == "stored_config_invalid" and "\nsurprise: " in drifted.json()["detail"]
    assert owner.put("/api/v1/offering-templates/stub/activation", json={"enabled": False}).json()["enabled"] is False
    refused = owner.post(V)
    assert refused.status_code == 409 and refused.json()["code"] == "commercial_template_disabled"
    assert db_session.exec(select(OfferingVersion)).all() == [] and owner.get(C).json()["status"] == "draft"
