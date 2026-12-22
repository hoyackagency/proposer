"""Public website reader. Address rules and pinned HTTP transport adapted from
Sales-Funnel-Hub's services/urls.py and services/deliveries.py (1d3cf72).
Every environment checks all resolved addresses on every hop.
"""
import ipaddress
import logging
import re
import socket
import ssl
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from threading import BoundedSemaphore
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_CSS = 300_000
MAX_LOGO = 5_000_000
TIMEOUT_SECONDS = 10
INVALID = "Enter a website address, such as yourcompany.com."
PRIVATE = "Use a public website address. Private addresses cannot be read."
TIMED_OUT = "The website took too much time to respond. Try again or paste the page text."
REFUSED = "We could not read this public page. Check the address or paste the page text."
UNREADABLE = "Choose a website page with readable HTML, or paste the text."
TURNED_AWAY = "This site turned our reader away. Paste the page text or upload a file instead."
NOT_FOUND = "We couldn't find that page. Check the address."
PROBLEM = "The website had a problem. Try again later, or paste the page text."
FILE = "That address is a file, not a web page. Upload the file instead."
REDIRECTED = "This address sends visitors somewhere we can't read. Enter the final page address."
LINKEDIN = ("LinkedIn only shows profiles to signed-in members, so we can't read this address. Upload your profile "
            "as a PDF instead: on your LinkedIn profile choose Resources (or More), then Save to PDF. "
            "You can also paste the profile text.")
_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="setup-dns")
_DNS_SLOTS = BoundedSemaphore(4)


@dataclass(frozen=True)
class CheckedUrl:
    url: httpx.URL
    addresses: tuple[str, ...]


@dataclass(frozen=True)
class Page:
    url: str
    html: str
    truncated: bool


def remaining(deadline):
    left = deadline - monotonic()
    if left <= 0:
        raise ValueError(TIMED_OUT)
    return left


def _without_dot_segments(path: str) -> str:
    """`/a/./b/../c` is `/a/c`; an empty path is `/`."""
    kept: list[str] = []
    segments = path.split("/")[1:]
    for position, segment in enumerate(segments):
        last = position == len(segments) - 1
        if segment.lower() in ("..", ".%2e", "%2e.", "%2e%2e"):
            if kept:
                kept.pop()
            if last:
                kept.append("")
        elif segment.lower() in (".", "%2e"):
            if last:
                kept.append("")
        else:
            kept.append(segment)
    return "/" + "/".join(kept)


def resolve_host(host: str) -> list[str]:
    """Every address the name has, or none when it cannot be found. Also reads the
    numeric spellings a connection would accept (`2130706433`, `0x7f.1`)."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [str(each[4][0]) for each in found]


# The only IPv6 addresses a receiver on the public internet has: global unicast.
# Everything outside it is refused without asking what it is, which covers loopback,
# link-local, site-local, unique local, multicast and every range that carries an IPv4
# address in its low bits (IPv4-mapped ::ffff:0:0/96, IPv4-compatible ::/96,
# IPv4-translated ::ffff:0:0:0/96, NAT64 64:ff9b::/96 and 64:ff9b:1::/48), whatever
# that address is. A list of what to allow cannot miss a form the way a list of what
# to refuse can, and does not change with the interpreter's own tables.
_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
# Inside global unicast but nobody's server: the IETF's protocol assignments (Teredo,
# which carries two IPv4 addresses, ORCHID, benchmarking and the rest of 2001::/23)
# and the two documentation ranges.
_SET_ASIDE = tuple(
    ipaddress.ip_network(each) for each in ("2001::/23", "2001:db8::/32", "3fff::/20")
)
# 6to4: bits 16 to 48 are the IPv4 address of the gateway the connection goes to.
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")


def _is_public_ipv4(ip: ipaddress.IPv4Address) -> bool:
    return ip.is_global and not ip.is_multicast


def _is_public_ipv6(ip: ipaddress.IPv6Address) -> bool:
    if ip not in _GLOBAL_UNICAST or any(ip in network for network in _SET_ASIDE):
        return False
    if ip in _SIX_TO_FOUR:
        return _is_public_ipv4(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF))
    return True


def _is_public(address: str) -> bool:
    """Whether a connection to `address` leaves for the public internet."""
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return _is_public_ipv6(ip)
    return _is_public_ipv4(ip)


# When the attempt being sent on this thread runs out of time, on the `monotonic` clock.
# httpx's own timeouts are for one wait each: a connect, a write, a read. A receiver that
# keeps answering a byte at a time never makes any one of them long, so the limit on the
# whole attempt is kept one layer down, where every wait on the socket is made.
_deadline: ContextVar[float | None] = ContextVar("setup_website_deadline", default=None)


# HTTPX logs the full URL at INFO, and httpcore can log redirect headers at DEBUG.
# Exclude just the website read in this context. Other concurrent requests keep their logging.
def _outside_website_read(_record):
    return _deadline.get() is None


for _logger in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_logger).addFilter(_outside_website_read)


def _time_left(timeout: float | None, out_of_time: type[Exception]) -> float | None:
    """How long one wait on the socket may take: `timeout`, or what is left until the
    attempt's deadline when that is less. Raises `out_of_time` when nothing is left."""
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    left = deadline - monotonic()
    if left <= 0:
        raise out_of_time("The attempt ran out of time")
    return left if timeout is None else min(timeout, left)


