"""The windows of the plans' generation limits (BILL-08, BILL-09, ACC-11, ACC-12; phase 3, D-17, D-18, D-19).

Sales Rep (`starter`) counts its full generations in the Stripe billing period; Founder (`founder`) in any rolling 24
hours. Both read the period from `core.organization_entitlement` (app.core.auth.organization_entitlement).

The unit tests run on SQLite, and on Postgres when PIPELINE_DATABASE_URL is set (tests/test_generation_usage.py's
fixtures). The tests marked ``spine`` build the shared database from the spine checkout (tests/spine_db.py) and need
AUTH_TEST_POSTGRES_URL and SPINE_PATH; without them they are skipped, and the skip reason says which.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlmodel import Session, select

from app.models import GenerationUsage
from app.services import generation_usage
from tests import spine_db
from tests.test_generation_usage import (  # noqa: F401  (fixtures: api, engine, plans, blocking_writer)
    ACME, POSTGRES_URL, _as, _check, _generate, _proposal, _regenerate, _reservations, _run, _run_concurrently,
    _running_job, _settle_cut_job, _sync_writer, _usage, _write, api, blocking_writer, engine, plans)

PER_MONTH = generation_usage.LIMIT

spine = pytest.mark.skipif(
    not spine_db.AVAILABLE,
    reason="needs AUTH_TEST_POSTGRES_URL and SPINE_PATH (a northstar-spine checkout with migrations 0023 to 0025)")


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the tests set plans through ``plans``, or read the real
    `core`."""


@pytest.fixture(autouse=True)
def _organization_kinds():
    """Overrides tests/conftest.py's fake of the same name: the `spine` tests read the kind from the real `core`."""


@pytest.fixture(autouse=True)
def _organization_owners():
    """Overrides tests/conftest.py's fake of the same name: the `spine` tests read owners from the real `core`."""


def entitled(key: str = "starter", name: str = "Sales Rep", *, start: datetime | None = None,
             end: datetime | None = None, status: str | None = "active", **limits: int):
    """The plan a workspace is on, with the subscription's billing period: what app.core.auth.organization_entitlement
    answers."""
    from app.core.auth import EntitledPlan

    return EntitledPlan(key=key, name=name, limits=limits, status=status, current_period_end=end,
                        subscription_status=status, current_period_start=start)


def sales_rep(start: datetime | None, end: datetime | None):
    return entitled("starter", "Sales Rep", start=start, end=end, **{PER_MONTH: 5})


def _row(engine, created_at: datetime, organization=ACME, kind: str = "write") -> None:
    """One counted generation made at ``created_at``, whichever proposal."""
    with Session(engine) as session:
        session.add(GenerationUsage(organization_id=organization, written_proposal_id=uuid4(), agent_run_id=uuid4(),
                                    kind=kind, created_at=created_at))
        session.commit()


def _ask(api, proposal_id):
    return api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                    json={"input_text": "Notes."})


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


# --- the tracer: Sales Rep, the billing period, one route ----------------------------------------------------------

def test_the_sixth_sales_rep_generation_is_refused_until_the_billing_period_ends(api, engine, plans):
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    plans["default"] = sales_rep(start, end)
    for days in (9, 7, 5, 3, 1):
        _row(engine, now - timedelta(days=days))

    refused = _ask(api, _proposal(engine))

    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"]) == (
        "generation_limit_reached", PER_MONTH, 5, 5)
    assert detail["resets_at"] == _iso(end)  # the end of the period, to the microsecond: nothing is rounded
    assert (detail["plan"], detail["plan_name"]) == ("starter", "Sales Rep")


def test_the_same_request_is_accepted_when_the_five_generations_belong_to_the_period_before(api, engine, plans):
    now = datetime.now(timezone.utc)
    for days in (9, 7, 5, 3, 1):
        _row(engine, now - timedelta(days=days))
    plans["default"] = sales_rep(now - timedelta(hours=12), now + timedelta(days=30))  # the renewal moved the period on

    accepted = _ask(api, _proposal(engine))

    assert accepted.status_code == 202, accepted.text


# --- the reader of core.organization_entitlement ----------------------------------------------------------------

