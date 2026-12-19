"""Proposal generations against the organization's plan (NRST-121, NRST-122): what is counted, when a write is
refused, and what the API answers.

The plan comes from tests' own stand-in (northstar_auth.testing.make_plan): the unit suite has no `core`. The whole
file runs on SQLite, and on Postgres when PIPELINE_DATABASE_URL is set (each test in a schema of its own), which is
where two requests can really race for the last generation.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from northstar_auth.testing import make_plan
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlmodel import Session, SQLModel, select

from app.models import AgentRun, Client, GenerationUsage, Proposal
from app.models.write_job import WriteJob
from app.services import generation_usage, write_jobs
from app.services.generation_usage import GenerationLimitReached

POSTGRES_URL = os.environ.get("PIPELINE_DATABASE_URL")
ACME, GLOBEX = uuid4(), uuid4()
PROPOSALS, REVISIONS = generation_usage.PROPOSALS, generation_usage.REVISIONS
FREE = make_plan(**{PROPOSALS: 3, REVISIONS: 3})  # the seeded free plan (core 0018)
MONTHLY = make_plan("monthly", proposal_generations_per_month=5)  # the older limit, for a plan that still sets it


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import app.core.db as db

    if POSTGRES_URL:
        schema = f"usage_{uuid.uuid4().hex[:8]}"
        admin = db.make_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        item = db.make_engine(POSTGRES_URL, connect_args={"options": f"-csearch_path={schema}"}, pool_size=20)
    else:
        item = db.make_engine(f"sqlite:///{tmp_path / 'usage.db'}", connect_args={"timeout": 30})
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    yield item
    item.dispose()
    if POSTGRES_URL:
        with admin.connect() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the tests at the end call the real
    app.core.auth.organization_plan, and the rest set plans through ``plans``."""


@pytest.fixture
def plans(monkeypatch):
    """Which plan each organization is on; one that is not listed is on ``plans["default"]``, FREE unless set. Set
    ``plans[None]`` to stand for an installation where nothing sets a plan (sign-in off)."""
    table: dict = {}

    def plan(organization_id):
        return None if None in table else table.get(organization_id, table.get("default", FREE))

    monkeypatch.setattr(generation_usage, "_plan", plan)
    return table


@pytest.fixture
def monthly(plans):
    """Every organization on a plan that sets only the older monthly generation limit (5)."""
    plans["default"] = MONTHLY
    return plans


@pytest.fixture
def api(engine):
    from app.api.deps import get_session
    from app.main import app

    def session():
        with Session(engine) as item:
            yield item

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


def _proposal(engine, organization: UUID | None = ACME, member: UUID | None = None) -> UUID:
    with Session(engine) as session:
        client = Client(company_name="Acme", organization_id=organization, membership_id=member)
        session.add(client)
        session.commit()
        item = Proposal(client_id=client.id, title="Portal", organization_id=organization, membership_id=member)
        session.add(item)
        session.commit()
        return item.id


def _run(engine, proposal_id: UUID, status: str = "completed") -> AgentRun:
    with Session(engine, expire_on_commit=False) as session:
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        session.add(run)
        session.commit()
        return run


def _generate(engine, organization: UUID | None = ACME, count: int = 1, **proposal) -> list[UUID]:
    """``count`` finished generations, each on a proposal of its own. Returns the proposals."""
    made = []
    for _ in range(count):
        proposal_id = _proposal(engine, organization, **proposal)
        assert generation_usage.record(engine, _run(engine, proposal_id))
        made.append(proposal_id)
    return made


def _usage(engine, organization: UUID = ACME, **kwargs) -> generation_usage.Usage:
    with Session(engine) as session:
        return generation_usage.usage_for(session, organization, **kwargs)


def _queue(engine, organization: UUID | None = ACME, kind: str = "write_proposal") -> UUID:
    proposal_id = _proposal(engine, organization)
    with Session(engine) as session:
        return write_jobs.enqueue(session, proposal_id, kind, {}).id


def _settle(engine, job_id: UUID, status: str) -> None:
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        job.status = status
        session.add(job)
        session.commit()


# --- what is counted (NRST-121) ----------------------------------------------------------------------------------

def test_a_write_that_left_a_draft_is_one_generation(engine, plans):
    proposal_id = _proposal(engine)
    run = _run(engine, proposal_id)
    assert generation_usage.record(engine, run) is True
    with Session(engine) as session:
        row = session.exec(select(GenerationUsage)).one()
    assert (row.organization_id, row.written_proposal_id, row.agent_run_id) == (ACME, proposal_id, run.id)
    assert _usage(engine).used == 1


@pytest.mark.parametrize("status", ["failed", "running", "fallback"])
def test_a_write_that_left_no_draft_counts_nothing(engine, plans, status):
    assert generation_usage.record(engine, _run(engine, _proposal(engine), status)) is False
    assert _usage(engine).used == 0


def test_one_run_is_counted_once(engine, plans):
    run = _run(engine, _proposal(engine))
    assert generation_usage.record(engine, run) is True
    assert generation_usage.record(engine, run) is False
    assert _usage(engine).used == 1


def test_a_rewrite_of_the_same_proposal_counts_again(engine, plans):
    proposal_id = _proposal(engine)
    for _ in range(2):
        generation_usage.record(engine, _run(engine, proposal_id))
    assert _usage(engine).used == 2


def test_a_proposal_of_no_organization_counts_nothing(engine, plans):
    assert generation_usage.record(engine, _run(engine, _proposal(engine, None))) is False
    with Session(engine) as session:
        assert session.exec(select(GenerationUsage)).all() == []


def test_deleting_the_proposal_does_not_give_the_generation_back(engine, plans):
    (proposal_id,) = _generate(engine)
    with Session(engine) as session:
        session.delete(session.get(Proposal, proposal_id))
        session.commit()
        assert session.exec(select(AgentRun)).all() == []  # the run went with its proposal
    assert _usage(engine).used == 1


def test_each_organization_has_its_own_count(engine, plans):
    _generate(engine, ACME, 3)
    _generate(engine, GLOBEX, 1)
    assert (_usage(engine, ACME).used, _usage(engine, GLOBEX).used) == (3, 1)


def test_a_private_draft_counts_against_its_organization_whoever_asks(engine, plans):
    """The count is the organization's, past what the caller's session can see (app.core.tenancy)."""
    from app.core import tenancy

    ada, grace = uuid4(), uuid4()
    _generate(engine, ACME, 2, member=ada)
    _generate(engine, ACME, 1)
    with Session(engine) as session:
        tenancy.scope(session, ACME, grace, private_only=True)
        usage = generation_usage.usage_for(session, ACME)
    assert usage.used == 3
    with Session(engine) as session:
        assert {row.membership_id for row in session.exec(select(GenerationUsage))} == {ada, None}


def test_the_count_is_of_the_calendar_month_in_utc(engine, plans):
    _generate(engine, ACME, 2)
    last_month = generation_usage.month_bounds()[0] - timedelta(seconds=1)
    with Session(engine) as session:
        old = session.exec(select(GenerationUsage)).first()
        old.created_at = last_month
        session.add(old)
        session.commit()
    assert _usage(engine).used == 1
    # Asked a month ago, last month's row is the one that counts.
    assert _usage(engine, now=last_month).used == 1


