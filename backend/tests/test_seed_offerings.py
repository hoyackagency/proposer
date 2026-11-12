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


# ---- Updraft offerings alignment (docs/superpowers/plans/2026-11-11-updraft-offerings-alignment.md, P-1, P-2, P-4) ----

OWNER_NO_EXAMPLE_CLAIM = ("I have the experience necessary to do it, but I can't cite a specific example of me working "
                          "with that exact thing.")


def _payloads():
    return seed_offerings.build_payloads(json.loads(seed_offerings.SEED_PATH.read_text()))


def test_every_offering_bills_at_the_shared_default_rate_inside_the_owners_band():
    data = json.loads(seed_offerings.SEED_PATH.read_text())
    assert data["default_billing_rate"] == 150  # the owner's rate for an average job; stated once for all six
    assert {p["default_billing_rate"] for p in _payloads()} == {150}


def test_an_offering_may_state_its_own_rate():
    data = json.loads(seed_offerings.SEED_PATH.read_text())
    data["offerings"][0]["default_billing_rate"] = 175
    rates = [p["default_billing_rate"] for p in seed_offerings.build_payloads(data)]
    assert rates[0] == 175 and set(rates[1:]) == {150}


def test_every_offering_excludes_the_work_that_is_not_offered_without_repeating_it():
    data = json.loads(seed_offerings.SEED_PATH.read_text())
    assert data["not_offered"] == ["data entry", "copywriting"]  # stated once, as in Updraft's capability matrix
    for o in data["offerings"]:
        assert not set(o["match_criteria"]["exclude_signals"]) & set(data["not_offered"]), o["key"]
    for payload in _payloads():
        signals = payload["profile"]["match_criteria"]["exclude_signals"]
        assert signals[-2:] == ["data entry", "copywriting"] and len(signals) == len(set(signals)), payload["profile"]["key"]


# Owner 2026-11-12 (docs/superpowers/plans/2026-11-12-no-past-work-disclaimer.md): the no-example sentence is retired.
# Past work is cited only from a sourced fact; with none the letter says nothing about past work at all.
PAST_WORK_INSTRUCTION = (
    "Only when a sourced past-work fact is supplied with the request, one sentence citing it. With no sourced fact, "
    "leave this move out entirely: say nothing about past work, never state a lack of a specific example, and never "
    "offer to share examples, even if the client asks for examples or a portfolio.")


def test_no_offering_carries_the_retired_no_example_sentence():
    assert OWNER_NO_EXAMPLE_CLAIM not in seed_offerings.SEED_PATH.read_text()
    for payload in _payloads():
        structure = payload["profile"]["structure"]
        assert structure.get("capability_fallback") is None, payload["profile"]["key"]
        parsed = OfferingCreate.model_validate(payload).profile.structure
        assert parsed.capability_fallback is None
        assert {m.id: m.instruction for m in parsed.moves}["past_work"] == PAST_WORK_INSTRUCTION


def test_a_reseed_clears_the_retired_claim_from_an_existing_offering(api):
    seed_offerings.seed(api, "/api/v1")
    row = api.get("/api/v1/offerings/greenfield").json()
    old = {**row["profile"], "structure": {**row["profile"]["structure"],
                                           "capability_fallback": {"claim": OWNER_NO_EXAMPLE_CLAIM}}}
    api.patch("/api/v1/offerings/greenfield", json={"profile": old}).raise_for_status()
    assert api.get("/api/v1/offerings/greenfield").json()["profile"]["structure"]["capability_fallback"]
    assert seed_offerings.seed(api, "/api/v1") == {"created": 0, "updated": 1, "unchanged": 5}
    structure = api.get("/api/v1/offerings/greenfield").json()["profile"]["structure"]
    assert structure.get("capability_fallback") is None
    assert {m["id"]: m["instruction"] for m in structure["moves"]}["past_work"] == PAST_WORK_INSTRUCTION
    assert seed_offerings.seed(api, "/api/v1") == {"created": 0, "updated": 0, "unchanged": 6}


def test_a_reseed_brings_an_existing_offering_to_the_new_rate_and_signals(api):
    seed_offerings.seed(api, "/api/v1")
    api.patch("/api/v1/offerings/greenfield", json={"default_billing_rate": 125})
    assert seed_offerings.seed(api, "/api/v1") == {"created": 0, "updated": 1, "unchanged": 5}
    row = api.get("/api/v1/offerings/greenfield").json()
    assert row["default_billing_rate"] == 150
    assert {"data entry", "copywriting"} <= set(row["profile"]["match_criteria"]["exclude_signals"])


def test_ai_governance_is_defined_by_the_clients_situation():
    """Owner, 2026-11-12: any project that is AI-led or wants to be, any organization concerned about how it uses AI
    or how it could. Not tied to an industry."""
    data = json.loads(seed_offerings.SEED_PATH.read_text())
    offering = next(o for o in data["offerings"] if o["key"] == "ai_governance")
    assert "AI-led or wants to be" in offering["description"]
    assert "concerned about how it uses AI" in offering["match_criteria"]["description"]
    assert {"AI adoption", "AI-led", "AI governance", "ISO 42001"} <= set(offering["match_criteria"]["include_signals"])