class _Refusal(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


class _NoEntitlementFunction:
    """A connection to a `core` older than migration 0024: the entitlement function is not there (SQLSTATE 42883)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, *args, **kwargs):
        raise ProgrammingError("select", {}, _Refusal("42883"))


def test_without_the_entitlement_function_the_plan_is_read_with_no_subscription_fields(monkeypatch, caplog):
    """Proposer still starts against a database that predates migration 0024: the plan reader answers, the period
    is unknown, and the missing function is said once."""
    from northstar_auth import Plan

    from app.core import auth
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(auth, "_connect", _NoEntitlementFunction)
    monkeypatch.setattr(auth, "plan_for", lambda connection, organization_id: Plan(
        "free", "Free", {"proposals_per_month": 3}, status="active"))
    monkeypatch.setattr(auth, "_entitlement_missing_logged", False)

    first, second = auth.organization_entitlement(ACME), auth.organization_entitlement(ACME)

    assert (first.key, first.limit("proposals_per_month"), first.status) == ("free", 3, "active")
    assert (first.current_period_start, first.current_period_end, first.subscription_status) == (None, None, None)
    assert second == first
    assert caplog.text.count("auth.entitlement_unavailable") == 1


def test_any_other_database_error_is_not_read_as_no_period(monkeypatch):
    from app.core import auth
    from app.core.config import get_settings

    class Denied(_NoEntitlementFunction):
        def execute(self, statement, *args, **kwargs):
            raise ProgrammingError("select", {}, _Refusal("42501"))

    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(auth, "_connect", Denied)
    with pytest.raises(ProgrammingError):
        auth.organization_entitlement(ACME)


def test_no_entitlement_with_sign_in_off():
    from app.core import auth

    assert auth.organization_entitlement(ACME) is None


# --- against the real `core` (migrations 0023 to 0025) ---------------------------------------------------------------

from tests.test_auth_postgres import _bearer, _work, app_engine, client, superuser, world  # noqa: E402,F401


def _subscribe(superuser, organization, plan: str, status: str, start: datetime | None, end: datetime | None) -> None:
    with superuser.begin() as conn:
        conn.execute(text(
            "INSERT INTO core.organization_billing (organization_id, plan_key, status, current_period_start, "
            "current_period_end, stripe_customer_id, stripe_subscription_id) "
            "VALUES (:org, :plan, :status, :start, :end, :customer, :subscription)"),
            {"org": organization, "plan": plan, "status": status, "start": start, "end": end,
             "customer": f"cus_{organization.hex[:12]}", "subscription": f"sub_{organization.hex[:12]}"})


def _client_workspace(world, slug: str = "shop"):
    """A client workspace on the app, and one of its members' headers. Only an internal organization may be given the
    `proposer` app, so the kind is allowed first, as tests/test_auth_postgres.py does."""
    world.run("UPDATE core.apps SET allowed_kinds = '{internal,client}' WHERE key = 'proposer'")
    organization = world.organization(slug, kind="client", apps=())
    world.set_app(organization)
    return organization, _bearer(world.member(organization, f"sam@{slug}.test", "member"))


@spine
def test_core_organization_entitlement_returns_the_plan_and_the_billing_period(client, world, superuser):
    from app.core import auth

    shop, _ = _client_workspace(world)
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    assert auth.organization_entitlement(shop).key == "none"  # nothing subscribed
    _subscribe(superuser, shop, "starter", "trialing", start, end)

    entitlement = auth.organization_entitlement(shop)

    assert (entitlement.key, entitlement.name, entitlement.limit(PER_MONTH)) == ("starter", "Sales Rep", 5)
    assert (entitlement.subscription_status, entitlement.status) == ("trialing", "trialing")
    assert (entitlement.current_period_start, entitlement.current_period_end) == (start, end)
    assert entitlement.cancel_at_period_end is False


@spine
def test_a_sales_rep_workspace_in_the_real_core_is_refused_its_sixth_generation_until_the_period_ends(
        client, world, superuser, app_engine):
    shop, sam = _client_workspace(world)
    _, proposal_id = _work(client, sam, "Portal")
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, microseconds=7), now + timedelta(days=20, microseconds=13)
    _subscribe(superuser, shop, "starter", "active", start, end)
    for days in (9, 7, 5, 3, 1):
        _row(app_engine, now - timedelta(days=days), organization=shop)

    refused = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", headers=sam,
                          json={"input_text": "Notes."})
    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"], detail["resets_at"]) == (
        "generation_limit_reached", PER_MONTH, 5, 5, _iso(end))

    with superuser.begin() as conn:  # the renewal: a new period, and the five belong to the one before
        conn.execute(text("UPDATE core.organization_billing SET current_period_start = :start, "
                          "current_period_end = :end WHERE organization_id = :org"),
                     {"org": shop, "start": now - timedelta(hours=12), "end": now + timedelta(days=30)})
    accepted = client.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", headers=sam,
                           json={"input_text": "Notes."})
    assert accepted.status_code == 202, accepted.text


# === Task 2: the rolling 24 hours, what is not counted, payment failed, the usage read model =========================

DAILY = "proposal_generations_per_day"
DETAIL_KEYS = {"code", "message", "limit_kind", "used", "in_progress", "limit", "resets_at", "plan", "plan_name"}
DAY = timedelta(hours=24)
MICRO = timedelta(microseconds=1)


class Clock:
    """The instant the windows are read at; a test moves it, nothing sleeps. It starts at the real now."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    instant = Clock()
    monkeypatch.setattr(generation_usage, "_clock", lambda: instant.now)
    return instant


def founder(clock: Clock | None = None):
    """Founder Edition: only the daily key. Its subscription has a billing period, which the rolling window ignores."""
    now = clock.now if clock else datetime.now(timezone.utc)
    return entitled("founder", "Founder Edition", start=now - timedelta(days=3), end=now + timedelta(days=27),
                    **{DAILY: 5})


def _in_window(clock: Clock, count: int) -> list[datetime]:
    """``count`` instants inside the last 24 hours, the oldest 20 hours ago."""
    return [clock.now - timedelta(hours=20 - 4 * index) for index in range(count)]


def _expect_refused(engine, proposal_id, kind: str = "write_proposal") -> dict:
    with pytest.raises(generation_usage.GenerationLimitReached) as refused:
        _check(engine, proposal_id, kind)
    detail = refused.value.detail()
    assert set(detail) == DETAIL_KEYS
    return detail


def test_the_daily_key_is_named_proposal_generations_per_day():
    assert generation_usage.DAILY == DAILY
    assert DAILY in generation_usage.GENERATION_LIMITS and generation_usage.LIMIT in generation_usage.GENERATION_LIMITS


# --- the rolling 24 hours (Founder) -------------------------------------------------------------------------------

def test_a_plan_that_sets_only_the_daily_key_is_limited_and_holds_its_place(engine, plans, clock):
    """Pitfall 3: the early return of the check used to ask only for the three monthly keys."""
    plans["default"] = founder(clock)
    for moment in _in_window(clock, 4):
        _row(engine, moment)
    with Session(engine) as session:
        assert generation_usage.check(session, _proposal(engine), "write_proposal") is True  # limited: the lock is held


def test_the_sixth_founder_generation_is_refused_until_the_oldest_is_a_day_old(api, engine, plans, clock):
    plans["default"] = founder(clock)
    stamps = _in_window(clock, 5)
    for moment in stamps:
        _row(engine, moment)

    refused = _ask(api, _proposal(engine))

    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert set(detail) == DETAIL_KEYS
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"], detail["in_progress"]) == (
        "generation_limit_reached", DAILY, 5, 5, 0)
    assert detail["resets_at"] == _iso(stamps[0] + DAY)  # the oldest counted generation plus 24 hours
    assert (detail["plan"], detail["plan_name"]) == ("founder", "Founder Edition")