@pytest.mark.parametrize(("now", "start", "following"), [
    ("2026-12-03T17:00:00+00:00", "2026-12-01T00:00:00+00:00", "2027-01-01T00:00:00+00:00"),
    ("2027-02-28T23:59:59+00:00", "2027-02-01T00:00:00+00:00", "2027-03-01T00:00:00+00:00"),
    # 19:00 on the 31st in Chicago is already the 1st in UTC.
    ("2027-01-31T19:00:00-06:00", "2027-02-01T00:00:00+00:00", "2027-03-01T00:00:00+00:00"),
])
def test_month_bounds(now, start, following):
    assert generation_usage.month_bounds(datetime.fromisoformat(now)) == (
        datetime.fromisoformat(start), datetime.fromisoformat(following))


def test_the_writer_body_records_a_synchronous_and_a_queued_write_alike(engine, plans):
    """write_jobs.call_writer is the one place both paths pass through."""
    proposal_id = _proposal(engine)

    def writer(session, proposal_id, request, **kwargs):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    with Session(engine) as session:
        write_jobs.run_write(session, proposal_id, "write_proposal", None, writer=writer)
    assert _usage(engine).used == 1

    def failing(session, proposal_id, request, **kwargs):
        raise RuntimeError("model unavailable")

    with Session(engine) as session, pytest.raises(RuntimeError):
        write_jobs.run_write(session, proposal_id, "write_proposal", None, writer=failing)
    assert _usage(engine).used == 1


def test_planning_documents_are_not_counted(engine, plans, monkeypatch):
    from app.schemas.planning_document import PlanningGenerateRequest

    proposal_id = _proposal(engine)

    def writer(session, proposal_id, request, **kwargs):
        return _run(engine, proposal_id)

    with Session(engine) as session:
        prepared = write_jobs.Prepared(PlanningGenerateRequest.model_construct(), None)
        write_jobs.call_writer(session, proposal_id, prepared, writer=writer)
    assert _usage(engine).used == 0


def _kinds(engine) -> list[str]:
    with Session(engine) as session:
        return [row.kind for row in session.exec(select(GenerationUsage)).all()]


def test_write_rows_are_kind_write(engine, plans):
    _generate(engine, ACME, 2)
    assert _kinds(engine) == ["write", "write"]


def _regenerating(monkeypatch, status: str):
    import app.api.routes.agents as routes

    def regenerate(session, proposal_id, request):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(routes, "regenerate_proposal_section", regenerate)


def test_section_regeneration_is_recorded_as_section(api, engine, plans, monkeypatch):
    _regenerating(monkeypatch, "completed")
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/draft/regenerate-section",
                        json={"section_key": "technical_approach"})
    assert response.status_code == 200, response.text
    with Session(engine) as session:
        rows = session.exec(select(GenerationUsage)).all()
    assert [(row.kind, row.organization_id, row.written_proposal_id, str(row.agent_run_id)) for row in rows] == [
        ("section", ACME, proposal_id, response.json()["id"])]
    assert _usage(engine).used == 0  # a revision, never counted toward proposal_generations_per_month


def test_failed_section_regeneration_records_nothing(api, engine, plans, monkeypatch):
    _regenerating(monkeypatch, "failed")
    proposal_id = _proposal(engine)
    api.post(f"/api/v1/proposals/{proposal_id}/agents/draft/regenerate-section", json={"section_key": "pricing"})
    assert _kinds(engine) == []


def test_a_failure_to_record_a_section_never_fails_the_regeneration(api, engine, plans, monkeypatch, caplog):
    _regenerating(monkeypatch, "completed")
    monkeypatch.setattr(generation_usage, "GenerationUsage", None)  # the insert raises
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/draft/regenerate-section",
                        json={"section_key": "pricing"})
    assert response.status_code == 200
    assert "generation_usage.not_recorded" in caplog.text


def test_a_failure_to_record_never_fails_the_write(engine, plans, monkeypatch, caplog):
    run = _run(engine, _proposal(engine))
    monkeypatch.setattr(generation_usage, "GenerationUsage", None)  # the insert raises
    assert generation_usage.record(engine, run) is False
    assert "generation_usage.not_recorded" in caplog.text


# --- the limit (NRST-122) ----------------------------------------------------------------------------------------

def test_the_fifth_generation_is_queued_and_the_sixth_refused(engine, monthly):
    _generate(engine, ACME, 4)
    fifth = _queue(engine)
    assert _usage(engine).in_progress == 1
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    usage = refused.value.usage
    assert (usage.used, usage.in_progress, usage.limit, usage.plan_key) == (4, 1, 5, "monthly")
    assert usage.resets_at == generation_usage.month_bounds()[1]
    with Session(engine) as session:
        assert [job.id for job in session.exec(select(WriteJob))] == [fifth]  # the refused one left no job


def test_the_refusal_says_how_many_and_when_it_starts_again(engine, monthly):
    _generate(engine, ACME, 5)
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    detail = refused.value.detail()
    resets = generation_usage.month_bounds()[1]
    assert detail == {
        "code": "generation_limit_reached",
        "message": (f"This organization has used all 5 proposal generations the Monthly plan allows this month. "
                    f"The count starts again on {resets.day} {resets:%B %Y}."),
        "limit_kind": "proposal_generations_per_month", "used": 5, "in_progress": 0, "limit": 5, "plan": "monthly",
        "plan_name": "Monthly",
        "resets_at": resets.isoformat().replace("+00:00", "Z"),
    }


def test_a_queued_write_that_fails_frees_its_place(engine, monthly):
    _generate(engine, ACME, 4)
    fifth = _queue(engine)
    with pytest.raises(GenerationLimitReached):
        _queue(engine)
    _settle(engine, fifth, "failed")
    _queue(engine)


def test_a_job_whose_run_is_already_counted_is_not_counted_twice(engine, monthly):
    """Between the writer finishing and its job settling, the generation is in `used` only."""
    _generate(engine, ACME, 3)
    job_id = _queue(engine)
    with Session(engine) as session:
        job = session.get(WriteJob, job_id)
        run = _run(engine, job.proposal_id)
        job.status, job.agent_run_id = "running", run.id
        session.add(job)
        session.commit()
    generation_usage.record(engine, run)
    usage = _usage(engine)
    assert (usage.used, usage.in_progress) == (4, 0)
    _queue(engine)  # the fifth


def test_a_plan_with_a_higher_limit_uses_its_own(engine, monthly):
    monthly[ACME] = make_plan("premium", proposal_generations_per_month=7)
    _generate(engine, ACME, 6)
    _queue(engine)
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    assert (refused.value.usage.limit, refused.value.usage.plan_name) == (7, "Premium")


def test_a_plan_without_the_limit_is_not_limited(engine, monthly):
    monthly[ACME] = make_plan("premium")
    _generate(engine, ACME, 12)
    _queue(engine)
    assert _usage(engine).limit is None and not _usage(engine).reached


def test_one_organization_at_its_limit_does_not_stop_another(engine, monthly):
    _generate(engine, ACME, 5)
    _queue(engine, GLOBEX)
    with pytest.raises(GenerationLimitReached):
        _queue(engine, ACME)


def test_nothing_is_limited_where_nothing_sets_a_plan(engine, monthly):
    """Sign-in off: app.core.auth.organization_plan answers None."""
    monthly[None] = True
    _generate(engine, ACME, 9)
    _queue(engine)
    _queue(engine, None)


def test_a_proposal_of_no_organization_is_never_refused(engine, monthly):
    _generate(engine, ACME, 5)
    _queue(engine, None)


def test_planning_documents_are_not_refused_at_the_limit(engine, monthly):
    _generate(engine, ACME, 5)
    _queue(engine, kind="planning_documents")
    assert _usage(engine).in_progress == 0


