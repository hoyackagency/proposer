"""GET /api/v1/integrations/status and POST /api/v1/integrations/status/{integration}/test (settings plan 8a, Task 2).

Only the platform status key opens them (app/core/status_key.py). They report each key file's state and an HMAC
fingerprint keyed on the status key, never a value, and the test answers with one word, never the provider's reply.
Every value here is synthetic.
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.services import integration_status as status

STATUS_KEY = "status-key-for-tests"
FIREFLIES_VALUE = "synthetic-fireflies-value"
COMFY_VALUE = "synthetic-comfy-value"
STATUS = "/api/v1/integrations/status"


@pytest.fixture
def status_key(tmp_path, monkeypatch):
    path = tmp_path / "proposer_status_key"
    path.write_text(STATUS_KEY + "\n")
    monkeypatch.setenv("PROPOSER_STATUS_KEY_FILE", str(path))
    return STATUS_KEY


@pytest.fixture
def key_files(tmp_path, monkeypatch):
    fireflies, comfy = tmp_path / "fireflies_api_key", tmp_path / "comfy_cloud_api_key"
    fireflies.write_text(FIREFLIES_VALUE + "\n")
    comfy.write_text(COMFY_VALUE + "\n")
    monkeypatch.setenv("FIREFLIES_API_KEY_FILE", str(fireflies))
    monkeypatch.setenv("COMFY_CLOUD_API_KEY_FILE", str(comfy))


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_the_fingerprint_matches_the_shared_vector():
    assert status.key_fingerprint("status-key-for-tests", "fireflies", "synthetic-value-1") == (
        "4880049af48996d6c5099547b5afcec34deed02794f3688b903779660d826a6f")
    assert status.key_fingerprint("status-key-for-tests", "comfy-cloud", "synthetic-value-1") == (
        "edf476d0536fbbfcd40da41b430b66b74b5192adafe2e9a442d40bd1b2f3ac63")


def test_without_a_configured_key_the_route_is_not_found(monkeypatch, key_files):
    monkeypatch.delenv("PROPOSER_STATUS_KEY_FILE", raising=False)
    client = TestClient(app)
    assert client.get(STATUS, headers=_bearer(STATUS_KEY)).status_code == 404
    assert client.post(f"{STATUS}/fireflies/test", headers=_bearer(STATUS_KEY)).status_code == 404


def test_an_empty_status_key_file_is_not_found(tmp_path, monkeypatch):
    path = tmp_path / "proposer_status_key"
    path.write_text("\n")
    monkeypatch.setenv("PROPOSER_STATUS_KEY_FILE", str(path))
    assert TestClient(app).get(STATUS, headers=_bearer("")).status_code == 404


@pytest.mark.parametrize("sign_in", [False, True], ids=["sign-in-off", "sign-in-on"])
def test_a_person_token_or_prop_key_is_refused(status_key, key_files, monkeypatch, sign_in):
    if sign_in:
        monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    jwt_shaped = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.c2lnbmF0dXJl"
    client = TestClient(app)
    for headers in ({}, _bearer("wrong"), _bearer("prop_" + "a" * 40), _bearer(jwt_shaped),
                    {"Authorization": STATUS_KEY}, {"Authorization": f"Basic {STATUS_KEY}"}):
        for response in (client.get(STATUS, headers=headers), client.post(f"{STATUS}/fireflies/test", headers=headers)):
            assert response.status_code == 401, headers
            assert set(response.json()) == {"detail"}
            assert response.headers["www-authenticate"] == "Bearer"
            assert "fingerprint" not in response.text and "result" not in response.text


def test_status_reports_each_file_without_its_value(status_key, key_files):
    response = TestClient(app).get(STATUS, headers=_bearer(status_key))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["process_started_at"] == status.PROCESS_STARTED_AT.isoformat().replace("+00:00", "Z")
    assert [entry["id"] for entry in body["integrations"]] == ["fireflies", "comfy-cloud"]
    for entry, value in zip(body["integrations"], (FIREFLIES_VALUE, COMFY_VALUE)):
        fingerprint = status.key_fingerprint(status_key, entry["id"], value)
        assert entry["file"] == "set"
        assert entry["file_modified_at"] is not None
        assert entry["file_fingerprint"] == entry["loaded_fingerprint"] == fingerprint
        assert entry["reloads_on_change"] is True
    assert FIREFLIES_VALUE not in response.text and COMFY_VALUE not in response.text


def test_an_unmounted_key_reports_not_mounted(status_key, key_files, monkeypatch):
    monkeypatch.delenv("COMFY_CLOUD_API_KEY_FILE")
    body = TestClient(app).get(STATUS, headers=_bearer(status_key)).json()
    comfy = body["integrations"][1]
    assert comfy["id"] == "comfy-cloud"
    assert comfy["file"] == "not_mounted"
    assert comfy["file_modified_at"] is None
    assert comfy["file_fingerprint"] is None
    assert comfy["reloads_on_change"] is False
    assert body["integrations"][0]["file"] == "set"


def _transport(answer, seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer
    return httpx.MockTransport(handler)


def test_fireflies_test_maps_provider_answers():
    settings = get_settings()
    cases = [
        (httpx.Response(200, json={"data": {"user": {"user_id": "u"}}}), "working"),
        (httpx.Response(401, json={"errors": [{"message": "no"}]}), "refused"),
        (httpx.Response(200, json={"errors": [{"message": "Invalid API key"}]}), "refused"),
        (httpx.ConnectError("down"), "unreachable"),
        (httpx.Response(503, text="busy"), "unreachable"),
    ]
    for answer, expected in cases:
        seen: list[httpx.Request] = []
        assert status.test_fireflies(FIREFLIES_VALUE, transport=_transport(answer, seen)) == expected
        [request] = seen
        assert request.method == "POST"
        assert str(request.url) == settings.fireflies_graphql_url
        assert request.headers["authorization"] == f"Bearer {FIREFLIES_VALUE}"
        assert json.loads(request.content)["query"] == "query { user { user_id } }"
    assert status.test_fireflies("", transport=_transport(AssertionError("not called"), [])) == "not_set"


def test_comfy_test_maps_provider_answers():
    settings = get_settings()
    cases = [
        (httpx.Response(200, json={"id": "u"}), "working"),
        (httpx.Response(401), "refused"),
        (httpx.Response(403), "refused"),
        (httpx.ReadTimeout("slow"), "unreachable"),
        (httpx.Response(502), "unreachable"),
    ]
    for answer, expected in cases:
        seen: list[httpx.Request] = []
        assert status.test_comfy_cloud(COMFY_VALUE, transport=_transport(answer, seen)) == expected
        [request] = seen
        assert request.method == "GET"
        assert str(request.url) == settings.comfy_cloud_base_url.rstrip("/") + "/api/user"
        assert request.headers["x-api-key"] == COMFY_VALUE
    assert status.test_comfy_cloud(None, transport=_transport(AssertionError("not called"), [])) == "not_set"


def test_the_test_route_never_relays_the_provider_body(status_key, key_files, monkeypatch):
    seen: list[httpx.Request] = []
    refusal = httpx.Response(401, text=f"key {FIREFLIES_VALUE} is not valid for {status_key}")
    original = status.test_fireflies
    monkeypatch.setattr(status, "test_fireflies",
                        lambda key: original(key, transport=_transport(refusal, seen)))
    response = TestClient(app).post(f"{STATUS}/fireflies/test", headers=_bearer(status_key))
    assert response.status_code == 200
    assert response.json() == {"id": "fireflies", "result": "refused"}
    assert response.headers["cache-control"] == "no-store"
    assert len(seen) == 1 and seen[0].headers["authorization"] == f"Bearer {FIREFLIES_VALUE}"


def test_the_test_route_reads_the_key_in_effect(status_key, key_files, monkeypatch):
    keys: list[str | None] = []
    monkeypatch.setattr(status, "test_comfy_cloud", lambda key: keys.append(key) or "working")
    response = TestClient(app).post(f"{STATUS}/comfy-cloud/test", headers=_bearer(status_key))
    assert response.json() == {"id": "comfy-cloud", "result": "working"}
    assert keys == [COMFY_VALUE]


def test_an_unknown_integration_is_404(status_key):
    response = TestClient(app).post(f"{STATUS}/hermes/test", headers=_bearer(status_key))
    assert response.status_code == 404
    assert set(response.json()) == {"detail"}


def test_the_operations_are_named_for_the_platform_client():
    paths = app.openapi()["paths"]
    assert paths[STATUS]["get"]["operationId"] == "integrationStatus"
    assert paths[STATUS + "/{integration}/test"]["post"]["operationId"] == "integrationTest"
