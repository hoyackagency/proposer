"""GET /settings, PATCH /settings/{group} and GET /settings/history (Unified Settings step 3)."""

import pytest

from app.main import app
from tests.identity_fixtures import identity_body
from tests.settings_fixtures import ACME, bound_key, http, key, person, signed_in  # noqa: F401


def test_sign_in_off_reads_and_writes_the_null_row_with_internal_pricing(http):
    doc = http.get("/api/v1/settings")
    assert doc.status_code == 200 and doc.headers["ETag"] == '"1"'
    body = doc.json()
    assert body["organization_id"] is None and body["version"] == 1 and body["settings"]["internal_pricing"]["rate_floor"] == 175.0
    saved = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="Desk"), headers={"If-Match": '"1"'})
    assert saved.status_code == 200 and saved.json()["version"] == 2
    assert http.get("/api/v1/settings/history").json()[0]["actor_name"] == "Sign-in off"


def test_an_owner_first_read_creates_the_organizations_row(signed_in):
    client = signed_in(person("owner"))
    assert client.get("/api/v1/settings").json()["organization_id"] == str(ACME)
    assert [e["group"] for e in client.get("/api/v1/settings/history").json()] == ["created"]


def test_a_member_and_a_viewer_read_without_internal_pricing_and_cannot_write(signed_in):
    for role in ("member", "viewer"):
        client = signed_in(person(role))
        assert client.get("/api/v1/settings").json()["settings"]["internal_pricing"] is None
    member = signed_in(person("member"))
    refused = member.patch("/api/v1/settings/identity", json=identity_body(prepared_by="X"), headers={"If-Match": "1"})
    assert (refused.status_code, refused.json()["code"]) == (403, "insufficient_role")
    assert member.get("/api/v1/settings/history").status_code == 403


def test_a_machine_key_reads_internal_pricing_and_cannot_write(signed_in):
    client = signed_in(key())
    assert client.get("/api/v1/settings").json()["settings"]["internal_pricing"]["upwork_fee_percent"] == 10.0
    refused = client.patch("/api/v1/settings/identity", json=identity_body(prepared_by="X"), headers={"If-Match": "1"})
    assert (refused.status_code, refused.json()["code"]) == (403, "machine_key_read_only")
    assert client.get("/api/v1/settings/history").status_code == 403


def test_a_bound_key_reads_internal_pricing_only_when_its_membership_is_an_owners(signed_in):
    for membership_role in ("member", "viewer"):
        client = signed_in(bound_key("viewer" if membership_role == "viewer" else "member"), membership_role)
        read = client.get("/api/v1/settings")
        assert read.status_code == 200 and read.json()["settings"]["internal_pricing"] is None
    owner = signed_in(bound_key("member"), membership_role="owner")
    assert owner.get("/api/v1/settings").json()["settings"]["internal_pricing"]["rate_floor"] == 175.0


def test_a_key_reads_settings_but_not_history_and_cannot_patch(signed_in):
    client = signed_in(key())
    assert client.get("/api/v1/settings").status_code == 200
    history = client.get("/api/v1/settings/history")
    assert (history.status_code, history.json()["code"]) == (403, "insufficient_role")
    assert history.json()["detail"] == "Only an owner of the organization can read the change history."
    refused = client.patch("/api/v1/settings/identity", json=identity_body(prepared_by="X"), headers={"If-Match": "1"})
    assert (refused.status_code, refused.json()["code"]) == (403, "machine_key_read_only")


def test_a_stale_if_match_is_409_with_the_current_document(http):
    http.get("/api/v1/settings")
    http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"), headers={"If-Match": "1"})
    stale = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="B"), headers={"If-Match": "1"})
    assert stale.status_code == 409
    assert stale.json()["code"] == "settings_version_conflict"
    assert stale.json()["current"]["version"] == 2 and stale.json()["current"]["settings"]["identity"]["prepared_by"] == "A"


def test_the_conflict_says_someone_else_changed_them_and_an_owner_sees_internal_pricing(signed_in):
    owner = signed_in(person("owner"))
    owner.get("/api/v1/settings")
    owner.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"), headers={"If-Match": "1"})
    stale = owner.patch("/api/v1/settings/identity", json=identity_body(prepared_by="B"), headers={"If-Match": "1"})
    assert stale.status_code == 409 and stale.json()["detail"] == "Someone else changed these settings."
    assert stale.json()["current"]["settings"]["internal_pricing"]["rate_floor"] == 175.0


def test_if_match_is_required_and_must_be_a_version(http):
    http.get("/api/v1/settings")
    missing = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"))
    bad = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"), headers={"If-Match": "abc"})
    assert (missing.status_code, missing.json()["code"]) == (428, "if_match_required")
    assert missing.json()["detail"] == "Send If-Match with the settings version you started from."
    assert (bad.status_code, bad.json()["code"]) == (400, "if_match_invalid")
    assert bad.json()["detail"] == "If-Match must be a settings version number."
    assert http.get("/api/v1/settings").json()["version"] == 1


def test_a_weak_or_quoted_if_match_is_a_version_and_the_save_sends_the_new_etag(http):
    http.get("/api/v1/settings")
    saved = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"), headers={"If-Match": 'W/"1"'})
    assert saved.status_code == 200 and saved.headers["ETag"] == '"2"'
    again = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="B"), headers={"If-Match": '"2"'})
    assert again.status_code == 200 and again.json()["version"] == 3