def test_a_member_cannot_get_past_the_limit_with_a_private_draft(engine, monthly):
    from app.core import tenancy

    ada = uuid4()
    _generate(engine, ACME, 5)
    proposal_id = _proposal(engine, ACME, member=ada)
    with Session(engine) as session, pytest.raises(GenerationLimitReached):
        tenancy.scope(session, ACME, ada, private_only=True)
        write_jobs.enqueue(session, proposal_id, "write_from_input", {})


@pytest.mark.skipif(not POSTGRES_URL, reason="two requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_two_requests_for_the_last_generation_queue_one(engine, monthly):
    _generate(engine, ACME, 4)
    proposals = [_proposal(engine) for _ in range(6)]
    barrier = Barrier(len(proposals))

    def ask(proposal_id):
        barrier.wait()
        with Session(engine) as session:
            try:
                write_jobs.enqueue(session, proposal_id, "write_proposal", {})
                return "queued"
            except GenerationLimitReached:
                return "refused"

    with ThreadPoolExecutor(len(proposals)) as pool:
        answers = sorted(pool.map(ask, proposals))
    assert answers == ["queued"] + ["refused"] * 5
    assert _usage(engine).in_progress == 1


# --- the API -------------------------------------------------------------------------------------------------------

def test_a_queued_write_at_the_limit_is_a_402_with_the_numbers(api, engine, monthly):
    _generate(engine, ACME, 5)
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                        json={"input_text": "Notes."})
    assert response.status_code == 402, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["used"], detail["limit"], detail["plan"]) == ("generation_limit_reached", 5, 5, "monthly")
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []


@pytest.mark.parametrize("path, body", [("write-from-input", {"input_text": "Notes."}), ("write-proposal", None)])
def test_a_synchronous_write_at_the_limit_is_a_402_and_runs_nothing(api, engine, monthly, monkeypatch, path, body):
    import app.api.routes.agents as routes

    def writer(*args, **kwargs):
        raise AssertionError("the writer must not run")

    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    _generate(engine, ACME, 5)
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/{path}", json=body)
    assert response.status_code == 402, response.text
    assert response.json()["detail"]["code"] == "generation_limit_reached"
    with Session(engine) as session:
        assert session.exec(select(routes.QARecord)).all() == []  # refused before the notes were saved


def test_a_synchronous_write_under_the_limit_runs_and_is_counted(api, engine, monthly, monkeypatch):
    import app.api.routes.agents as routes

    def writer(session, proposal_id, request, **kwargs):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    _generate(engine, ACME, 4)
    proposal_id = _proposal(engine)
    assert api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal").status_code == 200
    assert _usage(engine).used == 5
    assert api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal").status_code == 402


def test_usage_with_sign_in_off_is_unlimited(api, engine):
    whole = api.get("/api/v1/usage").json()
    assert (whole["plan"], whole["plan_required"], whole["revisions_per_proposal"]) == (None, False, None)
    assert whole["proposals"] == {"used": 0, "in_progress": 0, "limit": None, "reached": False}
    body = whole["proposal_generations"]
    assert (body["used"], body["in_progress"], body["limit"], body["reached"]) == (0, 0, None, False)
    assert body["resets_at"].endswith("Z")


def test_usage_for_a_signed_in_caller(api, engine, monthly, monkeypatch):
    from northstar_auth import Principal

    from app.core import auth
    from app.main import app

    _generate(engine, ACME, 4)
    _queue(engine)
    principal = Principal(person=None, organization_id=ACME, organization_slug="acme", role="member", via="api_key")
    app.dependency_overrides[auth.require_caller] = lambda: principal
    try:
        body = api.get("/api/v1/usage").json()
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)
    resets_at = generation_usage.month_bounds()[1].isoformat().replace("+00:00", "Z")
    assert body == {
        "plan": "monthly", "plan_name": "Monthly", "plan_required": False, "payment_required": False,
        "resets_at": resets_at,
        "proposals": {"used": 4, "in_progress": 1, "limit": None, "reached": False},
        "revisions_per_proposal": None,
        "proposal_generations": {"used": 4, "in_progress": 1, "limit": 5, "plan": "monthly", "plan_name": "Monthly",
                                 "reached": True, "resets_at": resets_at, "window": "calendar_month"},
    }


# --- Sales-Funnel-Hub ----------------------------------------------------------------------------------------------

def test_a_handoff_at_the_limit_is_refused_and_makes_nothing(api, engine, monthly, monkeypatch, caplog):
    from app.core.config import get_settings
    from tests import test_sales_funnel as hub

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", hub.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", hub.ORGANIZATION_ID)
    _generate(engine, hub.ORGANIZATION_ID, 5)
    with Session(engine) as session:
        before = len(session.exec(select(Proposal)).all()), len(session.exec(select(Client)).all())

    response = hub.receive(api, hub.brief())

    assert response.status_code == 402, response.text
    assert "used all 5 proposal generations" in response.json()["detail"]
    assert "sales_funnel.handoff_refused" in caplog.text
    with Session(engine) as session:
        assert (len(session.exec(select(Proposal)).all()), len(session.exec(select(Client)).all())) == before
        assert session.exec(select(WriteJob)).all() == []


def test_a_handoff_under_the_limit_holds_a_place(api, engine, monthly, monkeypatch):
    from app.core.config import get_settings
    from tests import test_sales_funnel as hub

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", hub.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", hub.ORGANIZATION_ID)
    _generate(engine, hub.ORGANIZATION_ID, 4)
    hub.rated(engine)
    assert hub.receive(api, hub.brief()).status_code == 202
    assert _usage(engine, hub.ORGANIZATION_ID).in_progress == 1


# --- proposals per month and revisions per proposal (NRST-122, core 0018) ------------------------------------------

def _write(engine, proposal_id: UUID, kind: str = generation_usage.KIND_WRITE) -> None:
    assert generation_usage.record(engine, _run(engine, proposal_id), kind)


def _check(engine, proposal_id: UUID, kind: str = "write_proposal") -> None:
    with Session(engine) as session:
        generation_usage.check(session, proposal_id, kind)


def _revisions(engine, proposal_id: UUID) -> generation_usage.Meter:
    with Session(engine) as session:
        return generation_usage.proposal_revisions(session, proposal_id)


def _as(principal_organization: UUID):
    from northstar_auth import Principal

    return Principal(person=None, organization_id=principal_organization, organization_slug="acme", role="member",
                     via="api_key")


def test_third_proposal_allowed_fourth_refused(engine, plans):
    _generate(engine, ACME, 2)
    third = _proposal(engine)
    _check(engine, third)
    _write(engine, third)
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine))
    detail = refused.value.detail()
    assert (detail["limit_kind"], detail["code"], detail["limit"], detail["used"]) == (
        "proposals_per_month", "generation_limit_reached", 3, 3)
    resets = generation_usage.month_bounds()[1]
    assert detail["message"] == (f"This organization has started all 3 proposals the Free plan allows this month. "
                                 f"The count starts again on {resets.day} {resets:%B %Y}.")


def test_rewrite_is_a_revision_not_a_proposal(engine, plans):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    _write(engine, proposal_id)
    assert _usage(engine).proposals.used == 1
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=2, in_progress=0, limit=3)


def test_fourth_revision_refused(engine, plans):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    _write(engine, proposal_id)
    _check(engine, proposal_id, generation_usage.SECTION_KIND)  # the third revision is allowed
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    assert _revisions(engine, proposal_id).reached
    for kind in ("write_proposal", "write_from_input", generation_usage.SECTION_KIND):
        with pytest.raises(GenerationLimitReached) as refused:
            _check(engine, proposal_id, kind)
        detail = refused.value.detail()
        assert (detail["limit_kind"], detail["code"], detail["used"], detail["limit"]) == (
            "revisions_per_proposal", "generation_limit_reached", 3, 3)
        assert detail["message"] == "This proposal has had all 3 revisions the Free plan allows."


