"""Every day a person or a client reads is the day in the right time zone (the walk of 2026-12-25, must 2): files made at
7:15 pm in Chicago said "Prepared December 25", and the app said "Accepted December 25". The zone that counts is the
workspace's where it chose one, else the zone the person's browser sends, else the server's day as before."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from datetime import date, datetime, timezone

import pytest
from sqlmodel import select

from app.models import GeneratedDocument
from app.services import commercial, document_storage, person_zone
from tests.settings_fixtures import with_commercial
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_offers import priced  # noqa: F401
from tests.test_validity import frozen_at, out  # noqa: F401

EVENING = datetime(2026, 12, 25, 1, 15, tzinfo=timezone.utc)  # 7:15 pm on December 24 in Chicago
CHICAGO = {"X-Time-Zone": "America/Chicago"}


def prepared(http, s, url, headers) -> list[bool]:
    """Whether the saved file and the preview say December 24, both as the cover's day and in the version history."""
    assert http.post(f"{url}/documents/markdown?force=true", headers=headers).status_code == 200
    s.expire_all()
    newest = s.exec(select(GeneratedDocument).order_by(GeneratedDocument.created_at.desc())).first()
    file = document_storage.resolve(newest.storage_key).read_text(encoding="utf-8")
    preview = http.get(f"{url}/documents/preview", headers=headers).text
    return ["Prepared December 24, 2026" in file, "| 12/24/2026 |" in file, "Prepared December 24, 2026" in preview]


def test_a_file_and_an_acceptance_state_the_day_where_the_person_is(priced, monkeypatch) -> None:
    http, s, proposal, url, _line = priced
    frozen_at(monkeypatch, EVENING)
    assert prepared(http, s, url, CHICAGO) == [True, True, True]
    # A typed start date is compared with the same today: December 24 has not passed there.
    assert http.put(f"{url}/estimate/start", json={"start_date": "2026-12-24"}, headers=CHICAGO).status_code == 200
    # Marked as accepted from the header, with an offer: the day is recorded.
    assert http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": "2026-12-24"},
                    headers=CHICAGO).status_code == 200
    done = http.patch(url, json={"status": "accepted"}, headers=CHICAGO).json()
    assert (done["acceptance"]["accepted_on"], done["acceptance"]["price"]) == ("2026-12-24", "offer")


def test_without_a_known_zone_the_day_is_the_servers_as_before(priced, monkeypatch) -> None:
    """A key, an agent, an older web app, and a zone name this server does not have."""
    http, s, proposal, url, _line = priced
    frozen_at(monkeypatch, EVENING)
    for headers in ({}, {"X-Time-Zone": "Mars/Base"}, {"X-Time-Zone": ""}):
        assert prepared(http, s, url, headers) == [False, False, False]
        assert http.put(f"{url}/estimate/start", json={"start_date": "2026-12-24"}, headers=headers).status_code == 422


def test_a_workspace_that_chose_a_zone_keeps_its_own_day(priced, monkeypatch) -> None:
    http, s, proposal, url, _line = priced
    with_commercial(s, time_zone="Asia/Tokyo")  # 10:15 am on December 25 there
    frozen_at(monkeypatch, EVENING)
    assert prepared(http, s, url, CHICAGO) == [False, False, False]
    assert http.put(f"{url}/estimate/start", json={"start_date": "2026-12-24"}, headers=CHICAGO).status_code == 422


def test_yesterday_where_the_person_is_cannot_be_a_last_day(priced, monkeypatch) -> None:
    """East of the server the person's day is ahead: the day that just ended there is over, though not yet everywhere."""
    http, s, proposal, url, _line = priced
    frozen_at(monkeypatch, datetime(2026, 12, 24, 16, tzinfo=timezone.utc))  # 1 am on December 25 in Tokyo
    choice = {"validity": {"mode": "date", "until": "2026-12-24"}}
    refused = http.patch(url, json=choice, headers={"X-Time-Zone": "Asia/Tokyo"})
    assert refused.status_code == 422 and refused.json()["detail"] == "Choose today or a later date."
    assert http.patch(url, json=choice).status_code == 200  # nobody's zone is known: the day is not over everywhere


@pytest.mark.parametrize("sent, zone", [("America/Chicago", "America/Chicago"), (" Europe/Berlin ", "Europe/Berlin"),
                                        ("Mars/Base", None), ("../etc/passwd", None), ("", None), (None, None)])
def test_only_a_zone_this_server_has_is_taken(sent, zone) -> None:
    assert person_zone.current() is None
    with person_zone.bound(sent):
        assert person_zone.current() == zone
    assert person_zone.current() is None


def test_the_zone_ends_with_the_request(api, monkeypatch) -> None:
    http, s, proposal = api
    frozen_at(monkeypatch, EVENING)
    assert http.get(f"/api/v1/proposals/{proposal.id}", headers=CHICAGO).status_code == 200
    assert person_zone.current() is None and commercial.workspace_today(s, proposal) == date(2026, 12, 25)
    with person_zone.bound("America/Chicago"):
        assert commercial.workspace_today(s, proposal) == date(2026, 12, 24)
