"""GET /clients pages in SQL (Phase 12 FB-27): q, limit and offset go into one SELECT, newest first, so a 20-row search
over thousands of clients loads at most 20 rows. legal_fields=incomplete still filters in Python, then pages."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlmodel import Session

import app.core.db as db
from tests.settings_fixtures import http  # noqa: F401
from app.models import Client

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.fixture
def thirty(db_session: Session) -> list[str]:
    """30 clients created a minute apart. Indexes 0, 3, ..., 27 and 1, 2 match "portal" (12 in all); a client has its
    legal fields only when its index is even."""
    names = []
    for index in range(30):
        matches = index % 3 == 0 or index in (1, 2)
        name = f"Portal Co {index:02d}" if matches else f"Other Co {index:02d}"
        complete = index % 2 == 0
        db_session.add(Client(company_name=name, created_at=T0 + timedelta(minutes=index),
                              entity_type="LLC" if complete else None,
                              formation_jurisdiction="Texas" if complete else None,
                              address="1 Main St" if complete else None))
        names.append(name)
    db_session.commit()
    return names


def _matching_newest_first(names: list[str]) -> list[str]:
    return [name for name in reversed(names) if "Portal" in name]


def test_q_and_limit_return_the_newest_matches(http, thirty):
    matching = _matching_newest_first(thirty)
    assert len(matching) == 12
    first = http.get("/api/v1/clients", params={"q": "portal", "limit": 5})
    assert first.status_code == 200, first.text
    assert [c["company_name"] for c in first.json()] == matching[:5]
    second = http.get("/api/v1/clients", params={"q": "portal", "limit": 5, "offset": 5})
    assert [c["company_name"] for c in second.json()] == matching[5:10]
    rest = http.get("/api/v1/clients", params={"q": "portal", "offset": 10})
    assert [c["company_name"] for c in rest.json()] == matching[10:]


def test_no_query_pages_every_client(http, thirty):
    body = http.get("/api/v1/clients", params={"limit": 10}).json()
    assert [c["company_name"] for c in body] == list(reversed(thirty))[:10]
    assert len(http.get("/api/v1/clients").json()) == 30


def test_legal_fields_incomplete_filters_then_pages(http, thirty):
    incomplete = [name for index, name in reversed(list(enumerate(thirty))) if index % 2 == 1]
    body = http.get("/api/v1/clients", params={"legal_fields": "incomplete", "limit": 4, "offset": 2}).json()
    assert [c["company_name"] for c in body] == incomplete[2:6]
    assert all(c["legal_fields_missing"] for c in body)


def test_a_paged_search_is_one_select_with_limit(http, thirty):
    statements: list[str] = []

    def spy(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "client" in statement.lower():
            statements.append(statement)

    event.listen(db.engine, "before_cursor_execute", spy)
    try:
        response = http.get("/api/v1/clients", params={"q": "portal", "limit": 5, "offset": 5})
    finally:
        event.remove(db.engine, "before_cursor_execute", spy)
    assert response.status_code == 200 and len(response.json()) == 5
    listing = [s for s in statements if "FROM client" in s]
    assert len(listing) == 1, listing
    assert "LIMIT" in listing[0].upper() and "OFFSET" in listing[0].upper()