def test_revisions_are_per_proposal(engine, plans):
    first, second = _generate(engine, ACME, 2)
    for _ in range(3):
        _write(engine, first)
    with pytest.raises(GenerationLimitReached):
        _check(engine, first)
    _check(engine, second)
    _check(engine, second, generation_usage.SECTION_KIND)
    assert _revisions(engine, second).used == 0


def test_revision_of_last_months_proposal_does_not_count_this_month(engine, plans):
    (old,) = _generate(engine)
    last_month = generation_usage.month_bounds()[0] - timedelta(days=3)
    with Session(engine) as session:
        row = session.exec(select(GenerationUsage)).one()
        row.created_at = last_month
        session.add(row)
        session.commit()
    _generate(engine, ACME, 2)
    _check(engine, old)  # a revision: the month is not asked
    _write(engine, old)
    assert _usage(engine).proposals.used == 2
    assert _revisions(engine, old).used == 1
    _check(engine, _proposal(engine))  # the third proposal of this month


def test_deleting_a_proposal_gives_nothing_back(engine, plans):
    made = _generate(engine, ACME, 3)
    with Session(engine) as session:
        session.delete(session.get(Proposal, made[0]))
        session.commit()
    assert _usage(engine).proposals.used == 3
    with pytest.raises(GenerationLimitReached):
        _check(engine, _proposal(engine))


def test_plan_none_refuses_with_plan_required(api, engine, plans):
    plans[ACME] = make_plan("none", "No plan", **{PROPOSALS: 0})
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                        json={"input_text": "Notes."})
    assert response.status_code == 402, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["limit_kind"], detail["limit"], detail["plan"]) == (
        "plan_required", "proposals_per_month", 0, "none")
    assert detail["message"] == "This organization has no plan that includes proposals. Choose a plan to write one."


def test_founders_is_unlimited(engine, plans):
    plans[ACME] = make_plan("founders")
    for _ in range(10):
        proposal_id = _proposal(engine)
        _check(engine, proposal_id)
        _write(engine, proposal_id)
    for kind in ("write_proposal", generation_usage.SECTION_KIND) * 5:
        _check(engine, proposal_id, kind)
        _write(engine, proposal_id, generation_usage.KIND_SECTION if kind == generation_usage.SECTION_KIND else "write")
    usage = _usage(engine)
    assert (usage.proposals.used, usage.proposals.limit, usage.revisions_limit) == (10, None, None)
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=10, in_progress=0, limit=None)


def test_queued_first_writes_hold_places(engine, plans):
    _generate(engine, ACME, 2)
    _queue(engine)
    assert _usage(engine).proposals == generation_usage.Meter(used=2, in_progress=1, limit=3)
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    assert refused.value.detail()["limit_kind"] == "proposals_per_month"


def test_a_queued_rewrite_holds_a_revision_not_a_proposal(engine, plans):
    (proposal_id,) = _generate(engine)
    with Session(engine) as session:
        write_jobs.enqueue(session, proposal_id, "write_proposal", {})
    assert _usage(engine).proposals == generation_usage.Meter(used=1, in_progress=0, limit=3)
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=0, in_progress=1, limit=3)


def test_a_section_regeneration_of_a_proposal_with_no_row_starts_a_proposal(engine, plans):
    """A proposal with no ledger row (imported, or written before the ledger): its first section regeneration starts
    it, checked against proposals_per_month and counted in the month of its row (final review P1)."""
    _generate(engine, ACME, 2)
    proposal_id = _proposal(engine)
    _check(engine, proposal_id, generation_usage.SECTION_KIND)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    assert _usage(engine).proposals.used == 3
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=0, in_progress=0, limit=3)
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine), generation_usage.SECTION_KIND)
    assert refused.value.detail()["limit_kind"] == "proposals_per_month"


def test_the_older_limit_still_applies_beside_the_new_ones(engine, plans):
    plans[ACME] = make_plan("legacy", proposal_generations_per_month=2, **{PROPOSALS: 3, REVISIONS: 3})
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine))
    assert refused.value.detail()["limit_kind"] == "proposal_generations_per_month"
    _check(engine, proposal_id, generation_usage.SECTION_KIND)  # a section never counted toward it


@pytest.mark.skipif(not POSTGRES_URL, reason="requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_six_at_once_for_the_last_proposal(engine, plans):
    _generate(engine, ACME, 2)
    proposals = [_proposal(engine) for _ in range(6)]
    barrier = Barrier(len(proposals))

    def ask(proposal_id):
        barrier.wait()
        with Session(engine) as session:
            try:
                write_jobs.enqueue(session, proposal_id, "write_from_input", {})
                return "queued"
            except GenerationLimitReached:
                return "refused"

    with ThreadPoolExecutor(len(proposals)) as pool:
        answers = sorted(pool.map(ask, proposals))
    assert answers == ["queued"] + ["refused"] * 5
    assert _usage(engine).proposals.in_progress == 1


def test_handoff_refused_at_three_proposals(api, engine, plans, monkeypatch):
    from app.core.config import get_settings
    from tests import test_sales_funnel as hub

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", hub.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", hub.ORGANIZATION_ID)
    _generate(engine, hub.ORGANIZATION_ID, 3)
    response = hub.receive(api, hub.brief())
    assert response.status_code == 402, response.text
    assert "started all 3 proposals" in response.json()["detail"]
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []


def _regenerate(api, proposal_id: UUID):
    return api.post(f"/api/v1/proposals/{proposal_id}/agents/draft/regenerate-section",
                    json={"section_key": "technical_approach"})


def test_a_section_regeneration_past_the_revisions_is_a_402_and_runs_nothing(api, engine, plans, monkeypatch):
    import app.api.routes.agents as routes

    (proposal_id,) = _generate(engine)
    for _ in range(3):
        _write(engine, proposal_id)

    def regenerate(*args, **kwargs):
        raise AssertionError("the regeneration must not run")

    monkeypatch.setattr(routes, "regenerate_proposal_section", regenerate)
    response = _regenerate(api, proposal_id)
    assert response.status_code == 402, response.text
    assert response.json()["detail"]["limit_kind"] == "revisions_per_proposal"


def test_a_section_regeneration_under_the_revisions_runs_and_is_one(api, engine, plans, monkeypatch):
    _regenerating(monkeypatch, "completed")
    (proposal_id,) = _generate(engine)
    assert _regenerate(api, proposal_id).status_code == 200
    assert _revisions(engine, proposal_id).used == 1


def test_a_planning_document_cannot_be_section_regenerated_and_counts_nothing(api, engine, plans):
    """Planning documents count as nothing. Their runs (agent_name planning_documents) are never what a section
    regeneration acts on: it needs a proposal_writer run, so it refuses (400) and records nothing."""
    _generate(engine, ACME, 2)
    proposal_id = _proposal(engine)
    with Session(engine) as session:
        session.add(AgentRun(proposal_id=proposal_id, agent_name="planning_documents", status="completed",
                             output_json="{}"))
        session.commit()
    response = _regenerate(api, proposal_id)
    assert response.status_code == 400, response.text
    assert _kinds(engine) == ["write"] * 2  # the other proposals' writes; nothing for this one


