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
from sqlalchemy.exc import ProgrammingError
from sqlmodel import Session, SQLModel, select

from app.models import AgentRun, Client, GenerationUsage, Proposal
from app.models.write_job import WriteJob
from app.services import generation_usage, write_jobs
from app.services.generation_usage import GenerationLimitReached

POSTGRES_URL = os.environ.get("PIPELINE_DATABASE_URL")
ACME, GLOBEX = uuid4(), uuid4()
FREE = make_plan(proposal_generations_per_month=5)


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
    """Which plan each organization is on; one that is not listed is on FREE. Set ``plans[None]`` to stand for an
    installation where nothing sets a plan (sign-in off)."""
    table: dict = {}

    def plan(organization_id):
        return None if None in table else table.get(organization_id, FREE)

    monkeypatch.setattr(generation_usage, "_plan", plan)
    return table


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


@pytest.mark.parametrize("status", ["failed", "running"])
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
    assert _usage(engine).used == 0  # recorded, not counted against the month: that is the next task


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

def test_the_fifth_generation_is_queued_and_the_sixth_refused(engine, plans):
    _generate(engine, ACME, 4)
    fifth = _queue(engine)
    assert _usage(engine).in_progress == 1
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    usage = refused.value.usage
    assert (usage.used, usage.in_progress, usage.limit, usage.plan_key) == (4, 1, 5, "free")
    assert usage.resets_at == generation_usage.month_bounds()[1]
    with Session(engine) as session:
        assert [job.id for job in session.exec(select(WriteJob))] == [fifth]  # the refused one left no job


def test_the_refusal_says_how_many_and_when_it_starts_again(engine, plans):
    _generate(engine, ACME, 5)
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    detail = refused.value.detail()
    resets = generation_usage.month_bounds()[1]
    assert detail == {
        "code": "generation_limit_reached",
        "message": (f"This organization has used all 5 proposal generations the Free plan allows this month. "
                    f"The count starts again on {resets.day} {resets:%B %Y}."),
        "used": 5, "in_progress": 0, "limit": 5, "plan": "free", "plan_name": "Free",
        "resets_at": resets.isoformat().replace("+00:00", "Z"),
    }


def test_a_queued_write_that_fails_frees_its_place(engine, plans):
    _generate(engine, ACME, 4)
    fifth = _queue(engine)
    with pytest.raises(GenerationLimitReached):
        _queue(engine)
    _settle(engine, fifth, "failed")
    _queue(engine)


def test_a_job_whose_run_is_already_counted_is_not_counted_twice(engine, plans):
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


def test_a_plan_with_a_higher_limit_uses_its_own(engine, plans):
    plans[ACME] = make_plan("premium", proposal_generations_per_month=7)
    _generate(engine, ACME, 6)
    _queue(engine)
    with pytest.raises(GenerationLimitReached) as refused:
        _queue(engine)
    assert (refused.value.usage.limit, refused.value.usage.plan_name) == (7, "Premium")


def test_a_plan_without_the_limit_is_not_limited(engine, plans):
    plans[ACME] = make_plan("premium")
    _generate(engine, ACME, 12)
    _queue(engine)
    assert _usage(engine).limit is None and not _usage(engine).reached


def test_one_organization_at_its_limit_does_not_stop_another(engine, plans):
    _generate(engine, ACME, 5)
    _queue(engine, GLOBEX)
    with pytest.raises(GenerationLimitReached):
        _queue(engine, ACME)


def test_nothing_is_limited_where_nothing_sets_a_plan(engine, plans):
    """Sign-in off: app.core.auth.organization_plan answers None."""
    plans[None] = True
    _generate(engine, ACME, 9)
    _queue(engine)
    _queue(engine, None)


def test_a_proposal_of_no_organization_is_never_refused(engine, plans):
    _generate(engine, ACME, 5)
    _queue(engine, None)


def test_planning_documents_are_not_refused_at_the_limit(engine, plans):
    _generate(engine, ACME, 5)
    _queue(engine, kind="planning_documents")
    assert _usage(engine).in_progress == 0


def test_a_member_cannot_get_past_the_limit_with_a_private_draft(engine, plans):
    from app.core import tenancy

    ada = uuid4()
    _generate(engine, ACME, 5)
    proposal_id = _proposal(engine, ACME, member=ada)
    with Session(engine) as session, pytest.raises(GenerationLimitReached):
        tenancy.scope(session, ACME, ada, private_only=True)
        write_jobs.enqueue(session, proposal_id, "write_from_input", {})


@pytest.mark.skipif(not POSTGRES_URL, reason="two requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_two_requests_for_the_last_generation_queue_one(engine, plans):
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

def test_a_queued_write_at_the_limit_is_a_402_with_the_numbers(api, engine, plans):
    _generate(engine, ACME, 5)
    proposal_id = _proposal(engine)
    response = api.post(f"/api/v1/proposals/{proposal_id}/agents/write-from-input?background=true",
                        json={"input_text": "Notes."})
    assert response.status_code == 402, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["used"], detail["limit"], detail["plan"]) == ("generation_limit_reached", 5, 5, "free")
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).all() == []


@pytest.mark.parametrize("path, body", [("write-from-input", {"input_text": "Notes."}), ("write-proposal", None)])
def test_a_synchronous_write_at_the_limit_is_a_402_and_runs_nothing(api, engine, plans, monkeypatch, path, body):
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


def test_a_synchronous_write_under_the_limit_runs_and_is_counted(api, engine, plans, monkeypatch):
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
    body = api.get("/api/v1/usage").json()["proposal_generations"]
    assert (body["used"], body["in_progress"], body["limit"], body["reached"]) == (0, 0, None, False)
    assert body["resets_at"].endswith("Z")


def test_usage_for_a_signed_in_caller(api, engine, plans, monkeypatch):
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
    assert body == {"proposal_generations": {
        "used": 4, "in_progress": 1, "limit": 5, "plan": "free", "plan_name": "Free", "reached": True,
        "resets_at": generation_usage.month_bounds()[1].isoformat().replace("+00:00", "Z"),
    }}


# --- Sales-Funnel-Hub ----------------------------------------------------------------------------------------------

def test_a_handoff_at_the_limit_is_refused_and_makes_nothing(api, engine, plans, monkeypatch, caplog):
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


def test_a_handoff_under_the_limit_holds_a_place(api, engine, plans, monkeypatch):
    from app.core.config import get_settings
    from tests import test_sales_funnel as hub

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", hub.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", hub.ORGANIZATION_ID)
    _generate(engine, hub.ORGANIZATION_ID, 4)
    assert hub.receive(api, hub.brief()).status_code == 202
    assert _usage(engine, hub.ORGANIZATION_ID).in_progress == 1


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
            index.name for index in table.indexes}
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
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert "kind" not in {column["name"] for column in inspect(connection).get_columns("generation_usage")}
