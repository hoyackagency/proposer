"""A reviewer whose call meets the gateway's concurrent-run cap (HTTP 429) waits and posts again instead of failing.

Live 2026-11-08: with three review panels at once the Hermes API server answered "Too many concurrent runs (max 10)"
and 15 of 16 reviewers of one panel failed on the spot."""

import io
import urllib.error
from email.message import Message

import pytest

from app.schemas.adversarial import PanelConfig
from app.services.adversarial import transport as t


def _http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("http://gateway/v1/chat/completions", code, "x", headers, io.BytesIO(b"{}"))


@pytest.fixture
def transport(monkeypatch):
    sleeps = []
    monkeypatch.setattr(t.time, "sleep", sleeps.append)
    tr = t.HermesTransport(PanelConfig())
    tr.sleeps = sleeps
    return tr


def test_a_429_is_waited_out_and_the_same_request_is_posted_again(transport, monkeypatch):
    calls = []

    def request(url, body=None, headers=None):
        calls.append((url, body, dict(headers or {})))
        if len(calls) < 3:
            raise t.TransportError("cap", status=429, retry_after=2)
        return {"ok": True}, {"X-Hermes-Session-Id": "s"}

    monkeypatch.setattr(transport, "_request", request)
    response, headers = transport._post_waiting_out_429("u", {"b": 1}, {"Idempotency-Key": "k"})
    assert response == {"ok": True}
    assert transport.sleeps == [2, 4]
    assert len(calls) == 3 and all(c == ("u", {"b": 1}, {"Idempotency-Key": "k"}) for c in calls)


def test_waits_stop_at_the_budget_and_the_429_is_raised(transport, monkeypatch):
    def request(url, body=None, headers=None):
        raise t.TransportError("cap", status=429, retry_after=1)

    monkeypatch.setattr(transport, "_request", request)
    with pytest.raises(t.TransportError) as caught:
        transport._post_waiting_out_429("u", {}, {})
    assert caught.value.status == 429
    assert sum(transport.sleeps) <= t.RATE_LIMIT_WAIT_BUDGET_SECONDS
    assert transport.sleeps == [1, 2, 4, 8, 16, 32, 64, 128]


@pytest.mark.parametrize("status", [401, 404, 500, 502])
def test_other_errors_are_not_retried(transport, monkeypatch, status):
    calls = []

    def request(url, body=None, headers=None):
        calls.append(url)
        raise t.TransportError("no", status=status)

    monkeypatch.setattr(transport, "_request", request)
    with pytest.raises(t.TransportError):
        transport._post_waiting_out_429("u", {}, {})
    assert len(calls) == 1 and transport.sleeps == []


@pytest.mark.parametrize("header, expected", [("3", 3), (None, 1), ("0", 1), ("soon", 1)])
def test_request_maps_a_gateway_429_with_its_retry_after(transport, monkeypatch, header, expected):
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "test-bearer-do-not-store")

    def urlopen(request, timeout):
        raise _http_error(429, header)

    monkeypatch.setattr(t.urllib.request, "urlopen", urlopen)
    with pytest.raises(t.TransportError) as caught:
        transport._request("http://gateway/v1/chat/completions", {"x": 1})
    assert caught.value.status == 429 and caught.value.retry_after == expected
    assert not isinstance(caught.value, t.UncertainExecution)


def test_request_keeps_other_http_errors_as_before(transport, monkeypatch):
    monkeypatch.setattr(t, "get_hermes_api_key", lambda: "test-bearer-do-not-store")

    def urlopen(request, timeout):
        raise _http_error(401)

    monkeypatch.setattr(t.urllib.request, "urlopen", urlopen)
    with pytest.raises(t.TransportError, match="HTTP 401") as caught:
        transport._request("http://gateway/v1/chat/completions", {"x": 1})
    assert caught.value.status == 401 and caught.value.retry_after is None