@pytest.mark.parametrize("kind", ["starter", "founder"])
@pytest.mark.parametrize(("counted", "admitted"), [(0, True), (4, True), (5, False), (6, False)])
def test_the_fifth_generation_of_a_window_is_accepted_and_the_sixth_refused(engine, plans, clock, kind, counted,
                                                                           admitted):
    plans["default"] = (founder(clock) if kind == "founder" else sales_rep(clock.now - timedelta(days=10),
                                                                          clock.now + timedelta(days=20)))
    for moment in _in_window(clock, counted):
        _row(engine, moment)
    proposal_id = _proposal(engine)
    if admitted:
        _check(engine, proposal_id)
    else:
        assert _expect_refused(engine, proposal_id)["used"] == counted


def test_a_generation_exactly_24_hours_old_no_longer_counts(engine, plans, clock):
    plans["default"] = founder(clock)
    for moment in _in_window(clock, 4)[1:] + [clock.now - MICRO * 3]:  # four counted
        _row(engine, moment)
    _row(engine, clock.now - DAY)  # exactly 24 hours old: outside
    assert _usage(engine).used == 4
    _check(engine, _proposal(engine))  # the fifth is accepted


def test_a_generation_one_microsecond_younger_than_a_day_still_counts_and_sets_the_reset(engine, plans, clock):
    plans["default"] = founder(clock)
    for moment in _in_window(clock, 4)[1:] + [clock.now - MICRO * 3]:
        _row(engine, moment)
    _row(engine, clock.now - DAY + MICRO)
    assert _usage(engine).used == 5
    detail = _expect_refused(engine, _proposal(engine))
    assert detail["resets_at"] == _iso(clock.now + MICRO)  # no rounding to the minute, the hour or the day
    clock.now += MICRO  # one microsecond later it is exactly a day old, and the place is free
    _check(engine, _proposal(engine))


