"""Offerings API: a line of business is a campaign row (kind="offering") plus a validated profile."""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def api():
    return TestClient(app)


def body(key="data_pipelines", **over):
    payload = {
        "name": "Data Pipelines",
        "description": "ETL and warehouse work",
        "profile": {
            "key": key,
            "match_criteria": {"description": "pipeline jobs", "include_signals": ["etl", "airflow"],
                               "exclude_signals": ["frontend"], "example_titles": ["Airflow engineer"]},
            "planning": {"enabled": True, "kinds": ["brd", "jira_plan"], "methodology": "story_points"},
            "review_gate_default": True,
        },
    }
    payload.update(over)
    return payload


def test_create_list_get_update_offering(api):
    created = api.post("/api/v1/offerings", json=body())
    assert created.status_code == 201
    data = created.json()
    assert data["kind"] == "offering" and data["profile"]["key"] == "data_pipelines"
    assert data["profile"]["planning"]["kinds"] == ["brd", "jira_plan"]
    assert data["profile"]["review_gate_default"] is True
    got = api.get("/api/v1/offerings/data_pipelines").json()
    assert got["id"] == data["id"] and got["name"] == "Data Pipelines"
    assert [o["profile"]["key"] for o in api.get("/api/v1/offerings").json()] == ["data_pipelines"]
    patched = api.patch("/api/v1/offerings/data_pipelines", json={
        "name": "Data Platforms",
        "profile": {**body()["profile"], "review_gate_default": False},
    })
    assert patched.status_code == 200
    assert patched.json()["name"] == "Data Platforms"
    assert patched.json()["profile"]["review_gate_default"] is False
    assert api.get("/api/v1/offerings/data_pipelines").json()["profile"]["review_gate_default"] is False
    assert api.get("/api/v1/offerings/missing_one").status_code == 404
    assert api.patch("/api/v1/offerings/missing_one", json={"name": "x"}).status_code == 404


def test_duplicate_key_409(api):
    assert api.post("/api/v1/offerings", json=body()).status_code == 201
    assert api.post("/api/v1/offerings", json=body()).status_code == 409


def test_invalid_profile_422_and_key_is_immutable(api):
    assert api.post("/api/v1/offerings", json=body(key="Bad Key")).status_code == 422
    api.post("/api/v1/offerings", json=body())
    other = body(key="other_key")["profile"]
    assert api.patch("/api/v1/offerings/data_pipelines", json={"profile": other}).status_code == 422


def test_inactive_hidden_unless_requested(api):
    api.post("/api/v1/offerings", json=body())
    api.post("/api/v1/offerings", json=body(key="retired_line", name="Retired", is_active=False))
    assert [o["profile"]["key"] for o in api.get("/api/v1/offerings").json()] == ["data_pipelines"]
    both = api.get("/api/v1/offerings", params={"include_inactive": "true"}).json()
    assert {o["profile"]["key"] for o in both} == {"data_pipelines", "retired_line"}


def test_list_returns_match_criteria_for_callers(api):
    api.post("/api/v1/offerings", json=body())
    row = api.get("/api/v1/offerings").json()[0]
    assert row["profile"]["key"] == "data_pipelines"
    assert row["name"] == "Data Pipelines" and row["description"] == "ETL and warehouse work"
    assert row["profile"]["match_criteria"]["include_signals"] == ["etl", "airflow"]
    assert row["profile"]["match_criteria"]["exclude_signals"] == ["frontend"]


def test_existing_campaigns_not_listed_as_offerings(api):
    assert api.post("/api/v1/campaigns", json={"name": "Plain Campaign"}).status_code == 200
    assert api.get("/api/v1/offerings").json() == []
    assert api.get("/api/v1/offerings", params={"include_inactive": "true"}).json() == []
    api.post("/api/v1/offerings", json=body())
    names = {c["name"] for c in api.get("/api/v1/campaigns").json()}
    assert names == {"Plain Campaign", "Data Pipelines"}


def test_generic_campaign_routes_cannot_write_offering_fields(api):
    for field, value in [("kind", "offering"), ("offering_key", "sneaky"), ("match_criteria_json", '{"a":1}'),
                         ("planning_json", '{"enabled":true}'), ("structure_json", '{"v":1}'),
                         ("review_gate_default", True)]:
        resp = api.post("/api/v1/campaigns", json={"name": "X", field: value})
        assert resp.status_code == 422, field
        assert "/offerings" in resp.text
    plain = api.post("/api/v1/campaigns", json={"name": "Plain", "kind": "campaign"})
    assert plain.status_code == 200 and plain.json()["kind"] == "campaign"
    cid = plain.json()["id"]
    assert api.patch(f"/api/v1/campaigns/{cid}", json={"offering_key": "sneaky"}).status_code == 422
    assert api.patch(f"/api/v1/campaigns/{cid}", json={"kind": "offering"}).status_code == 422
    assert api.patch(f"/api/v1/campaigns/{cid}", json={"name": "Renamed"}).json()["name"] == "Renamed"
    # an offering's profile is not editable through the generic route either
    off = api.post("/api/v1/offerings", json=body()).json()
    assert api.patch(f"/api/v1/campaigns/{off['id']}", json={"planning_json": "{}"}).status_code == 422
