import json
import socket

import httpx
import pytest

from app.schemas.adversarial import PanelConfig
from app.schemas.gov import GovNarrative, GovOutline
from app.services.gov_writer_service import section_tail
from tests.pipeline.gateway import (
    Call,
    ExternalNetworkError,
    ScriptedGateway,
    completion,
    install_loopback_guard,
    kind_of,
)
from tests.pipeline.scripts import gov_narrative, gov_outline
from tests.test_gov import acme_context, acme_narrative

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
                        ("GovOutline", "gov_outline"), ("MilestoneScopes", "milestone_scopes"), ("PricingCostModel", "pricing_cost_model"),
                        ("Selection", "selection")]:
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


def _call(kind: str, user_text: str) -> Call:
    return Call(profile="gov-writer", kind=kind, body={}, headers={}, user_text=user_text + "\nJSON schema:\n{}")


def test_the_gov_narrative_script_answers_only_the_section_on_the_marker_line() -> None:
    def answered(user_text: str) -> list[str]:
        return [s.id for s in GovNarrative.model_validate_json(gov_narrative(_call("gov_narrative", user_text))).sections]

    assert answered("Shared prefix." + section_tail("quality_risk", None)) == ["quality_risk"]
    assert answered("\nSection: schedule_deliverables\nReturn only section executive_summary.") == ["schedule_deliverables"]  # the marker decides
    assert answered("Return only section technical_approach. Preserve the supplied scope.") == ["technical_approach"]  # no marker: the phrase


def test_the_gov_outline_script_answers_the_plan_of_the_acme_fixture() -> None:
    outline = GovOutline.model_validate_json(gov_outline(_call("gov_outline", "Write the shared plan for this proposal.")))
    schedule = next(s for s in acme_narrative().sections if s.id == "schedule_deliverables").table.rows
    assert [d.id for d in outline.deliverables] == [row["ID"] for row in schedule] == ["D1", "D2"]
    assert [d.name for d in outline.deliverables] == [row["Deliverable"] for row in schedule]
    known = {r.id for r in acme_context().requirements}
    assert {i for d in outline.deliverables for i in d.requirement_ids} == known
    assert {i for w in outline.work_packages for i in w.requirement_ids} <= known


def test_loopback_guard_allows_scripted_gateway_and_rejects_unapproved_external_connect(monkeypatch) -> None:
    gateway = ScriptedGateway({}, REVIEWERS)
    attempts = install_loopback_guard(monkeypatch)
    try:
        assert httpx.get(f"{gateway.base}/p/anything/v1/models").status_code == 200
        for method, address in (
            ("connect", ("203.0.113.10", 443)),
            ("connect_ex", ("2001:db8::10", 443)),
            ("connect", ("gateway.test", 8643)),
        ):
            with socket.socket(socket.AF_INET6 if ":" in address[0] else socket.AF_INET) as connected:
                with pytest.raises(ExternalNetworkError, match="non-loopback connection refused"):
                    getattr(connected, method)(address)
        assert [address for _family, address in attempts] == [
            ("203.0.113.10", 443), ("2001:db8::10", 443), ("gateway.test", 8643),
        ]
    finally:
        gateway.close()


def test_loopback_guard_allows_only_the_docker_test_postgres_socket(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://proposer:test@db-test:5432/proposer_test")
    monkeypatch.setenv("PIPELINE_DATABASE_URL", "postgresql+psycopg://proposer:test@db-test:5432/proposer_test")
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.30.0.2", port)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::2", port, 0, 0)),
    ] if (host, port) == ("db-test", 5432) else [])
    connected: list[tuple[str, object]] = []
    monkeypatch.setattr(socket.socket, "connect", lambda _socket, address: connected.append(("connect", address)))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda _socket, address: connected.append(("connect_ex", address)) or 0)
    attempts = install_loopback_guard(monkeypatch)

    for address in (("db-test", 5432), ("172.30.0.2", 5432), ("fd00::2", 5432, 0, 0), ("127.0.0.1", 5433)):
        with socket.socket(socket.AF_INET6 if ":" in address[0] else socket.AF_INET) as connected_socket:
            connected_socket.connect(address)

    for method, address in (
        ("connect", ("db-test", 5433)),
        ("connect_ex", ("other-host", 5432)),
        ("connect", ("203.0.113.10", 5432)),
        ("connect", ("172.30.0.3", 5432)),
        ("connect", ("172.30.0.2", 5433)),
    ):
        with socket.socket(socket.AF_INET) as connected_socket:
            with pytest.raises(ExternalNetworkError, match="non-loopback connection refused"):
                getattr(connected_socket, method)(address)
    assert [address for _family, address in attempts] == [
        ("db-test", 5433), ("other-host", 5432), ("203.0.113.10", 5432),
        ("172.30.0.3", 5432), ("172.30.0.2", 5433),
    ]


def test_loopback_guard_requires_a_postgresql_url_for_the_db_test_exception(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "http://db-test:5432/proposer_test")
    monkeypatch.delenv("PIPELINE_DATABASE_URL", raising=False)
    attempts = install_loopback_guard(monkeypatch)
    with socket.socket(socket.AF_INET) as connected_socket:
        with pytest.raises(ExternalNetworkError, match="non-loopback connection refused"):
            connected_socket.connect(("db-test", 5432))
    assert [address for _family, address in attempts] == [("db-test", 5432)]