def test_the_reset_of_an_empty_rolling_window_is_a_day_from_now(engine, plans, clock):
    plans["default"] = founder(clock)
    usage = _usage(engine)
    assert (usage.used, usage.limit, usage.window, usage.resets_at) == (0, 5, "rolling_24h", clock.now + DAY)


@pytest.mark.parametrize(("stamps", "refused", "counted"), [
    ("five inside, one exactly at the start", True, 5),
    ("one a microsecond before the start, four inside", False, 4),
    ("four inside, one exactly at the end", False, 4),
    ("four inside, one a microsecond before the end", True, 5),
])
def test_the_period_is_half_open_at_database_precision(engine, plans, clock, stamps, refused, counted):
    start, end = clock.now - timedelta(days=10, microseconds=7), clock.now + timedelta(days=20, microseconds=13)
    plans["default"] = sales_rep(start, end)
    inside = [start + timedelta(days=day) for day in (1, 2, 3, 4)]
    moments = {
        "five inside, one exactly at the start": [start, *inside],
        "one a microsecond before the start, four inside": [start - MICRO, *inside],
        "four inside, one exactly at the end": [*inside, end],
        "four inside, one a microsecond before the end": [*inside, end - MICRO],
    }[stamps]
    for moment in moments:
        _row(engine, moment)
    assert _usage(engine).used == counted
    if refused:
        assert _expect_refused(engine, _proposal(engine))["resets_at"] == _iso(end)
    else:
        _check(engine, _proposal(engine))


DECEMBER = datetime(2026, 12, 16, 12, 0, 0, 250000, tzinfo=timezone.utc)