class _Stream(httpcore.NetworkStream):
    """A connection on which no wait goes past the attempt's deadline."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, _time_left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        # Piece by piece, each with what is left: a receiver that takes a little at a
        # time gets no new allowance for each piece it takes.
        sock: socket.socket = self._stream.get_extra_info("socket")
        while buffer:
            sock.settimeout(_time_left(timeout, httpcore.WriteTimeout))
            try:
                sent = sock.send(buffer)
            except TimeoutError as slow:
                raise httpcore.WriteTimeout(slow) from slow
            except OSError as failed:
                raise httpcore.WriteError(failed) from failed
            if not sent:
                raise httpcore.WriteError("Closed connection")
            buffer = buffer[sent:]

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        left = _time_left(timeout, httpcore.ConnectTimeout)
        return _Stream(self._stream.start_tls(ssl_context, server_hostname, left))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _Network(httpcore.NetworkBackend):
    """Makes connections that keep to the attempt's deadline, from the connecting on."""

    def __init__(self) -> None:
        self._network = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        left = _time_left(timeout, httpcore.ConnectTimeout)
        return _Stream(
            self._network.connect_tcp(host, port, left, local_address, socket_options or [])
        )

    def sleep(self, seconds: float) -> None:
        self._network.sleep(seconds)


def new_client() -> httpx.Client:
    """Use a fresh pool for each hop, without proxies, shared cookies or connection reuse."""
    transport = httpx.HTTPTransport(trust_env=False)
    # HTTPTransport exposes no network_backend option. Install the deadline-aware pool before first use.
    transport._pool.close()
    transport._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(trust_env=False), max_keepalive_connections=0, network_backend=_Network(),
    )
    return httpx.Client(follow_redirects=False, trust_env=False, transport=transport)


def _resolve(host, deadline):
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    # getaddrinfo can block beyond a socket timeout. Do not queue more lookups behind slow resolvers.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise ValueError(TIMED_OUT)
    try:
        future = _DNS.submit(resolve_host, host)
    except RuntimeError:
        _DNS_SLOTS.release()
        raise ValueError(REFUSED) from None
    future.add_done_callback(lambda _: _DNS_SLOTS.release())
    try:
        return future.result(timeout=remaining(deadline))
    except TimeoutError:
        raise ValueError(TIMED_OUT) from None


def normalize_url(url: str) -> httpx.URL:
    """Validate the URL syntax and site policy before any network access."""
    if len(url) > 2048 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError(INVALID)
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc
                or "%" in parts.netloc or parts.port not in (None, 80, 443)):
            raise ValueError
        parsed = httpx.URL(url).copy_with(path=_without_dot_segments(parts.path), fragment=None)
        host = parsed.raw_host.decode("ascii").rstrip(".")
        if not host or parsed.port not in (None, 80, 443) or parsed.userinfo or "%" in host:
            raise ValueError
        parsed = parsed.copy_with(host=host)
    except (ValueError, httpx.InvalidURL):
        raise ValueError(INVALID) from None
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        raise ValueError(LINKEDIN)
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError(PRIVATE)
    return parsed


def check_url(url: str, deadline: float | None = None) -> CheckedUrl:
    if deadline is None:
        deadline = monotonic() + TIMEOUT_SECONDS
    remaining(deadline)
    parsed = normalize_url(url)
    addresses = _resolve(parsed.raw_host.decode("ascii"), deadline)
    remaining(deadline)
    if not addresses or not all(_is_public(address) for address in addresses):
        raise ValueError(PRIVATE if addresses else REFUSED)
    return CheckedUrl(parsed, tuple(dict.fromkeys(addresses)))


