"""Seeding Hoyack's six offerings: data validates, upsert is idempotent, the live port is guarded."""

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas.offering import OfferingCreate, OfferingStructure
from scripts import seed_offerings

KEYS = {"greenfield", "orphan_adoption", "managed_devops", "ai_governance", "ai_augmented_development",
        "data_pipelines"}


@pytest.fixture
def api():
    return TestClient(app)


def test_seed_json_validates_against_offering_schemas():
    data = json.loads(seed_offerings.SEED_PATH.read_text())
    assert {o["key"] for o in data["offerings"]} == KEYS
    OfferingStructure.model_validate(data["structure"])
    for payload in seed_offerings.build_payloads(data):
        parsed = OfferingCreate.model_validate(payload)
        assert parsed.profile.structure is not None
        assert [m.id for m in parsed.profile.structure.moves] == ["can_do", "past_work", "how", "close"]
        assert parsed.profile.structure.can_do_mode == "scoped"
        assert parsed.profile.planning.generate == "before_write"
        assert parsed.profile.review_gate_default is False
        assert parsed.profile.match_criteria.include_signals and parsed.profile.match_criteria.updraft_lanes
    assert data["updraft_lane_map"]["mobile_pwa"] == "greenfield"
    assert data["updraft_lane_map"]["existing_product_evolution"] == "orphan_adoption"


def test_seed_is_idempotent(api):
    first = seed_offerings.seed(api, "/api/v1")
    assert first == {"created": 6, "updated": 0, "unchanged": 0}
    second = seed_offerings.seed(api, "/api/v1")
    assert second == {"created": 0, "updated": 0, "unchanged": 6}
    # An edited row is brought back and reported as updated.
    api.patch("/api/v1/offerings/greenfield", json={"name": "Drifted"})
    third = seed_offerings.seed(api, "/api/v1")
    assert third == {"created": 0, "updated": 1, "unchanged": 5}
    assert api.get("/api/v1/offerings/greenfield").json()["name"] == "Greenfield application development"


def test_refuses_live_port_without_flag(api):
    with pytest.raises(SystemExit):
        seed_offerings.main(["--api-base", "http://localhost:8000/api/v1"], client=api)
    assert api.get("/api/v1/offerings").json() == []