@pytest.mark.parametrize("period", ["over", "not started", "unknown", "no end"])
def test_without_a_period_that_contains_now_the_calendar_month_is_the_window(engine, plans, clock, period):
    clock.now = DECEMBER
    start, end = {
        "over": (DECEMBER - timedelta(days=45), DECEMBER - timedelta(days=15)),
        "not started": (DECEMBER + timedelta(days=1), DECEMBER + timedelta(days=31)),
        "unknown": (None, None),
        "no end": (DECEMBER - timedelta(days=1), None),
    }[period]
    plans["default"] = sales_rep(start, end)
    for day in (2, 5, 9, 12, 15):  # December
        _row(engine, datetime(2026, 12, day, 8, tzinfo=timezone.utc))
    _row(engine, datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=timezone.utc))  # November: not counted
    usage = _usage(engine)
    assert (usage.used, usage.window, usage.resets_at) == (5, "calendar_month", datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert _expect_refused(engine, _proposal(engine))["resets_at"] == "2027-01-01T00:00:00Z"


def test_a_workspace_with_no_generations_has_the_full_allowance(engine, plans, clock):
    start, end = clock.now - timedelta(days=10), clock.now + timedelta(days=20)
    for plan in (sales_rep(start, end), founder(clock)):
        plans["default"] = plan
        usage = _usage(engine)
        assert (usage.used, usage.in_progress, usage.limit, usage.reached) == (0, 0, 5, False)
        _check(engine, _proposal(engine))


@pytest.mark.parametrize("plan", [
    entitled("internal", "Internal", status=None),
    entitled("enterprise", "Enterprise", status="active"),
    entitled("founders", "Founders (lifetime)", status=None),
    entitled("legacy", "Legacy", status="active", proposals_per_month=None),
], ids=["internal", "enterprise", "lifetime", "legacy"])
def test_a_plan_with_no_generation_limit_key_is_not_limited(engine, plans, clock, plan):
    plans["default"] = plan
    for index in range(30):
        _row(engine, clock.now - timedelta(minutes=index))
    with Session(engine) as session:
        assert generation_usage.check(session, _proposal(engine), "write_proposal") is False


def test_a_workspace_with_plan_none_is_refused_with_the_plan_required_code(engine, plans):
    plans["default"] = entitled("none", "No plan", status=None)
    detail = _expect_refused(engine, _proposal(engine))
    assert (detail["code"], detail["limit_kind"], detail["limit"]) == ("plan_required", "proposals_per_month", 0)


# --- one generation, counted once --------------------------------------------------------------------------------

def test_one_write_run_is_counted_once_however_it_is_recorded_polled_or_retried(api, engine, plans, clock):
    plans["default"] = founder(clock)
    proposal_id = _proposal(engine)
    run = _run(engine, proposal_id)
    job_id = _running_job(engine, proposal_id, run)
    assert generation_usage.record(engine, run) is True
    assert generation_usage.record(engine, run) is False  # recorded again
    with Session(engine) as session:
        assert generation_usage.add_row(session, run) is False  # settled again by the worker's recovery
    for how in ("recover", "reap"):
        _settle_cut_job(engine, job_id, how)  # the cut job is settled by the run: the row is there already
    for _ in range(3):  # polled
        assert api.get(f"/api/v1/proposals/{proposal_id}/agents/write-jobs/{job_id}").status_code == 200
    assert _usage(engine).used == 1


def test_a_rewrite_of_a_written_proposal_counts_as_one_more_generation(engine, plans, clock):
    plans["default"] = founder(clock)
    written = _proposal(engine)
    for moment in _in_window(clock, 3):
        _row(engine, moment)
    assert generation_usage.record(engine, _run(engine, written))
    assert generation_usage.record(engine, _run(engine, written))  # the rewrite
    assert _usage(engine).used == 5
    assert _expect_refused(engine, written)["used"] == 5


# --- what is not a generation -------------------------------------------------------------------------------------

def _four_counted_then_nothing_more_counts(engine, clock: Clock) -> None:
    assert _usage(engine).used == 4
    _check(engine, _proposal(engine))  # still room for the fifth


@pytest.mark.parametrize("status", ["failed", "running", "fallback"])
def test_a_write_that_left_no_draft_is_not_counted_against_a_founder(engine, plans, clock, status):
    plans["default"] = founder(clock)
    for moment in _in_window(clock, 4):
        _row(engine, moment)
    assert generation_usage.record(engine, _run(engine, _proposal(engine), status)) is False
    _four_counted_then_nothing_more_counts(engine, clock)


def test_a_section_regeneration_is_not_counted_and_not_refused_at_the_limit(api, engine, plans, clock, monkeypatch):
    plans["default"] = founder(clock)
    for moment in _in_window(clock, 5):
        _row(engine, moment)
    for moment in _in_window(clock, 3):
        _row(engine, moment, kind="section")
    assert _usage(engine).used == 5
    proposal_id = _proposal(engine)
    _sync_writer(monkeypatch)
    assert _regenerate(api, proposal_id).status_code == 200  # a revision, not a full generation
    assert _usage(engine).used == 5


def test_a_planning_document_is_not_counted_and_not_refused_at_the_limit(engine, plans, clock):
    from app.models.write_job import WriteJob
    from app.services import write_jobs

    plans["default"] = founder(clock)
    for moment in _in_window(clock, 5):
        _row(engine, moment)
    proposal_id = _proposal(engine)
    with Session(engine) as session:
        assert generation_usage.check(session, proposal_id, "planning_documents") is False
        job = write_jobs.enqueue(session, proposal_id, "planning_documents", {})
    assert _usage(engine).in_progress == 0 and _usage(engine).used == 5
    assert job.kind == "planning_documents" and isinstance(job, WriteJob)


# --- payment failed ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["past_due", "unpaid"])
def test_a_workspace_whose_payment_failed_is_refused_with_payment_required(api, engine, plans, monkeypatch, status):
    from app.models.write_job import WriteJob

    plans["default"] = entitled("none", "No plan", status=status)
    proposal_id = _proposal(engine)
    refusals = [
        api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                 json={"input_text": "Notes."}),
        api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal?background=true"),
        api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal"),
        _regenerate(api, proposal_id),
    ]
    for refused in refusals:
        assert refused.status_code == 402, refused.text
        detail = refused.json()["detail"]
        assert set(detail) == DETAIL_KEYS
        assert (detail["code"], detail["limit"], detail["plan"]) == ("payment_required", 0, "none")
        assert "payment" in detail["message"].lower() and "billing" in detail["message"].lower()
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []  # nothing was queued