def test_usage_route_shape(api, engine, plans):
    from app.core import auth
    from app.main import app

    _generate(engine)
    app.dependency_overrides[auth.require_caller] = lambda: _as(ACME)
    try:
        body = api.get("/api/v1/usage").json()
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)
    resets_at = generation_usage.month_bounds()[1].isoformat().replace("+00:00", "Z")
    assert body == {
        "plan": "free", "plan_name": "Free", "plan_required": False, "payment_required": False,
        "resets_at": resets_at,
        "proposals": {"used": 1, "in_progress": 0, "limit": 3, "reached": False},
        "revisions_per_proposal": 3,
        "proposal_generations": {"used": 1, "in_progress": 0, "limit": None, "plan": "free", "plan_name": "Free",
                                 "reached": False, "resets_at": resets_at, "window": "calendar_month"},
    }


def test_usage_route_plan_required(api, engine, plans):
    from app.core import auth
    from app.main import app

    plans[ACME] = make_plan("none", "No plan", **{PROPOSALS: 0})
    app.dependency_overrides[auth.require_caller] = lambda: _as(ACME)
    try:
        body = api.get("/api/v1/usage").json()
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)
    assert (body["plan"], body["plan_required"]) == ("none", True)
    assert body["proposals"] == {"used": 0, "in_progress": 0, "limit": 0, "reached": True}


def test_proposal_usage_route(api, engine, plans):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    response = api.get(f"/api/v1/proposals/{proposal_id}/usage")
    assert response.status_code == 200, response.text
    assert response.json() == {"revisions": {"used": 2, "in_progress": 0, "limit": 3, "reached": False},
                               "written": True}
    assert api.get(f"/api/v1/proposals/{uuid4()}/usage").status_code == 404


# --- fix round 1: scope, section-only proposals, no plan --------------------------------------------------------------

NONE = make_plan("none", "No plan", **{PROPOSALS: 0})
NONE_0018 = make_plan("none", "No plan", **{PROPOSALS: 0, REVISIONS: 0})  # the seed as it is about to be


def test_a_section_regeneration_of_a_missing_proposal_is_a_404_before_any_limit(api, engine, plans):
    response = _regenerate(api, uuid4())
    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Proposal not found"}


@pytest.fixture
def api_as_globex(engine):
    """The API with every request's session held to GLOBEX (app.core.tenancy.scope), as a signed-in GLOBEX member's."""
    from app.api.deps import get_session
    from app.core import tenancy
    from app.main import app

    def session():
        with Session(engine) as item:
            tenancy.scope(item, GLOBEX)
            yield item

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


def test_another_organizations_capped_proposal_is_not_found_and_tells_nothing(api_as_globex, engine, plans,
                                                                              monkeypatch):
    """The limit check reads past tenancy, so the proposal is looked up in the caller's scope first: a section
    regeneration or the usage of ACME's proposal, asked as GLOBEX, is a 404 that names neither plan nor usage."""
    import app.api.routes.agents as routes

    def regenerate(*args, **kwargs):
        raise AssertionError("the regeneration must not run")

    monkeypatch.setattr(routes, "regenerate_proposal_section", regenerate)
    (proposal_id,) = _generate(engine)
    for _ in range(3):
        _write(engine, proposal_id)
    for response in (_regenerate(api_as_globex, proposal_id),
                     api_as_globex.get(f"/api/v1/proposals/{proposal_id}/usage")):
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Proposal not found"}


def test_a_full_write_after_a_section_is_a_revision(engine, plans):
    """A proposal whose first counted generation was a section regeneration has started: a full write after it is a
    revision, so the month's proposals are not asked."""
    proposal_id = _proposal(engine)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    _generate(engine, ACME, 2)
    assert _usage(engine).proposals.used == 3
    _check(engine, proposal_id)
    _write(engine, proposal_id)
    assert _usage(engine).proposals.used == 3
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=1, in_progress=0, limit=3)


def test_a_queued_write_after_a_section_holds_a_revision(engine, plans):
    proposal_id = _proposal(engine)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    with Session(engine) as session:
        write_jobs.enqueue(session, proposal_id, "write_proposal", {})
    assert _usage(engine).proposals == generation_usage.Meter(used=1, in_progress=0, limit=3)
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=0, in_progress=1, limit=3)


def test_an_imported_proposal_regenerated_counts_as_a_proposal_and_is_refused_at_three(api, engine, plans,
                                                                                      monkeypatch):
    """The walk the final review found: Free at 3/3 proposals, an imported proposal (a writer run, no ledger row)
    regenerated section by section. The first section is a proposal, so it is refused."""
    import app.api.routes.agents as routes

    _generate(engine, ACME, 3)
    imported = _proposal(engine)
    _run(engine, imported)  # what POST /proposals/import saves: a completed writer run and no ledger row

    def regenerate(*args, **kwargs):
        raise AssertionError("the regeneration must not run")

    monkeypatch.setattr(routes, "regenerate_proposal_section", regenerate)
    response = _regenerate(api, imported)
    assert response.status_code == 402, response.text
    assert response.json()["detail"]["limit_kind"] == "proposals_per_month"


def test_sections_alone_start_one_proposal_then_three_revisions(engine, plans):
    proposal_id = _proposal(engine)
    for _ in range(4):
        _check(engine, proposal_id, generation_usage.SECTION_KIND)
        _write(engine, proposal_id, generation_usage.KIND_SECTION)
    assert _usage(engine).proposals.used == 1
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=3, in_progress=0, limit=3)
    for kind in (generation_usage.SECTION_KIND, "write_proposal"):
        with pytest.raises(GenerationLimitReached) as refused:
            _check(engine, proposal_id, kind)
        assert refused.value.detail()["limit_kind"] == "revisions_per_proposal"


def test_writes_alone_start_one_proposal_then_three_revisions(engine, plans):
    proposal_id = _proposal(engine)
    for _ in range(4):
        _check(engine, proposal_id)
        _write(engine, proposal_id)
    assert _revisions(engine, proposal_id).reached
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, proposal_id)
    assert refused.value.detail()["limit_kind"] == "revisions_per_proposal"


def test_sections_never_let_an_organization_past_three_proposals(engine, plans):
    for _ in range(3):
        proposal_id = _proposal(engine)
        _check(engine, proposal_id, generation_usage.SECTION_KIND)
        _write(engine, proposal_id, generation_usage.KIND_SECTION)
    assert _usage(engine).proposals.used == 3
    fourth = _proposal(engine)
    for kind in (generation_usage.SECTION_KIND, "write_proposal"):
        with pytest.raises(GenerationLimitReached) as refused:
            _check(engine, fourth, kind)
        assert refused.value.detail()["limit_kind"] == "proposals_per_month"


def test_a_proposal_counts_in_the_month_of_its_first_row_of_either_kind(engine, plans):
    proposal_id = _proposal(engine)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    last_month = generation_usage.month_bounds()[0] - timedelta(days=2)
    with Session(engine) as session:
        row = session.exec(select(GenerationUsage)).one()
        row.created_at = last_month
        session.add(row)
        session.commit()
    _write(engine, proposal_id)
    assert _usage(engine).proposals.used == 0
    assert _usage(engine, now=last_month).proposals.used == 1


def test_a_plan_keyed_none_with_no_limits_is_still_refused(engine, plans):
    """plan_required is decided before "this plan sets no limits" (final review P3)."""
    plans[ACME] = make_plan("none", "No plan")
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine))
    assert refused.value.detail()["code"] == "plan_required"