@dataclass(frozen=True)
class Asset:
    content: bytes
    media_type: str


def _unreadable(response, kind):
    """Why the page a person asked for was not read. Styles, logos and client documents are never explained."""
    if response.status_code in (401, 403, 429, 503):
        return TURNED_AWAY
    if response.status_code in (404, 410):
        return NOT_FOUND
    if response.status_code >= 500:
        return PROBLEM
    return FILE if response.is_success and kind else UNREADABLE


def _read_page(response, url, deadline, resource):
    kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    types, limit = {
        "metadata": (("application/json", "application/jwk-set+json", "application/oauth-client-metadata+json"), 65536),
        "html": (("text/html", "application/xhtml+xml"), MAX_BYTES),
        "css": (("text/css",), MAX_CSS),
        "logo": (("image/jpeg", "image/png", "image/webp", "image/svg+xml"), MAX_LOGO),
    }[resource]
    if not response.is_success or kind not in types:
        raise ValueError(_unreadable(response, kind) if resource == "html" else UNREADABLE)
    # Reject compressed streams before httpx can expand a single chunk without a bound.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError(REFUSED)
    body = bytearray()
    for chunk in response.iter_bytes():
        remaining(deadline)
        body.extend(chunk[:limit + 1 - len(body)])
        if len(body) > limit:
            break
    if resource != "html":
        if len(body) > limit:
            raise ValueError(REFUSED)
        return Asset(bytes(body), kind)
    return Page(str(url), body[:MAX_BYTES].decode("utf-8-sig", errors="replace"), len(body) > MAX_BYTES)


def _request(checked, deadline, resource):
    url = checked.url
    accept = {"metadata": "application/json, application/jwk-set+json, application/oauth-client-metadata+json",
              "html": "text/html, application/xhtml+xml", "css": "text/css", "logo": "image/png, image/jpeg, image/webp"}
    with new_client() as client:
        for address in checked.addresses:
            try:
                with client.stream(
                    "GET", url.copy_with(host=address), timeout=remaining(deadline),
                    headers={"Host": url.netloc.decode("ascii"), "User-Agent": "NorthStarSetupReader/1.0",
                             "Accept-Encoding": "identity", "Accept": accept[resource]},
                    extensions={"sni_hostname": url.raw_host.decode("ascii")},
                ) as response:
                    remaining(deadline)
                    if response.has_redirect_location:
                        # Resolve relative redirects against the original name, never the pinned IP.
                        return str(url.join(response.headers["location"]))
                    return _read_page(response, url, deadline, resource)
            except httpx.ConnectTimeout:
                if address == checked.addresses[-1]:
                    raise
                remaining(deadline)
            except httpx.ConnectError:
                remaining(deadline)
    raise ValueError(REFUSED)


def fetch_page(checked: CheckedUrl, deadline: float, *, resource="html", same_host=None) -> Page | Asset:
    """Pin each request. Same-host links must stay on that host through all redirects."""
    deadline = min(deadline, monotonic() + TIMEOUT_SECONDS)
    token = _deadline.set(deadline)
    try:
        for hop in range(MAX_REDIRECTS + 1):
            remaining(deadline)
            if same_host and checked.url.raw_host != same_host:
                raise ValueError(PRIVATE)
            result = _request(checked, deadline, resource)
            if isinstance(result, (Page, Asset)):
                return result
            if resource == "metadata":
                raise ValueError(REFUSED)
            if hop == MAX_REDIRECTS:
                break
            try:
                if same_host and normalize_url(result).raw_host != same_host:
                    raise ValueError(PRIVATE)
                checked = check_url(result, deadline)
            except ValueError as refusal:
                # The address asked for was a good one. It is where the site sends its visitors that is not: a port
                # or another scheme. Telling the person to enter a website address would send them in a circle.
                if str(refusal) != INVALID:
                    raise
                raise ValueError(REDIRECTED) from None
        raise ValueError("The site redirected too many times. Paste the final page address.")
    except httpx.TimeoutException:
        raise ValueError(TIMED_OUT) from None
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, OSError):
        raise ValueError(REFUSED) from None
    finally:
        _deadline.reset(token)