def test_a_workspace_with_no_subscription_keeps_the_plan_required_code(api, engine, plans):
    plans["default"] = entitled("none", "No plan", status=None)
    detail = _ask(api, _proposal(engine)).json()["detail"]
    assert detail["code"] == "plan_required"


def test_the_payment_failure_is_read_from_the_subscription_status_not_the_request(engine, plans):
    """A plan that is still entitled (a lifetime purchase, an active subscription) is not payment_required, whatever
    else the entitlement says."""
    plans["default"] = entitled("founder", "Founder Edition", status="active", **{DAILY: 5})
    _check(engine, _proposal(engine))
    assert generation_usage.PAYMENT_REQUIRED == "payment_required"


# --- reading, editing and exporting never stop ---------------------------------------------------------------------

@pytest.fixture
def drafted(engine, api, tmp_path, monkeypatch):
    """A proposal of ACME with a finished draft, and its exports written under tmp_path."""
    from types import SimpleNamespace

    import app.services.document_service as docs_module
    from app.models import Proposal
    from app.schemas.proposal_writer import ProposalDraft

    monkeypatch.setattr(docs_module, "get_settings",
                        lambda: SimpleNamespace(generated_documents_dir=str(tmp_path / "out")))
    proposal_id = _proposal(engine)
    draft = ProposalDraft(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s",
                          scope_limitations=["Hosting is excluded."], pricing="Fixed fee.", executive_summary="e",
                          adversarial_estimate_notes=[])
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        proposal.msa_template = "none"
        session.add(proposal)
        from app.models import AgentRun

        session.add(AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed",
                             output_json=draft.model_dump_json()))
        session.commit()
    return proposal_id


@pytest.mark.parametrize("why", ["limit reached", "payment failed"])
def test_reading_editing_and_exporting_stay_open_when_generation_is_refused(api, engine, plans, clock, drafted, why):
    if why == "limit reached":
        plans["default"] = founder(clock)
        for moment in _in_window(clock, 5):
            _row(engine, moment)
    else:
        plans["default"] = entitled("none", "No plan", status="past_due")
    base = f"/api/v1/proposals/{drafted}"
    assert _ask(api, drafted).status_code == 402  # generating is refused

    assert api.get(f"{base}/agents/runs/latest/proposal-writer").status_code == 200  # read
    assert api.get(f"{base}/documents/preview").status_code == 200
    edited = api.patch(f"{base}/agents/draft", json={"executive_summary": "Owner edit."})  # edit
    assert edited.status_code == 200, edited.text
    exported = api.post(f"{base}/documents/markdown")  # export
    assert exported.status_code == 200, exported.text
    assert exported.json()["format"] == "md"


# --- the usage read model ---------------------------------------------------------------------------------------

def _usage_body(api, principal) -> dict:
    from app.core import auth
    from app.main import app

    app.dependency_overrides[auth.require_caller] = lambda: principal
    try:
        response = api.get("/api/v1/usage")
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)
    assert response.status_code == 200, response.text
    return response.json()


def _principal(role: str):
    from northstar_auth import Principal

    return Principal(person=None, organization_id=ACME, organization_slug="acme", role=role, via="api_key")