@pytest.mark.parametrize("plan", [NONE, NONE_0018], ids=["none", "none-0018"])
@pytest.mark.parametrize("kind", ["write_proposal", "write_from_input", generation_usage.SECTION_KIND])
def test_no_plan_refuses_every_generation_of_an_existing_proposal(engine, plans, plan, kind):
    """A proposal written while subscribed: on `none` a rewrite and a section regeneration are refused as
    plan_required too, whatever the plan says of revisions."""
    (proposal_id,) = _generate(engine)
    plans[ACME] = plan
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, proposal_id, kind)
    detail = refused.value.detail()
    assert (detail["code"], detail["limit_kind"], detail["limit"]) == ("plan_required", "proposals_per_month", 0)
    assert detail["message"] == "This organization has no plan that includes proposals. Choose a plan to write one."


@pytest.mark.parametrize("plan", [NONE, NONE_0018], ids=["none", "none-0018"])
def test_no_plan_refuses_a_section_regeneration_through_the_api(api, engine, plans, monkeypatch, plan):
    import app.api.routes.agents as routes

    (proposal_id,) = _generate(engine)
    plans[ACME] = plan

    def regenerate(*args, **kwargs):
        raise AssertionError("the regeneration must not run")

    monkeypatch.setattr(routes, "regenerate_proposal_section", regenerate)
    response = _regenerate(api, proposal_id)
    assert response.status_code == 402, response.text
    assert (response.json()["detail"]["code"], response.json()["detail"]["limit_kind"]) == (
        "plan_required", "proposals_per_month")


def test_no_plan_refuses_a_section_of_a_proposal_never_written(engine, plans):
    plans[ACME] = NONE
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine), generation_usage.SECTION_KIND)
    assert refused.value.detail()["code"] == "plan_required"


@pytest.mark.parametrize("plan", [NONE, NONE_0018], ids=["none", "none-0018"])
def test_usage_route_on_no_plan_says_plan_required(api, engine, plans, plan):
    from app.core import auth
    from app.main import app

    plans[ACME] = plan
    app.dependency_overrides[auth.require_caller] = lambda: _as(ACME)
    try:
        body = api.get("/api/v1/usage").json()
    finally:
        app.dependency_overrides.pop(auth.require_caller, None)
    assert (body["plan"], body["plan_required"], body["proposals"]["reached"]) == ("none", True, True)


def _written(api, proposal_id: UUID) -> bool:
    response = api.get(f"/api/v1/proposals/{proposal_id}/usage")
    assert response.status_code == 200, response.text
    return response.json()["written"]


def test_written_without_rows_is_false_and_the_next_write_is_a_proposal(api, engine, plans):
    _generate(engine, ACME, 3)
    proposal_id = _proposal(engine)
    assert _written(api, proposal_id) is False
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, proposal_id)
    assert refused.value.detail()["limit_kind"] == "proposals_per_month"


def test_written_with_a_write_row_is_true_and_the_next_write_is_a_revision(api, engine, plans):
    made = _generate(engine, ACME, 3)
    assert _written(api, made[0]) is True
    _check(engine, made[0])  # a revision: the month's proposals are not asked


def test_written_with_only_section_rows_is_true(api, engine, plans):
    """Any ledger row means the proposal has started, so its next generation is a revision (final review P1)."""
    proposal_id = _proposal(engine)
    _write(engine, proposal_id, generation_usage.KIND_SECTION)
    assert _written(api, proposal_id) is True


def test_written_after_a_first_draft_and_a_failed_rewrite_is_true(api, engine, plans):
    (proposal_id,) = _generate(engine)
    assert generation_usage.record(engine, _run(engine, proposal_id, "failed")) is False
    assert _written(api, proposal_id) is True


def test_written_is_what_the_check_asks(engine, plans, monkeypatch):
    """One definition: the check decides "revision or new proposal" through generation_usage.is_written."""
    proposal_id = _generate(engine, ACME, 3)[0]
    monkeypatch.setattr(generation_usage, "is_written", lambda session, proposal_id: False)
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, proposal_id)
    assert refused.value.detail()["limit_kind"] == "proposals_per_month"


# --- final review P2: a synchronous generation holds its place while it runs -------------------------------------------

def _reservations(engine) -> list[WriteJob]:
    with Session(engine) as session:
        return list(session.exec(select(WriteJob).where(WriteJob.status == write_jobs.RESERVED)))


def _sync_writer(monkeypatch, during=None, status: str = "completed"):
    """The synchronous routes' writer (write-proposal, write-from-input) and section regeneration, replaced by one
    that calls ``during(proposal_id)`` while it runs."""
    import app.api.routes.agents as routes

    def writer(session, proposal_id, request, **kwargs):
        if during is not None:
            during(proposal_id)
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(routes, "run_proposal_writer", writer)
    monkeypatch.setattr(routes, "regenerate_proposal_section", writer)


@pytest.mark.parametrize("path, body", [("write-proposal", None), ("write-from-input", {"input_text": "Notes."}),
                                        ("draft/regenerate-section", {"section_key": "pricing"})])
def test_a_running_synchronous_generation_holds_a_proposal(api, engine, plans, monkeypatch, path, body):
    _generate(engine, ACME, 2)
    other = _proposal(engine)
    seen = {}

    def during(proposal_id):
        seen["usage"] = _usage(engine).proposals
        seen["reserved"] = [(job.proposal_id, job.kind) for job in _reservations(engine)]
        with pytest.raises(GenerationLimitReached) as refused:
            _check(engine, other)
        seen["detail"] = refused.value.detail()

    _sync_writer(monkeypatch, during)
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/{path}", json=body)
    assert response.status_code == 200, response.text
    assert seen["usage"] == generation_usage.Meter(used=2, in_progress=1, limit=3)
    kind = generation_usage.SECTION_KIND if path.startswith("draft") else path.replace("-", "_")
    assert seen["reserved"] == [(proposal_id, kind)]
    assert (seen["detail"]["limit_kind"], seen["detail"]["used"], seen["detail"]["in_progress"]) == (
        "proposals_per_month", 2, 1)
    assert _reservations(engine) == []  # released once recorded
    assert _usage(engine).proposals == generation_usage.Meter(used=3, in_progress=0, limit=3)


def test_a_running_section_regeneration_holds_a_revision(api, engine, plans, monkeypatch):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    _write(engine, proposal_id)
    seen = {}

    def during(_):
        seen["revisions"] = _revisions(engine, proposal_id)
        seen["usage"] = _usage(engine).proposals
        with pytest.raises(GenerationLimitReached) as refused:
            _check(engine, proposal_id, generation_usage.SECTION_KIND)
        seen["limit_kind"] = refused.value.detail()["limit_kind"]

    _sync_writer(monkeypatch, during)
    assert _regenerate(api, proposal_id).status_code == 200
    assert seen == {"revisions": generation_usage.Meter(used=2, in_progress=1, limit=3),
                    "usage": generation_usage.Meter(used=1, in_progress=0, limit=3),
                    "limit_kind": "revisions_per_proposal"}
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=3, in_progress=0, limit=3)
    assert _reservations(engine) == []


@pytest.mark.parametrize("status", ["failed", "raises"])
def test_a_synchronous_generation_that_fails_frees_its_place(api, engine, plans, monkeypatch, status):
    import app.api.routes.agents as routes

    if status == "raises":
        def broken(*args, **kwargs):
            raise RuntimeError("model unavailable")

        monkeypatch.setattr(routes, "run_proposal_writer", broken)
    else:
        _sync_writer(monkeypatch, status="failed")
    _generate(engine, ACME, 2)
    proposal_id = _proposal(engine)
    api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal")
    assert _reservations(engine) == []
    assert _usage(engine).proposals == generation_usage.Meter(used=2, in_progress=0, limit=3)


