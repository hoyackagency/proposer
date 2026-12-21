"""The website reader always uses checked addresses, including on redirects."""
import socket
from time import monotonic

import httpx
import pytest

from app.services.setup_fill import fetch

URL = "https://brightline.example/"
PUBLIC = "93.184.216.34"
BLOCKED_URLS = (
    "http://127.0.0.1/", "http://localhost/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
    "http://[::ffff:10.0.0.1]/", "http://[::ffff:8.8.8.8]/", "http://[64:ff9b::a00:1]/", "http://10.0.0.5/",
    "http://[2001:db8::1]/", "http://[3fff::1]/", "http://[2002:0a00:0001::]/", "http://224.0.0.1/",
    "https://private.example/", "https://mixed.example/", "http://2130706433/", "ftp://x/", "file:///etc/passwd",
    "https://brightline.example:8443/", "https://user:password@brightline.example/", "https://brightline.example:0/",
    "http://[fe80::1%25eth0]/", "https://unknown.example/", "https://127.0.0.1.nip.io/",
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def resolve(host):
        return {"brightline.example": [PUBLIC], "private.example": ["192.168.1.10"],
                "mixed.example": [PUBLIC, "10.0.0.1"], "localhost": ["127.0.0.1"], "2130706433": ["127.0.0.1"],
                "127.0.0.1.nip.io": ["127.0.0.1"]}.get(host, [])

    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("Real network forbidden"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("Real DNS forbidden"))
    monkeypatch.setattr(fetch, "resolve_host", resolve)


def mock(monkeypatch, handler):
    def client():
        return httpx.Client(transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False)
    monkeypatch.setattr(fetch, "new_client", client)


@pytest.mark.parametrize("url", BLOCKED_URLS)
def test_reject_unsafe_targets(url):
    with pytest.raises(ValueError):
        fetch.check_url(url)


def test_pin_peer_keep_identity_and_recheck_relative_redirect(monkeypatch):
    names = []
    calls = []

    def resolve(host):
        names.append(host)
        return [PUBLIC] if len(names) == 1 else ["8.8.8.8"]

    def request(req):
        calls.append(req)
        assert req.headers["host"] == req.extensions["sni_hostname"] == "brightline.example"
        assert req.headers["user-agent"] == "NorthStarSetupReader/1.0"
        assert "cookie" not in req.headers
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "../about", "set-cookie": "debug=x"})
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=b"<p>Hello</p>")

    monkeypatch.setattr(fetch, "resolve_host", resolve)
    mock(monkeypatch, request)
    page = fetch.fetch_page(fetch.check_url(URL + "directory/start"), monotonic() + 20)
    assert page.html == "<p>Hello</p>" and page.url == URL + "about"
    assert [req.url.host for req in calls] == [PUBLIC, "8.8.8.8"]
    assert names == ["brightline.example"] * 2


@pytest.mark.parametrize(("target", "count"), [("http://169.254.169.254/", 1), ("/again", 4)])
def test_redirects_stop_at_refused_hop(monkeypatch, target, count):
    calls = []

    def request(req):
        calls.append(req)
        return httpx.Response(307, headers={"location": target})

    mock(monkeypatch, request)
    with pytest.raises(ValueError):
        fetch.fetch_page(fetch.check_url(URL), monotonic() + 20)
    assert len(calls) == count


def test_page_limits_and_timeouts(monkeypatch):
    def page(response):
        mock(monkeypatch, lambda _: response)
        return fetch.fetch_page(fetch.check_url(URL), monotonic() + 20)

    data = b"x" * (fetch.MAX_BYTES + 1)
    result = page(httpx.Response(200, headers={"content-type": "text/html"}, content=data))
    assert result.truncated and len(result.html) == fetch.MAX_BYTES
    for headers in ({"content-type": "text/plain"}, {"content-type": "text/html", "content-encoding": "gzip"}):
        with pytest.raises(ValueError):
            page(httpx.Response(200, headers=headers))
    with pytest.raises(ValueError, match="time"):
        fetch.fetch_page(fetch.check_url(URL), monotonic() - 1)
    clock = [monotonic()]
    monkeypatch.setattr(fetch, "monotonic", lambda: clock[0])

    def slow(_):
        clock[0] += 11
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"late")

    mock(monkeypatch, slow)
    with pytest.raises(ValueError, match="time"):
        fetch.fetch_page(fetch.check_url(URL), clock[0] + 25)


def test_client_is_isolated_and_public_ipv6_works():
    with fetch.new_client() as client:
        assert not client.follow_redirects and not client.trust_env
        assert client._transport._pool._max_keepalive_connections == 0
        assert isinstance(client._transport._pool._network_backend, fetch._Network)
    assert fetch.check_url("https://[2606:4700:4700::1111]/").addresses == ("2606:4700:4700::1111",)


def test_dns_and_connection_must_finish_in_budget(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(fetch, "monotonic", lambda: now[0])

    def slow_lookup(_):
        now[0] += 11
        return [PUBLIC]

    monkeypatch.setattr(fetch, "resolve_host", slow_lookup)
    with pytest.raises(ValueError, match="time"):
        fetch.check_url(URL)

    def slow_connect(_):
        raise httpx.ConnectTimeout("private host details")

    mock(monkeypatch, slow_connect)
    with pytest.raises(ValueError, match="time") as error:
        fetch.fetch_page(fetch.check_url("https://8.8.8.8/"), now[0] + 25)
    assert "private host" not in str(error.value)


def test_failover_only_uses_checked_addresses(monkeypatch):
    calls = []
    monkeypatch.setattr(fetch, "resolve_host", lambda _: [PUBLIC, "8.8.8.8"])

    def request(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, headers={"content-type": "application/xhtml+xml"}, content=b"<p>OK</p>")

    mock(monkeypatch, request)
    page = fetch.fetch_page(fetch.check_url(URL), monotonic() + 20)
    assert page.html == "<p>OK</p>" and calls == [PUBLIC, "8.8.8.8"]


def test_reader_hides_paths_and_queries_without_silencing_other_requests(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="httpx")
    mock(monkeypatch, lambda _: httpx.Response(200, headers={"content-type": "text/html"}, text="Ok"))
    fetch.fetch_page(fetch.check_url(URL + "private-path?data=sensitive"), monotonic() + 10)
    assert "sensitive" not in caplog.text and "private-path" not in caplog.text
    with fetch.new_client() as client:
        client.get(URL + "outside-setup")
    assert "outside-setup" in caplog.text