def test_the_usage_read_model_names_the_window_and_when_it_resets(api, engine, plans, clock):
    plans["default"] = founder(clock)
    stamps = _in_window(clock, 3)
    for moment in stamps:
        _row(engine, moment)
    body = _usage_body(api, _principal("member"))
    meter = body["proposal_generations"]
    assert (meter["limit"], meter["used"], meter["in_progress"], meter["reached"], meter["window"]) == (
        5, 3, 0, False, "rolling_24h")
    assert meter["resets_at"] == body["resets_at"] == _iso(stamps[0] + DAY)
    assert (body["plan"], body["plan_name"], body["payment_required"]) == ("founder", "Founder Edition", False)
    # Any member of the workspace reads the same numbers.
    assert _usage_body(api, _principal("viewer")) == _usage_body(api, _principal("owner")) == body


def test_the_usage_read_model_of_a_sales_rep_reports_the_billing_period(api, engine, plans, clock):
    start, end = clock.now - timedelta(days=10, microseconds=7), clock.now + timedelta(days=20, microseconds=13)
    plans["default"] = sales_rep(start, end)
    for days in (9, 5):
        _row(engine, clock.now - timedelta(days=days))
    meter = _usage_body(api, _principal("member"))["proposal_generations"]
    assert (meter["limit"], meter["used"], meter["window"], meter["resets_at"]) == (5, 2, "billing_period", _iso(end))


def test_the_usage_read_model_of_a_plan_without_a_period_reports_the_calendar_month(api, engine, plans, clock):
    plans["default"] = sales_rep(None, None)
    meter = _usage_body(api, _principal("member"))["proposal_generations"]
    assert (meter["window"], meter["resets_at"]) == ("calendar_month", _iso(generation_usage.month_bounds(clock.now)[1]))


def test_the_usage_read_model_says_when_payment_is_what_is_missing(api, engine, plans, clock):
    plans["default"] = entitled("none", "No plan", status="unpaid")
    body = _usage_body(api, _principal("member"))
    assert (body["plan"], body["plan_required"], body["payment_required"]) == ("none", True, True)


# --- Founder and failed payment, against the real `core` --------------------------------------------------------------

@spine
def test_a_founder_workspace_in_the_real_core_is_refused_its_sixth_generation_in_24_hours(
        client, world, superuser, app_engine):
    shop, sam = _client_workspace(world, "founderco")
    _, proposal_id = _work(client, sam, "Portal")
    now = datetime.now(timezone.utc)
    _subscribe(superuser, shop, "founder", "trialing", now - timedelta(days=3), now + timedelta(days=27))
    stamps = [now - timedelta(hours=hours) for hours in (20, 16, 12, 8, 4)]
    for moment in stamps:
        _row(app_engine, moment, organization=shop)
    ask = {"url": f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", "headers": sam,
           "json": {"input_text": "Notes."}}

    refused = client.post(**ask)

    assert refused.status_code == 402, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["used"]) == (
        "generation_limit_reached", DAILY, 5, 5)
    assert detail["resets_at"] == _iso(stamps[0] + DAY)
    usage = client.get("/api/v1/usage", headers=sam).json()["proposal_generations"]
    assert (usage["window"], usage["limit"], usage["used"], usage["resets_at"]) == (
        "rolling_24h", 5, 5, _iso(stamps[0] + DAY))

    with Session(app_engine) as session:  # the oldest generation is now a day old: its place is free again
        oldest = session.exec(select(GenerationUsage).where(GenerationUsage.created_at == stamps[0])).one()
        oldest.created_at = now - DAY - timedelta(seconds=1)
        session.add(oldest)
        session.commit()
    assert client.post(**ask).status_code == 202


@spine
def test_a_workspace_whose_payment_failed_in_the_real_core_is_refused_and_restored_when_it_is_paid(
        client, world, superuser, app_engine):
    shop, sam = _client_workspace(world, "lapsedco")
    _, proposal_id = _work(client, sam, "Portal")
    now = datetime.now(timezone.utc)
    _subscribe(superuser, shop, "starter", "past_due", now - timedelta(days=10), now + timedelta(days=20))
    ask = {"url": f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true", "headers": sam,
           "json": {"input_text": "Notes."}}

    refused = client.post(**ask)

    assert refused.status_code == 402, refused.text
    assert refused.json()["detail"]["code"] == "payment_required"
    usage = client.get("/api/v1/usage", headers=sam).json()
    assert (usage["plan"], usage["plan_required"], usage["payment_required"]) == ("none", True, True)
    assert client.get(f"/api/v1/proposals/{proposal_id}", headers=sam).status_code == 200  # still readable
    assert client.patch(f"/api/v1/proposals/{proposal_id}", headers=sam, json={"title": "Edited"}).status_code == 200

    with superuser.begin() as conn:  # the payment is confirmed (invoice.paid -> active)
        conn.execute(text("UPDATE core.organization_billing SET status = 'active' WHERE organization_id = :org"),
                     {"org": shop})
    assert client.post(**ask).status_code == 202


