"""The time zone of the person who makes a request (UAT 2026-12-25: a file made at 7 pm in Chicago said the next day).

Proposer does not know a person's own time zone: the platform keeps it, for its own role only. So the web app sends the
browser's IANA zone with every request, in the header X-Time-Zone, and this module holds it for the length of that
request. It says only which calendar day it is for that person; every stored moment stays UTC. A name this server has no
zone data for counts as not sent, and so does a request without the header (a key, an agent, an older web app) and the
app's own background work: for those the day is worked out as before.

Which zone decides a day is one rule, app.services.commercial.zone_for: the workspace's own zone where it chose one, else
this one, else the server's day.

The zone is a ContextVar, set around the request: a sync route's worker thread gets a copy of it, and a thread the app
starts itself has none.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.schemas.org_settings import zone_names

HEADER = "x-time-zone"

_zone: ContextVar[str | None] = ContextVar("person_time_zone", default=None)


def current() -> str | None:
    """The zone of the person this request is made for, or None."""
    return _zone.get()


def known(name: str | None) -> str | None:
    """`name` when this server has that time zone, else None."""
    name = (name or "").strip()
    return name if name in zone_names() else None


@contextmanager
def bound(name: str | None) -> Iterator[None]:
    token = _zone.set(known(name))
    try:
        yield
    finally:
        _zone.reset(token)


class PersonZoneMiddleware:
    """Runs each request with the zone its X-Time-Zone header names. Reads nothing else and refuses nothing."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        sent = next((value for key, value in scope.get("headers") or () if key == HEADER.encode()), b"")
        with bound(sent.decode("latin-1")):
            await self.app(scope, receive, send)
