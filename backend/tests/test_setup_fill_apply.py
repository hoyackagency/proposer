# ruff: noqa: F401,F811
from types import SimpleNamespace

import pytest

from app.core import auth
from app.services.setup_fill.sections import example
from tests.settings_fixtures import CLIENT_ORG, http, key, person, signed_in
from tests.test_setup_fill_autofill import ROOT, block, member

SETTINGS = "/api/v1/settings"


def review(client, doc=None):
    response = client.post(ROOT, data={"text": block(doc or example("master"))})
    assert response.status_code == 200, response.text
    data = response.json()
    return ROOT + "/" + data["id"] + "/apply", [f["path"] for section in data["sections"]
                                               for f in section["fields"] if f["default_accept"]]


def test_only_accepted_fields_are_merged_and_stale_fields_protected(member):
    doc = example("master")
    doc["business"]["identity"]["footer"] = "Proposed"
    url, _ = review(member, doc)
    original = member.get(SETTINGS).json()
    identity = original["settings"]["identity"]
    identity["footer"] = "Handwritten"
    assert member.patch(SETTINGS + "/identity", json=identity,
                        headers={"If-Match": str(original["version"])}).status_code == 200
    name = "business.identity.legal_name"
    payload = {"accept": [name, "business.identity.footer", "services.commercial.default_billing_rate"],
               "edits": {name: "Edited"}}
    response = member.post(url, json=payload)
    assert response.status_code == 200, response.text
    groups = response.json()["groups"]
    assert [g["group"] for g in groups] == ["commercial", "identity"]
    assert {f["status"] for f in groups[1]["fields"]} == {"changed_since_review", "written"}
    updated = member.get(SETTINGS).json()
    assert updated["settings"]["identity"] == {**identity, "legal_name": "Edited"}
    assert updated["version"] == original["version"] + 3
    assert member.post(url, json=payload).status_code == 409
    assert member.get(url.removesuffix("/apply")).json()["applied_at"]


def test_refused_group_keeps_other_results(member):
    url, _ = review(member)
    path = "business.identity.colors"
    data = {"accept": [path, "services.commercial.default_billing_rate"], "edits": {path: {"primary": "#FFFFFF"}}}
    result = member.post(url, json=data).json()
    first, second = result["groups"]
    assert first["status"] == "written" and second["status"] == "refused"
    assert "contrast" in second["fields"][0]["message"]


def test_owner_and_member_scope(member, signed_in, monkeypatch):
    url, _ = review(member)
    body = {"accept": ["business.identity.legal_name"]}
    assert signed_in(person("owner", CLIENT_ORG)).post(url, json=body).status_code == 404
    assert signed_in(key("owner", CLIENT_ORG)).post(url, json=body).status_code == 403
    monkeypatch.setattr(auth, "resolve_membership", lambda *a, person_id, **kw: SimpleNamespace(id=person_id, role="member"))
    assert signed_in(person("member", CLIENT_ORG)).post(url, json=body).status_code == 403


def test_writer_and_first_brief(member):
    doc = example("master")
    entry = doc["experience"]["past_performance"][0]
    entry.update(may_name_client=False, offerings=["Unknown"])
    url, paths = review(member, doc)
    accept = [p for p in paths if not p.startswith(("services.offerings", "contracts.library"))]
    response = member.post(url, json={"accept": accept})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["onboarding_answers"]["proposal"] == doc["proposal"]["brief"]
    assert result["past_performance"][0]["status"] == "created"
    settings = member.get(SETTINGS).json()["settings"]
    assert settings["identity"]["signature"]["name"] == doc["account"]["person"]["full_name"]
    assert settings["writer"]["past_performance"][0]["may_name_client"] is False
    assert settings["writer"]["past_performance"][0]["offerings"] == []
    assert settings["writer"]["policies"] == doc["facts"]["rules"]
    assert settings["writer"]["facts"] == doc["facts"]["facts"]
    assert settings["visuals"]["style_prompt"] == doc["proposal"]["visual_style"]


def test_never_apply_unknown_or_unaccepted_edits(member):
    url, _ = review(member)
    for payload in [{"accept": ["identity.signature_history"]},
                    {"accept": ["business.identity.footer"], "edits": {"account.person.full_name": "Name"}}]:
        assert member.post(url, json=payload).status_code == 422


def test_accepted_offers_and_contracts_and_a_failed_apply_rolls_back(member):
    url, paths = review(member)
    paths.append("services.offerings[0]")  # it has a price, so it is never ticked for the owner
    before = member.get(SETTINGS).json()
    invalid = member.post(url, json={"accept": paths, "edits": {"proposal.brief": "a" * 4001}})
    assert invalid.status_code == 422
    assert member.get(SETTINGS).json() == before
    assert member.get(url.removesuffix("/apply")).json()["applied_at"] is None
    valid = member.post(url, json={"accept": paths})
    assert valid.status_code == 200, valid.text
    data = valid.json()
    assert data["offerings"][0]["status"] == "created"
    assert data["contracts"][0]["status"] == "created"
    assert not data["past_performance"]
    assert all(group["status"] != "refused" for group in data["groups"])


def test_apply_valid_rows_of_mixed_csv(member):
    from app.services.setup_fill.sections import CSV_TEMPLATES
    header = ",".join(CSV_TEMPLATES["past-performance.csv"].headers)
    data = header + "\nFirst,Shop,Market,no,Review,a,b,c\nInvalid,Shop,Market,no,,a,b,c"
    fill = member.post(ROOT, files={"file": ("experience.csv", data)}).json()
    url = ROOT + "/" + fill["id"] + "/apply"
    valid, invalid = fill["sections"][0]["fields"]
    assert member.post(url, json={"accept": [invalid["path"]]}).status_code == 422
    response = member.post(url, json={"accept": [valid["path"]]})
    assert response.status_code == 200, response.text
    assert response.json()["past_performance"][0]["status"] == "created"


def test_visual_style_autofill_keeps_the_existing_scene_direction(member):
    original = member.get(SETTINGS).json()
    direction = "Use one focal point where the routes meet."
    change = member.patch(SETTINGS + "/visuals", json={"scene_direction": direction},
                          headers={"If-Match": str(original["version"])})
    assert change.status_code == 200
    doc = example("master")
    url, _ = review(member, doc)
    result = member.post(url, json={"accept": ["proposal.visual_style"]})
    assert result.status_code == 200
    assert member.get(SETTINGS).json()["settings"]["visuals"] == {
        "style_prompt": doc["proposal"]["visual_style"], "scene_direction": direction,
    }
