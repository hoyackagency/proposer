"""Quarantined reviewer seats are visible: in the store, in GET /llm/status and in the live smoke's output."""

import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from app.models import Client, Proposal
from app.models.adversarial import ReviewAttempt, ReviewJob, ReviewLease, ReviewPanel, ReviewRound
from app.services import llm_status
from app.services.adversarial import store
from scripts import live_smoke

SINCE = datetime(2026, 11, 11, 1, 36, 1, tzinfo=timezone.utc)


def _add(session, row):
    session.add(row)
    session.commit()
    return row


def _attempt(session, profile, completed_at):
    client = _add(session, Client(company_name="Acme"))
    proposal = _add(session, Proposal(client_id=client.id, title="Acme portal"))
    panel = _add(session, ReviewPanel(proposal_id=proposal.id, base_run_id=uuid4(), status="completed", config_json="{}",
                                      request_json="{}", baseline_hash="h"))
    round_ = _add(session, ReviewRound(panel_id=panel.id, number=1, revision_id="r", packet_json="{}", packet_hash="p",
                                       content_hash="c", draft_json="{}", expected_jobs=1))
    job = _add(session, ReviewJob(round_id=round_.id, role="ceo", profile=profile, expected_model="m", shot=1,
                                  status="failed"))
    _add(session, ReviewAttempt(job_id=job.id, number=1, status="failed", started_at=completed_at,
                                completed_at=completed_at, error="Reviewer request outcome is unknown"))


@pytest.fixture
def leases(db_session):
    """Two quarantined slots of one seat, a quarantined bare key from before slots, and three leases that are not a
    quarantine: a live slot, a live per-panel shot lease and an expired slot."""
    rows = [
        ReviewLease(key="profile:adversary-ceo-sol:0", owner="a", expires_at=1e20),
        ReviewLease(key="profile:adversary-ceo-sol:1", owner="b", expires_at=1e20),
        ReviewLease(key="profile:adversary-cto-grok", owner="c", expires_at=1e20),
        ReviewLease(key="profile:adversary-cfo-sol:0", owner="d", expires_at=time.time() + 600),
        ReviewLease(key=f"profile:adversary-coo-sol:panel:{uuid4()}", owner="e", expires_at=time.time() + 600),
        ReviewLease(key="profile:adversary-coo-astra:0", owner="f", expires_at=time.time() - 5),
    ]
    for row in rows:
        db_session.add(row)
    db_session.commit()
    _attempt(db_session, "adversary-ceo-sol", SINCE)


def test_no_quarantine_is_an_empty_list(db_session):
    assert store.quarantined_profiles(db_session) == []


def test_quarantined_profiles_names_each_seat_once_with_when_its_last_call_ended(db_session, leases):
    assert store.quarantined_profiles(db_session) == [
        {"profile": "adversary-ceo-sol", "slots": 2, "since": SINCE.isoformat()},
        {"profile": "adversary-cto-grok", "slots": 1, "since": None},  # no attempt on record: the time is unknown
    ]


def test_llm_status_reports_quarantined_reviewer_seats(db_session, leases, monkeypatch):
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    llm_status.cache_clear()
    reviewers = llm_status.status(session=db_session)["profiles"]["reviewers"]
    llm_status.cache_clear()
    assert [seat["profile"] for seat in reviewers["quarantined"]] == ["adversary-ceo-sol", "adversary-cto-grok"]
    assert reviewers["quarantined"][0]["since"] == SINCE.isoformat()
    assert {"attested", "expected", "missing"} <= set(reviewers)  # the existing fields stay


def test_llm_status_without_a_quarantine_reports_an_empty_list(db_session, monkeypatch):
    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    llm_status.cache_clear()
    assert llm_status.status(session=db_session)["profiles"]["reviewers"]["quarantined"] == []
    llm_status.cache_clear()


def test_a_failing_quarantine_read_does_not_fail_the_status(db_session, monkeypatch):
    def broken(_session):
        raise RuntimeError("database gone")

    monkeypatch.setattr(llm_status, "_gateway_health", lambda base: 200)
    monkeypatch.setattr(store, "quarantined_profiles", broken)
    llm_status.cache_clear()
    assert llm_status.status(session=db_session)["profiles"]["reviewers"]["quarantined"] == []
    llm_status.cache_clear()


# ---- the live smoke says which seats are quarantined ----

def test_quarantine_note_lists_the_seats_and_the_recovery_command():
    status = {"profiles": {"reviewers": {"quarantined": [
        {"profile": "adversary-ceo-sol", "slots": 2, "since": SINCE.isoformat()},
        {"profile": "adversary-cto-grok", "slots": 1, "since": None},
    ]}}}
    note = live_smoke.quarantine_note(status)
    assert note.startswith("2 reviewer seat(s) quarantined: adversary-ceo-sol (since 2026-11-11T01:36:01+00:00), "
                           "adversary-cto-grok (since unknown).")
    assert "recover_adversarial_profile.py" in note


@pytest.mark.parametrize("status", [{}, {"profiles": {}}, {"profiles": {"reviewers": {}}},
                                    {"profiles": {"reviewers": {"quarantined": []}}}, None])
def test_quarantine_note_is_empty_without_a_quarantine_or_on_an_older_backend(status):
    assert live_smoke.quarantine_note(status) == ""
