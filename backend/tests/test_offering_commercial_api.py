import json
from decimal import Decimal

import pytest
from sqlmodel import Session, select

from app.models import OfferingCommercial
from app.offer_templates import registry
from app.services.offer_templates import lifecycle
from tests.offer_template_api import BAD_JSON_NUMBERS, JSON, PRICED, clients, make_templated, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import STUB_KEY, stub_template  # noqa: F401
from tests.settings_fixtures import ACME, http, signed_in  # noqa: F401
from tests.test_offerings_api import body as offering_body

C = "/api/v1/offerings/one/commercial"

def test_get_put_validate(signed_in, db_session, stub_template, offer_templates_on):     # FT-04
    make_templated(db_session, "one", organization_id=ACME)
    member = clients(signed_in).member
    got = member.get(C).json()
    assert (got["status"], got["revision"], got["commercial_template"], got["template_version"], got["latest_version"],
            got["has_unpublished_changes"], got["is_active"]) == ("draft", 1, "stub", "1", None, True, False)
    invalid = member.post(C + "/validate").json()                                         # a 200 body
    assert [i["code"] for i in invalid["issues"]] == ["missing_price"] and invalid["ok"] is False
    saved = member.put(C, json={"config": PRICED, "expected_revision": 1})
    assert saved.status_code == 200 and saved.json()["revision"] == 2 and Decimal(saved.json()["config"]["unit_price"]) == 100
    stale = member.put(C, json={"config": PRICED, "expected_revision": 1})               # the second writer of revision 1
    assert stale.status_code == 409 and stale.json()["code"] == "stale_revision" and stale.json()["current"]["revision"] == 2
    assert "revision 2" in stale.json()["detail"]                                         # an MCP caller sees only detail (record 9.7)
    bad = member.put(C, json={"config": {**PRICED, "surprise": 1}, "expected_revision": 2})
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_config"
    assert (bad.json()["issues"][0]["path"], bad.json()["issues"][0]["severity"]) == ("surprise", "error")
    assert "\nsurprise: " in bad.json()["detail"]
    assert member.post(C + "/validate").json() == {"issues": [], "ok": True} and member.get(C).json()["revision"] == 2

def test_legacy_and_missing_offerings(signed_in, stub_template, offer_templates_on):
    owner = clients(signed_in).owner
    assert owner.post("/api/v1/offerings", json=offering_body("legacy_one")).status_code == 201
    assert owner.get("/api/v1/offerings/legacy_one/commercial").json()["code"] == "offering_not_templated"   # 404
    assert owner.get("/api/v1/offerings/nope/commercial").json()["code"] == "offering_not_found"             # 404

def test_an_unknown_template_or_version_fails_closed(signed_in, db_session, stub_template, offer_templates_on):   # AC-21
    make_templated(db_session, "one", organization_id=ACME, commercial_template="consulting")
    make_templated(db_session, "two", organization_id=ACME, template_version="0")
    member = clients(signed_in).member
    assert member.get(C).status_code == 200                                    # still readable
    for url in (C + "/validate", "/api/v1/offerings/two/commercial/validate"):
        refused = member.post(url)
        assert refused.status_code == 409 and refused.json()["code"] == "commercial_template_unavailable"
    assert member.put(C, json={"config": {}, "expected_revision": 1}).json()["code"] == "commercial_template_unavailable"
    make_templated(db_session, "three", organization_id=ACME, config={"commercial_template": "stub", "surprise": 1})
    three = "/api/v1/offerings/three/commercial"                               # stored before the template refused the field
    drifted = member.post(three + "/validate")
    assert drifted.status_code == 409 and drifted.json()["code"] == "stored_config_invalid" and "\nsurprise: " in drifted.json()["detail"]
    assert member.get(three).status_code == 200                                # readable, and a save repairs it
    assert member.put(three, json={"config": PRICED, "expected_revision": 1}).status_code == 200

@pytest.mark.parametrize("raw", BAD_JSON_NUMBERS)
def test_a_configuration_number_that_is_not_finite_or_exact_is_refused(signed_in, db_session, stub_template, offer_templates_on, raw):
    make_templated(db_session, "one", organization_id=ACME, config=PRICED)
    body = '{"config": {"commercial_template": "stub", "unit_price": %s}, "expected_revision": 1}' % raw
    refused = clients(signed_in).member.put(C, content=body, headers=JSON)
    assert refused.status_code == 422 and refused.json()["code"] == "invalid_config"
    assert [i["path"] for i in refused.json()["issues"]] == ["unit_price"] and "\nunit_price: " in refused.json()["detail"]
    row = db_session.exec(select(OfferingCommercial)).one()
    assert (row.revision, json.loads(row.config_json)["unit_price"]) == (1, "100")       # never stored

def test_two_writers_with_one_revision_one_wins(db_session, stub_template, monkeypatch):
    make_templated(db_session, "one", config=PRICED)
    template, raced = registry.get_template(STUB_KEY), []
    parse = template.parse_config
    def the_rival_lands_first(raw):           # between this writer's read of the row and its write
        if not raced:
            raced.append(True)
            with Session(db_session.get_bind()) as other:
                assert lifecycle.put_config(other, "one", {**PRICED, "unit_price": "110"}, 1).revision == 2
        return parse(raw)
    monkeypatch.setattr(template, "parse_config", the_rival_lands_first)
    with pytest.raises(lifecycle.StaleRevision) as lost:
        lifecycle.put_config(db_session, "one", {**PRICED, "unit_price": "120"}, 1)
    assert lost.value.current.revision == 2
    row = db_session.exec(select(OfferingCommercial)).one()
    assert (row.revision, json.loads(row.config_json)["unit_price"]) == (2, "110")       # no lost update
