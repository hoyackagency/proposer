import json

import httpx

from app.schemas.adversarial import PanelConfig
from tests.pipeline.gateway import ScriptedGateway, completion, kind_of

REVIEWERS = {r.profile: r.expected_model for r in PanelConfig().reviewers}


def chat(base: str, profile: str, user: str, system: str = "sys", auth: str = "Bearer k") -> httpx.Response:
    body = {"model": "hermes-agent", "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], "tools": []}
    return httpx.post(f"{base}/p/{profile}/v1/chat/completions", json=body, headers={"Authorization": auth, "Idempotency-Key": "a1"})


def schema_prompt(title: str) -> str:
    return "do it\nJSON schema:\n" + json.dumps({"title": title, "type": "object"})


def test_kinds_are_derived_from_profile_then_schema_title() -> None:
    assert kind_of("adversary-cfo-astra", {"messages": [{"role": "user", "content": "x"}]}, REVIEWERS) == "review"
    assert kind_of("art-director", {"messages": [{"role": "user", "content": "x"}]}, REVIEWERS) == "scenes"
    for title, kind in [("MasterRevision", "master_revision"), ("CommitmentAudit", "commitment_audit"), ("GovNarrative", "gov_narrative"),
                        ("MilestoneScopes", "milestone_scopes"), ("PricingCostModel", "pricing_cost_model"), ("Selection", "selection")]:
        assert kind_of("proposal-writer", {"messages": [{"role": "user", "content": schema_prompt(title)}]}, REVIEWERS) == kind
    assert kind_of("proposal-writer", {"messages": [{"role": "user", "content": "no schema"}]}, REVIEWERS) == "unknown"


def test_models_and_toolsets_are_served_for_any_profile() -> None:
    gateway = ScriptedGateway({}, REVIEWERS)
    try:
        assert httpx.get(f"{gateway.base}/p/anything/v1/models").json() == {"data": [{"id": "anything"}]}
        assert httpx.get(f"{gateway.base}/p/anything/v1/toolsets").json() == {"data": []}
    finally:
        gateway.close()


def test_a_script_answers_its_kind_and_the_call_is_recorded() -> None:
    gateway = ScriptedGateway({"review": lambda call: completion('{"verdict":"PASS"}', REVIEWERS[call.profile])}, REVIEWERS)
    try:
        response = chat(gateway.base, "adversary-cfo-astra", "packet")
        assert response.status_code == 200
        assert response.json()["runtime"]["model"] == REVIEWERS["adversary-cfo-astra"]
        call = gateway.calls[-1]
        assert (call.profile, call.kind, call.user_text, call.headers["idempotency-key"]) == ("adversary-cfo-astra", "review", "packet", "a1")
    finally:
        gateway.close()


def test_a_script_may_return_plain_text_which_is_wrapped() -> None:
    gateway = ScriptedGateway({"gov_narrative": lambda call: '{"sections": []}'}, REVIEWERS)
    try:
        payload = chat(gateway.base, "proposal-writer", schema_prompt("GovNarrative")).json()
        assert payload["choices"][0]["message"]["content"] == '{"sections": []}' and payload["choices"][0]["finish_reason"] == "stop"
    finally:
        gateway.close()


def test_unknown_kind_is_a_loud_500() -> None:
    gateway = ScriptedGateway({}, REVIEWERS)
    try:
        response = chat(gateway.base, "proposal-writer", "a prompt nobody scripted")
        assert response.status_code == 500
        assert "unscripted call kind 'unknown'" in response.json()["error"] and "a prompt nobody scripted" in response.json()["error"]
    finally:
        gateway.close()