def test_the_whole_group_is_validated_and_unknown_keys_are_refused(http):
    http.get("/api/v1/settings")
    assert http.patch("/api/v1/settings/internal_pricing", json={"rate_floor": -1}, headers={"If-Match": "1"}).status_code == 422
    assert http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A") | {"slogan": "B"}, headers={"If-Match": "1"}).status_code == 422
    unknown = http.patch("/api/v1/settings/branding", json={}, headers={"If-Match": "1"})
    assert (unknown.status_code, unknown.json()["code"]) == (404, "unknown_settings_group")
    assert unknown.json()["detail"] == "No settings group branding."


def test_a_refused_field_is_a_422_in_fastapis_shape_with_a_body_location(http):
    http.get("/api/v1/settings")
    refused = http.patch("/api/v1/settings/internal_pricing", json={"rate_floor": -1}, headers={"If-Match": "1"})
    assert [error["loc"] for error in refused.json()["detail"]] == [["body", "rate_floor"]]
    assert http.get("/api/v1/settings").json()["version"] == 1


def test_a_rule_across_the_group_is_a_422_at_the_body(http):
    http.get("/api/v1/settings")
    entry = {"id": "one", "title": "T", "client_type": "C", "summary": "S"}
    refused = http.patch("/api/v1/settings/writer", json={"past_performance": [entry, entry]}, headers={"If-Match": "1"})
    assert refused.status_code == 422 and refused.json()["detail"][0]["loc"] == ["body"]
    assert "past_performance ids must be unique" in refused.json()["detail"][0]["msg"]


def test_an_if_match_with_an_unclosed_quote_is_not_a_version(http):
    http.get("/api/v1/settings")
    refused = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="A"), headers={"If-Match": '"1'})
    assert (refused.status_code, refused.json()["code"]) == (400, "if_match_invalid")


def test_patch_with_the_same_values_keeps_the_version(http):
    http.get("/api/v1/settings")
    same = http.patch("/api/v1/settings/identity", json=identity_body(prepared_by="Brandon Cross"), headers={"If-Match": "1"})
    assert same.status_code == 200 and same.json()["version"] == 1 and len(http.get("/api/v1/settings/history").json()) == 1


def test_history_is_newest_first_and_limited(http):
    http.get("/api/v1/settings")
    for version, name in ((1, "A"), (2, "B")):
        http.patch("/api/v1/settings/identity", json=identity_body(prepared_by=name), headers={"If-Match": str(version)})
    assert [e["version"] for e in http.get("/api/v1/settings/history?limit=2").json()] == [3, 2]
    assert http.get("/api/v1/settings/history?limit=0").status_code == 422
    assert http.get("/api/v1/settings/history?limit=201").status_code == 422


def test_the_openapi_document_names_the_operations_and_the_conflict_model():
    schema = app.openapi()
    paths = schema["paths"]
    assert paths["/api/v1/settings"]["get"]["operationId"] == "read_settings_api_v1_settings_get"
    patch = paths["/api/v1/settings/{group}"]["patch"]
    assert patch["operationId"] == "update_settings_group_api_v1_settings__group__patch"
    assert patch["responses"]["409"]["content"]["application/json"]["schema"]["$ref"].endswith("/SettingsConflict")
    assert paths["/api/v1/settings/history"]["get"]["operationId"] == "read_settings_history_api_v1_settings_history_get"
    conflict = schema["components"]["schemas"]["SettingsConflict"]
    assert set(conflict["required"]) == {"detail", "code", "current"}


def test_an_owner_sets_margin_defaults_and_a_member_never_reads_them(signed_in):
    owner, member = signed_in(person("owner")), signed_in(person("member"))
    body = {"upwork_fee_percent": 10, "rate_floor": 175, "labor_cost_rates": None,
            "margin_defaults": {"default": "0.35", "by_category": {"endpoints": "0.4", "seat_care": 0.25}}}
    saved = owner.patch("/api/v1/settings/internal_pricing", json=body, headers={"If-Match": "1"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["internal_pricing"]["margin_defaults"] == {
        "default": "0.35", "by_category": {"endpoints": "0.4", "seat_care": "0.25"}}
    assert owner.get("/api/v1/settings").json()["settings"]["internal_pricing"]["margin_defaults"]["default"] == "0.35"
    assert member.get("/api/v1/settings").json()["settings"]["internal_pricing"] is None
    cleared = owner.patch("/api/v1/settings/internal_pricing", json={**body, "margin_defaults": None}, headers={"If-Match": "2"})
    assert cleared.json()["settings"]["internal_pricing"]["margin_defaults"] is None


@pytest.mark.parametrize("bad, where", [
    ({"default": "1", "by_category": {}}, ["default"]), ({"default": "-0.1", "by_category": {}}, ["default"]),
    ({"default": None, "by_category": {"endpoints": "1"}}, ["by_category", "endpoints"]),
    ({"default": None, "by_category": {"Bad Slug": "0.2"}}, ["by_category", "Bad Slug"]),
    ({"default": "0.1234567", "by_category": {}}, ["default"]), ({"default": "NaN", "by_category": {}}, ["default"]),
    ({"default": None, "by_category": {}, "extra": 1}, ["extra"]),
])
def test_margin_defaults_outside_the_rules_are_refused(signed_in, bad, where):
    owner = signed_in(person("owner"))
    body = {"upwork_fee_percent": 10, "rate_floor": 175, "labor_cost_rates": None, "margin_defaults": bad}
    refused = owner.patch("/api/v1/settings/internal_pricing", json=body, headers={"If-Match": "1"})
    assert refused.status_code == 422
    assert any(e["loc"][:2] == ["body", "margin_defaults"] and list(e["loc"][2:2 + len(where)]) == where for e in refused.json()["detail"]), refused.json()