def test_a_refused_or_unlimited_synchronous_generation_reserves_nothing(api, engine, plans, monkeypatch):
    seen = []
    _sync_writer(monkeypatch, lambda _: seen.append(_reservations(engine)))
    _generate(engine, ACME, 3)
    assert api.post(f"/api/v1/proposals/{_proposal(engine)}/agents/write-proposal").status_code == 402
    assert _reservations(engine) == []
    plans[ACME] = make_plan("founders")  # no limits: no lock, no reservation
    assert api.post(f"/api/v1/proposals/{_proposal(engine)}/agents/write-proposal").status_code == 200
    assert seen == [[]]


def _reserve(engine, proposal_id: UUID, age: timedelta = timedelta(0)) -> UUID:
    with Session(engine) as session:
        job_id = write_jobs.reserve(session, proposal_id, "write_proposal")
        job = session.get(WriteJob, job_id)
        job.created_at = job.created_at - age
        session.add(job)
        session.commit()
        return job_id


def test_a_stale_reservation_expires_and_a_start_drops_only_stale_ones(engine, plans):
    """A reservation whose request died with its process stops counting after write_jobs.RESERVATION_TTL, and the
    next start of a backend deletes it (write_jobs.recover_at_startup). A live one, perhaps another process's still
    serving (an overlapping deploy), is left to its own request or to expire."""
    stale = _reserve(engine, _proposal(engine), age=write_jobs.RESERVATION_TTL + timedelta(minutes=1))
    assert _usage(engine).proposals.in_progress == 0
    live = _reserve(engine, _proposal(engine))
    assert _usage(engine).proposals.in_progress == 1
    write_jobs.recover_at_startup(engine)
    assert [job.id for job in _reservations(engine)] == [live]
    assert stale != live
    assert _usage(engine).proposals.in_progress == 1


def test_a_reservation_is_not_a_write_job(api, engine, plans):
    """It is never claimed, never takes a pipeline slot, never listed, and never blocks a queued write."""
    proposal_id = _proposal(engine)
    _reserve(engine, proposal_id)
    assert write_jobs.claim_next(engine, 1) is None
    assert api.get(f"/api/v1/proposals/{proposal_id}/agents/write-jobs").json() == []
    with Session(engine) as session:
        assert not write_jobs.job_active(session, proposal_id)
        queued = write_jobs.enqueue(session, _proposal(engine), "write_proposal", {})
    assert write_jobs.claim_next(engine, 1) == queued.id


@pytest.fixture
def blocking_writer(monkeypatch):
    """A writer that runs until ``release`` is set (at most 60 s)."""
    from threading import Event

    gate = {"release": Event()}

    def during(_):
        gate["release"].wait(60)

    _sync_writer(monkeypatch, during)
    return gate


def _run_concurrently(api, gate, count: int, call) -> list[int]:
    """``count`` requests at once (a barrier), each from a thread, client and connection of its own: ``call(client,
    index)``. A generation that passes blocks in the writer until every other request has answered, so a second one
    can only be refused by counting the first while it runs. Returns the status codes, sorted."""
    from concurrent.futures import FIRST_COMPLETED, wait

    barrier = Barrier(count)

    def ask(index):
        barrier.wait()
        return call(TestClient(api.app), index).status_code

    with ThreadPoolExecutor(count) as pool:
        futures = [pool.submit(ask, index) for index in range(count)]
        pending = set(futures)
        while len(pending) > 1:
            done, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            if not done:
                break  # every request is in the writer: nothing refused them
        gate["release"].set()
        return sorted(future.result() for future in futures)