# --- concurrency, against Postgres ------------------------------------------------------------------------------------

needs_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="two requests only race on Postgres (PIPELINE_DATABASE_URL)")


@needs_postgres
@pytest.mark.parametrize("kind", ["starter", "founder"])
@pytest.mark.parametrize("requests", [2, 6])
def test_requests_arriving_together_at_a_count_of_four_admit_exactly_one(engine, plans, kind, requests):
    from threading import Barrier

    from concurrent.futures import ThreadPoolExecutor

    from app.services import write_jobs

    now = datetime.now(timezone.utc)
    plans["default"] = (founder() if kind == "founder" else sales_rep(now - timedelta(days=10),
                                                                     now + timedelta(days=20)))
    for moment in [now - timedelta(hours=hours) for hours in (20, 16, 12, 8)]:
        _row(engine, moment)
    proposals = [_proposal(engine) for _ in range(requests)]
    barrier = Barrier(requests)

    def ask(proposal_id):
        barrier.wait()
        with Session(engine) as session:
            try:
                write_jobs.enqueue(session, proposal_id, "write_proposal", {})
                return "queued"
            except generation_usage.GenerationLimitReached:
                return "refused"

    with ThreadPoolExecutor(requests) as pool:
        answers = sorted(pool.map(ask, proposals))
    assert answers == ["queued"] + ["refused"] * (requests - 1)
    assert _usage(engine).in_progress == 1  # the admitted write holds its slot


@needs_postgres
def test_a_synchronous_write_in_flight_holds_its_slot_against_the_next_founder_request(api, engine, plans,
                                                                                       blocking_writer):
    plans["default"] = founder()
    now = datetime.now(timezone.utc)
    for moment in [now - timedelta(hours=hours) for hours in (20, 16, 12, 8)]:
        _row(engine, moment)
    proposals = [_proposal(engine) for _ in range(6)]
    answers = _run_concurrently(api, blocking_writer, len(proposals), lambda client, index: client.post(
        f"/api/v1/proposals/{proposals[index]}/agents/write-proposal"))
    assert answers == [200] + [402] * 5
    assert _reservations(engine) == []


# --- the master revision after a review is the system's own work ---------------------------------------------------

from tests.test_adversarial import (  # noqa: E402,F401  (fixtures: env, and the autouse reset the review needs)
    FakeTransport, env, launch, reset, result, writer, writer_runs)


def test_the_master_revision_after_a_review_is_not_a_generation(env):
    from app.models import AgentConfig, Client, Proposal
    from app.services.adversarial.worker import process_panel

    engine, proposal_id = env
    with Session(engine) as session:  # the proposal belongs to a workspace, so its generations are counted
        proposal = session.get(Proposal, proposal_id)
        client = session.get(Client, proposal.client_id)
        client.organization_id = ACME
        session.add(client)
        session.commit()
        proposal.organization_id = ACME
        session.add(proposal)
        for configuration in session.exec(select(AgentConfig)):  # the workspace's own review configuration
            configuration.organization_id = ACME
            session.add(configuration)
        session.commit()
    (base,) = writer_runs(env)
    assert generation_usage.record(engine, base)  # the customer's generation: counted
    FakeTransport.behavior = "correctable"
    reviser = writer([("executive_summary", "Proposed approach with buyer acceptance.")])

    process_panel(engine, launch(env), FakeTransport, reviser)

    revision = [run for run in writer_runs(env) if run.id != base.id]
    assert len(revision) == 1 and revision[0].status == "completed"  # the system's master revision exists
    with Session(engine) as session:
        assert [row.agent_run_id for row in session.exec(select(GenerationUsage)).all()] == [base.id]
    assert _usage(engine, plan=None).used == 1
