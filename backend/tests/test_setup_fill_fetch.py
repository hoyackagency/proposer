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
    # Typed without a scheme. The website reader adds https:// to a bare company.com, and must rescue none of these.
    "2130706433", "localhost", "localhost:3000", "127.0.0.1", "10.0.0.5:80", "[::1]", "private.example",
    "mixed.example/about", "127.0.0.1.nip.io", "brightline.example:8443", "user:password@brightline.example",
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


@pytest.mark.parametrize(("response", "message"), [
    (httpx.Response(403, headers={"content-type": "text/html"}), fetch.TURNED_AWAY),
    (httpx.Response(401), fetch.TURNED_AWAY),
    (httpx.Response(429, headers={"content-type": "application/json"}), fetch.TURNED_AWAY),
    (httpx.Response(503, headers={"content-type": "text/html"}), fetch.TURNED_AWAY),
    (httpx.Response(404, headers={"content-type": "text/html"}), fetch.NOT_FOUND),
    (httpx.Response(410), fetch.NOT_FOUND),
    (httpx.Response(500, headers={"content-type": "text/html"}), fetch.PROBLEM),
    (httpx.Response(502), fetch.PROBLEM),
    (httpx.Response(200, headers={"content-type": "application/pdf"}), fetch.FILE),
    (httpx.Response(200, headers={"content-type": "text/plain"}), fetch.FILE),
    (httpx.Response(200), fetch.UNREADABLE),
    (httpx.Response(400, headers={"content-type": "text/html"}), fetch.UNREADABLE),
])
def test_a_page_that_cannot_be_read_says_why(monkeypatch, response, message):
    mock(monkeypatch, lambda _: response)
    with pytest.raises(ValueError) as error:
        fetch.fetch_page(fetch.check_url(URL), monotonic() + 20)
    assert str(error.value) == message
    # Styles, logos and OAuth client documents share the reader. Nobody is told that a stylesheet "is a file".
    for resource in ("css", "logo", "metadata"):
        with pytest.raises(ValueError) as error:
            fetch.fetch_page(fetch.check_url(URL), monotonic() + 20, resource=resource)
        assert str(error.value) == fetch.UNREADABLE


def test_a_redirect_that_cannot_be_followed_is_not_blamed_on_the_address_asked_for(monkeypatch):
    for target, message in (("https://brightline.example:8443/", fetch.REDIRECTED), ("ftp://x/", fetch.REDIRECTED),
                            ("http://localhost/", fetch.PRIVATE), ("https://private.example/", fetch.PRIVATE),
                            ("https://www.linkedin.com/company/x", fetch.LINKEDIN)):
        mock(monkeypatch, lambda _, target=target: httpx.Response(302, headers={"location": target}))
        with pytest.raises(ValueError) as error:
            fetch.fetch_page(fetch.check_url(URL), monotonic() + 20)
        assert str(error.value) == message, target
    # A client document is never followed anywhere, and a style or a logo on another host is refused as before.
    mock(monkeypatch, lambda _: httpx.Response(302, headers={"location": "https://brightline.example:8443/"}))
    with pytest.raises(ValueError) as error:
        fetch.fetch_page(fetch.check_url(URL), monotonic() + 20, resource="metadata")
    assert str(error.value) == fetch.REFUSED
    with pytest.raises(ValueError) as error:
        fetch.fetch_page(fetch.check_url(URL), monotonic() + 20, resource="css", same_host=b"brightline.example")
    assert str(error.value) == fetch.REDIRECTED


def test_shared_guard_rescues_nothing_and_keeps_its_linkedin_advice():
    for url in ("brightline.example", "www.brightline.example/about", "linkedin.com/in/example"):
        with pytest.raises(ValueError) as error:
            fetch.normalize_url(url)
        assert str(error.value) == fetch.INVALID == "Enter a website address, such as yourcompany.com."
    with pytest.raises(ValueError) as error:
        fetch.normalize_url("https://www.linkedin.com/in/example")
    assert str(error.value) == fetch.LINKEDIN and "Save to PDF" in fetch.LINKEDIN
    # Other sign-in and social hosts are a matter for the typed address only: a logo or a client document may live there.
    for url in ("https://lnkd.in/abc", "https://www.facebook.com/brightline", "https://x.com/brightline"):
        assert fetch.normalize_url(url).host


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