@pytest.mark.skipif(not POSTGRES_URL, reason="requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_concurrent_synchronous_writes_for_the_last_proposal_run_one(api, engine, plans, blocking_writer):
    _generate(engine, ACME, 2)
    proposals = [_proposal(engine) for _ in range(6)]
    answers = _run_concurrently(api, blocking_writer, len(proposals), lambda client, index: client.post(
        f"/api/v1/proposals/{proposals[index]}/agents/write-proposal"))
    assert answers == [200] + [402] * 5
    assert _usage(engine).proposals == generation_usage.Meter(used=3, in_progress=0, limit=3)
    assert _reservations(engine) == []


@pytest.mark.skipif(not POSTGRES_URL, reason="requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_concurrent_section_regenerations_for_the_last_revision_run_one(api, engine, plans, blocking_writer):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    _write(engine, proposal_id)
    answers = _run_concurrently(api, blocking_writer, 6, lambda client, index: _regenerate(client, proposal_id))
    assert answers == [200] + [402] * 5
    assert _revisions(engine, proposal_id) == generation_usage.Meter(used=3, in_progress=0, limit=3)
    assert _reservations(engine) == []


@pytest.fixture
def record_before_in_progress_is_read(engine):
    """Records a reserved generation (``arm(run, reservation)``) on another connection just before the first
    statement that reads write_job: the moment a generation finishing between the reads of used and in_progress
    would land if in_progress were read second. Read first, the race can only over-count."""
    from sqlalchemy import event

    pending = []

    def before(conn, cursor, statement, parameters, context, executemany):
        if pending and "write_job" in statement and statement.lstrip().upper().startswith("SELECT"):
            run, reservation = pending.pop()
            assert generation_usage.record(engine, run, reservation=reservation)

    event.listen(engine, "before_cursor_execute", before)
    yield lambda run, reservation: pending.append((run, reservation))
    event.remove(engine, "before_cursor_execute", before)


def test_a_generation_recorded_while_the_month_is_read_is_counted(engine, plans, record_before_in_progress_is_read):
    _generate(engine, ACME, 2)
    proposal_id = _proposal(engine)
    reservation = _reserve(engine, proposal_id)
    record_before_in_progress_is_read(_run(engine, proposal_id), reservation)
    usage = _usage(engine)
    assert usage.proposals.used + usage.proposals.in_progress == 3
    assert usage.used + usage.in_progress == 3


def test_a_revision_recorded_while_the_proposal_is_read_is_counted(engine, plans, record_before_in_progress_is_read):
    (proposal_id,) = _generate(engine)
    _write(engine, proposal_id)
    reservation = _reserve(engine, proposal_id)
    record_before_in_progress_is_read(_run(engine, proposal_id), reservation)
    meter = _revisions(engine, proposal_id)
    assert meter.used + meter.in_progress == 2


# --- final review P3: the crash window ------------------------------------------------------------------------------

def _running_job(engine, proposal_id: UUID, run: AgentRun, kind: str = "write_proposal") -> UUID:
    with Session(engine) as session:
        job = WriteJob(proposal_id=proposal_id, kind=kind, status="running", agent_run_id=run.id)
        session.add(job)
        session.commit()
        return job.id


def _settle_cut_job(engine, job_id: UUID, how: str) -> None:
    import threading

    if how == "recover":
        write_jobs.recover_interrupted(engine)
    else:
        ended = threading.Thread(target=lambda: None)
        ended.start()
        ended.join()
        write_jobs.reap_dead(engine, {job_id: ended})


@pytest.mark.parametrize("how", ["recover", "reap"])
def test_settling_a_cut_job_whose_run_completed_records_its_row(engine, plans, how):
    """The writer's run completed but the process stopped before the row was written: recovery and the reaper,
    completing the job, record the generation."""
    proposal_id = _proposal(engine)
    run = _run(engine, proposal_id)
    job_id = _running_job(engine, proposal_id, run)
    _settle_cut_job(engine, job_id, how)
    with Session(engine) as session:
        assert session.get(WriteJob, job_id).status == "completed"
        rows = session.exec(select(GenerationUsage)).all()
    assert [(row.agent_run_id, row.kind, row.written_proposal_id) for row in rows] == [(run.id, "write", proposal_id)]


@pytest.mark.parametrize("how", ["recover", "reap"])
def test_settling_a_cut_job_records_nothing_twice_nor_for_planning_documents(engine, plans, how):
    counted = _proposal(engine)
    run = _run(engine, counted)
    assert generation_usage.record(engine, run)
    planning = _proposal(engine)
    jobs = [_running_job(engine, counted, run),
            _running_job(engine, planning, _run(engine, planning), kind="planning_documents")]
    for job_id in jobs:
        _settle_cut_job(engine, job_id, how)
    assert _kinds(engine) == ["write"]


# --- final review P3: the shapes in OpenAPI --------------------------------------------------------------------------

def _schema(spec: dict, ref_or_schema: dict) -> dict:
    ref = ref_or_schema.get("$ref")
    return spec["components"]["schemas"][ref.rsplit("/", 1)[1]] if ref else ref_or_schema


def test_openapi_carries_the_usage_shapes_and_the_402():
    from app.main import app

    spec = app.openapi()
    usage = _schema(spec, spec["paths"]["/api/v1/usage"]["get"]["responses"]["200"]["content"]["application/json"]
                    ["schema"])
    assert set(usage["properties"]) == {"plan", "plan_name", "plan_required", "payment_required", "resets_at",
                                        "proposals", "revisions_per_proposal", "proposal_generations"}
    assert set(_schema(spec, usage["properties"]["proposals"])["properties"]) == {"used", "in_progress", "limit",
                                                                                 "reached"}
    assert set(_schema(spec, usage["properties"]["proposal_generations"])["properties"]) == {
        "used", "in_progress", "limit", "reached", "resets_at", "plan", "plan_name", "window"}
    proposal = _schema(spec, spec["paths"]["/api/v1/proposals/{proposal_id}/usage"]["get"]["responses"]["200"]
                       ["content"]["application/json"]["schema"])
    assert set(proposal["properties"]) == {"revisions", "written"}
    for path in ("write-proposal", "write-from-input", "draft/regenerate-section"):
        refused = spec["paths"][f"/api/v1/proposals/{{proposal_id}}/agents/{path}"]["post"]["responses"]["402"]
        body = _schema(spec, refused["content"]["application/json"]["schema"])
        detail = _schema(spec, body["properties"]["detail"])
        assert set(detail["properties"]) == {"code", "message", "limit_kind", "used", "in_progress", "limit",
                                             "resets_at", "plan", "plan_name"}


def test_the_402_body_is_what_its_model_documents(engine, plans):
    from app.schemas.usage import GenerationLimitDetail

    _generate(engine, ACME, 3)
    with pytest.raises(GenerationLimitReached) as refused:
        _check(engine, _proposal(engine))
    detail = refused.value.detail()
    assert GenerationLimitDetail.model_validate(detail).model_dump(mode="json") == detail


# --- where the plan comes from -------------------------------------------------------------------------------------

def test_no_plan_with_sign_in_off():
    from app.core import auth

    assert auth.organization_plan(ACME) is None


class _Refusal(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


def _sign_in_on_with_failing_database(monkeypatch, sqlstate):
    from app.core import auth
    from app.core.config import get_settings

    class Broken:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):
            raise ProgrammingError("select", {}, _Refusal(sqlstate))

    monkeypatch.setattr(get_settings(), "supabase_url", "https://project.supabase.test")
    monkeypatch.setattr(auth, "_connect", Broken)
    monkeypatch.setattr(auth, "_plans_missing_logged", False)
    return auth


def test_a_core_schema_without_plans_limits_nothing_and_says_so_once(monkeypatch, caplog):
    auth = _sign_in_on_with_failing_database(monkeypatch, "42883")
    assert auth.organization_plan(ACME) is None
    assert auth.organization_plan(ACME) is None
    assert caplog.text.count("auth.plans_unavailable") == 1


def test_any_other_database_error_is_not_read_as_no_limit(monkeypatch):
    auth = _sign_in_on_with_failing_database(monkeypatch, "42501")
    with pytest.raises(ProgrammingError):
        auth.organization_plan(ACME)


# --- the migration -------------------------------------------------------------------------------------------------

def test_migration_0030_makes_the_table_the_model_describes_and_takes_it_away():
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.pool import StaticPool

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0030_generation_usage.py"
    spec = importlib.util.spec_from_file_location("rev0030", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0030", "0029")

    table = GenerationUsage.__table__
    scratch = create_engine("sqlite://", poolclass=StaticPool)
    with scratch.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        columns = {column["name"]: column["nullable"] for column in inspect(connection).get_columns(table.name)}
        assert columns == {column.name: column.nullable for column in table.columns if column.name != "kind"}  # 0031
        assert {index["name"] for index in inspect(connection).get_indexes(table.name)} == {
            index.name for index in table.indexes} - {"ix_generation_usage_written_proposal_created"}  # 0031
        assert [unique["column_names"] for unique in inspect(connection).get_unique_constraints(table.name)] == [
            ["agent_run_id"]]
        assert inspect(connection).get_foreign_keys(table.name) == []  # a row outlives its proposal and its run
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert not inspect(connection).has_table(table.name)


def test_migration_0031_adds_the_kind_and_takes_it_away():
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.pool import StaticPool

    versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"

    def load(name):
        spec = importlib.util.spec_from_file_location(name, versions / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    first, migration = load("0030_generation_usage"), load("0031_generation_usage_kind")
    assert (migration.revision, migration.down_revision) == ("0031", "0030")
    scratch = create_engine("sqlite://", poolclass=StaticPool)
    with scratch.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            first.upgrade()
        connection.execute(text(
            "INSERT INTO generation_usage (id, organization_id, written_proposal_id, agent_run_id, created_at) "
            "VALUES ('a', 'o', 'p', 'r', '2026-12-01 00:00:00')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        columns = {column["name"]: column["nullable"] for column in inspect(connection).get_columns("generation_usage")}
        assert columns == {column.name: column.nullable for column in GenerationUsage.__table__.columns}
        assert connection.execute(text("SELECT kind FROM generation_usage")).scalars().all() == ["write"]
        indexes = {index["name"]: index["column_names"] for index in inspect(connection).get_indexes("generation_usage")}
        assert indexes == {index.name: [column.name for column in index.columns]
                           for index in GenerationUsage.__table__.indexes}
        assert indexes["ix_generation_usage_written_proposal_created"] == ["written_proposal_id", "created_at"]
        connection.execute(text(
            "INSERT INTO generation_usage (id, organization_id, written_proposal_id, agent_run_id, created_at, kind) "
            "VALUES ('b', 'o', 'p', 's', '2026-12-02 00:00:00', 'section')"))
        with pytest.raises(IntegrityError), connection.begin_nested():  # only 'write' and 'section'
            connection.execute(text(
                "INSERT INTO generation_usage (id, organization_id, written_proposal_id, agent_run_id, created_at, kind) "
                "VALUES ('c', 'o', 'p', 't', '2026-12-02 00:00:00', 'other')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert "kind" not in {column["name"] for column in inspect(connection).get_columns("generation_usage")}
        # The section row is gone: code before 0031 would read it as a full write.
        assert connection.execute(text("SELECT id FROM generation_usage")).scalars().all() == ["a"]
        assert "ix_generation_usage_written_proposal_created" not in {
            index["name"] for index in inspect(connection).get_indexes("generation_usage")}
