"""The write queue across accounts: the pipeline cap holds for everyone together and each account (the member who
queued the job) has one write running at a time.

The whole file runs on SQLite, and on Postgres when PIPELINE_DATABASE_URL is set (each test in a schema of its own),
which is where two claims can really race.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, SQLModel, select

from app.models import AgentRun, Client, Proposal
from app.models.write_job import WriteJob
from app.services import write_jobs

POSTGRES_URL = os.environ.get("PIPELINE_DATABASE_URL")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import app.core.db as db

    if POSTGRES_URL:
        schema = f"accounts_{uuid.uuid4().hex[:8]}"
        admin = db.make_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        item = db.make_engine(POSTGRES_URL, connect_args={"options": f"-csearch_path={schema}"}, pool_size=20)
    else:
        item = db.make_engine(f"sqlite:///{tmp_path / 'accounts.db'}", connect_args={"timeout": 30})
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    yield item
    item.dispose()
    if POSTGRES_URL:
        with admin.connect() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


ORGANIZATION = uuid4()  # one organization throughout: the accounts are its members


def _proposal(engine, title: str, organization: UUID | None = ORGANIZATION) -> UUID:
    with Session(engine) as session:
        client = Client(company_name=title, organization_id=organization)
        session.add(client)
        session.commit()
        item = Proposal(client_id=client.id, title=title, organization_id=organization)
        session.add(item)
        session.commit()
        return item.id


def _as_member(session: Session, member: UUID | None) -> Session:
    """The session as a signed-in member's request has it (app.core.db.get_session)."""
    if member is not None:
        from app.core import tenancy

        tenancy.scope(session, ORGANIZATION, member)
    return session


def _queue(engine, member: UUID | None, title: str = "Proposal") -> UUID:
    """A new proposal and a write for it, queued by ``member`` (None: by no member)."""
    proposal_id = _proposal(engine, title, ORGANIZATION if member else None)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(_as_member(session, member), proposal_id, "write_proposal", {}).id
    time.sleep(0.01)  # distinct created_at, so the oldest-first order is observable
    return job_id


def _finish(engine, job_id: UUID) -> None:
    write_jobs._finish(engine, job_id, "completed", error=None)


def _wait(condition, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


class Watch:
    """A writer that takes ``seconds`` and records, per member and overall, how many were writing at once."""

    def __init__(self, seconds: float, member_of: dict[UUID, UUID]) -> None:
        self.seconds, self.member_of, self.lock = seconds, member_of, threading.Lock()
        self.active: Counter = Counter()
        self.peak: Counter = Counter()
        self.events: list[tuple[str, UUID]] = []  # (start | end, member)

    def __call__(self, session, proposal_id, kind, payload, **kwargs):
        member = self.member_of[proposal_id]
        with self.lock:
            self.events.append(("start", member))
            for key in (member, "all"):
                self.active[key] += 1
                self.peak[key] = max(self.peak[key], self.active[key])
        time.sleep(self.seconds)
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="completed")
        session.add(run)
        session.commit()
        session.refresh(run)
        with self.lock:
            self.events.append(("end", member))
            for key in (member, "all"):
                self.active[key] -= 1
        return run


def _statuses(engine) -> Counter:
    with Session(engine) as session:
        return Counter(job.status for job in session.exec(select(WriteJob)))


# --- the claim rule, step by step ---------------------------------------------------------------------------------

def test_the_job_records_the_member_who_queued_it(engine):
    ana = uuid4()
    with Session(engine) as session:
        assert session.get(WriteJob, _queue(engine, ana)).membership_id == ana
        assert session.get(WriteJob, _queue(engine, None)).membership_id is None


def test_a_members_second_job_waits_while_another_members_job_is_claimed_past_it(engine):
    ana, ben = uuid4(), uuid4()
    ana_first, ana_second, ben_first = _queue(engine, ana), _queue(engine, ana), _queue(engine, ben)

    assert write_jobs.claim_next(engine, 3) == ana_first
    assert write_jobs.claim_next(engine, 3) == ben_first  # past Ana's older second job
    assert write_jobs.claim_next(engine, 3) is None  # a free slot, but both members are busy
    _finish(engine, ben_first)
    assert write_jobs.claim_next(engine, 3) is None  # Ben finishing does not release Ana
    _finish(engine, ana_first)
    assert write_jobs.claim_next(engine, 3) == ana_second


def test_two_members_of_one_organization_run_together(engine):
    """The account is the member, not the organization: colleagues do not wait on each other."""
    first, second = _queue(engine, uuid4()), _queue(engine, uuid4())
    assert [write_jobs.claim_next(engine, 2) for _ in range(3)] == [first, second, None]


def test_the_cap_still_holds_when_every_queued_job_is_another_members(engine):
    jobs = [_queue(engine, uuid4()) for _ in range(3)]
    assert [write_jobs.claim_next(engine, 2) for _ in range(3)] == [jobs[0], jobs[1], None]
    _finish(engine, jobs[0])
    assert write_jobs.claim_next(engine, 2) == jobs[2]


def test_a_failed_job_releases_its_member(engine):
    ana = uuid4()
    first, second = _queue(engine, ana), _queue(engine, ana)
    assert write_jobs.claim_next(engine, 2) == first and write_jobs.claim_next(engine, 2) is None
    write_jobs._finish(engine, first, "failed", error="boom")
    assert write_jobs.claim_next(engine, 2) == second


def test_jobs_queued_by_no_member_are_limited_by_the_cap_alone(engine):
    """Sign-in off, an organization's machine key or a Sales-Funnel-Hub handoff: no member, so no account."""
    first, second = _queue(engine, None), _queue(engine, None)
    assert [write_jobs.claim_next(engine, 2) for _ in range(3)] == [first, second, None]


def test_one_member_with_a_backlog_does_not_hold_the_others_back(engine):
    """Ana queues three before Ben and Cy queue one each: with two slots the others never wait on Ana's backlog, and
    Ana's jobs still run in the order they were queued."""
    ana, ben, cy = uuid4(), uuid4(), uuid4()
    a1, a2, a3 = (_queue(engine, ana) for _ in range(3))
    b1, c1 = _queue(engine, ben), _queue(engine, cy)

    assert [write_jobs.claim_next(engine, 2) for _ in range(3)] == [a1, b1, None]
    _finish(engine, b1)
    assert write_jobs.claim_next(engine, 2) == c1
    _finish(engine, a1)
    assert write_jobs.claim_next(engine, 2) == a2
    _finish(engine, a2)
    assert write_jobs.claim_next(engine, 2) == a3


# --- several members at once, through the API and the worker ------------------------------------------------------

@pytest.fixture
def api(engine):
    """The API with each request's session held to the member named in X-Member, as sign-in holds it."""
    from app.api.deps import get_session
    from app.main import app

    def session(request: Request):
        with Session(engine) as item:
            yield _as_member(item, UUID(request.headers["X-Member"]))

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


@pytest.mark.parametrize(("cap", "peak"), [(2, 2), (5, 4)], ids=["cap-binds", "members-bind"])
def test_submissions_from_several_members_at_once(api, engine, monkeypatch, cap, peak):
    """Four members of one organization submit at the same moment, Ana twice (two proposals): five jobs. With cap 2
    never more than two writes run. With cap 5 there is a slot for every job, and still only four run, one per member.
    Either way no member has two running, Ana's second starts only after her first has ended, and all five complete."""
    from app.core.config import get_settings

    ana, others = uuid4(), [uuid4() for _ in range(3)]
    member_of = {_proposal(engine, f"Proposal {n}"): member for n, member in enumerate((ana, ana, *others))}
    watch = Watch(0.3, member_of)
    monkeypatch.setattr(write_jobs, "run_write", watch)
    monkeypatch.setattr(get_settings(), "pipeline_concurrency", cap)
    together = threading.Barrier(len(member_of))

    def submit(item):
        proposal_id, member = item
        together.wait(10)
        return api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal?background=true", json={},
                        headers={"X-Member": str(member)})

    stop = threading.Event()
    worker = threading.Thread(target=write_jobs.run_write_worker, args=(engine, stop),
                              kwargs={"poll_seconds": 0.02}, daemon=True)
    try:
        with ThreadPoolExecutor(len(member_of)) as pool:
            answers = list(pool.map(submit, member_of.items()))
        assert [answer.status_code for answer in answers] == [202] * 5, [answer.text for answer in answers]
        assert _statuses(engine) == Counter(queued=5)
        with Session(engine) as session:
            assert {job.proposal_id: job.membership_id for job in session.exec(select(WriteJob))} == member_of
        worker.start()  # all five are waiting when the worker first looks
        _wait(lambda: _statuses(engine) == Counter(completed=5))
    finally:
        stop.set()
        if worker.is_alive():
            worker.join(timeout=10)

    assert watch.peak["all"] == peak
    assert all(watch.peak[member] == 1 for member in (ana, *others))
    assert [kind for kind, member in watch.events if member == ana] == ["start", "end", "start", "end"]


def test_a_second_request_for_the_same_proposal_is_still_refused(api, engine):
    proposal_id = _proposal(engine, "Acme")
    url = f"/api/v1/proposals/{proposal_id}/agents/write-proposal?background=true"
    assert api.post(url, json={}, headers={"X-Member": str(uuid4())}).status_code == 202
    assert api.post(url, json={}, headers={"X-Member": str(uuid4())}).status_code == 409


def test_racing_claimers_never_pass_the_cap_or_double_a_member(engine):
    """Eight claimers at once (as several worker processes would be), 6 members with 4 jobs each, cap 3. Each
    member's four are queued one after another, so oldest-first alone would run them together. After every claim the
    table itself is read: at most 3 running, at most one per member."""
    cap, members = 3, [uuid4() for _ in range(6)]
    for member in members:
        for _ in range(4):
            _queue(engine, member)
    total, breaches, claimed, lock = 24, [], [], threading.Lock()

    def check() -> None:
        with Session(engine) as session:
            running = [job.membership_id for job in
                       session.exec(select(WriteJob).where(WriteJob.status == "running"))]
        if len(running) > cap or max(Counter(running).values(), default=0) > 1:
            breaches.append(running)

    def claimer() -> None:
        while len(claimed) < total and not breaches:
            job_id = write_jobs.claim_next(engine, cap)
            if job_id is None:
                time.sleep(0.002)
                continue
            with lock:
                claimed.append(job_id)
            check()
            time.sleep(0.01)  # the write
            _finish(engine, job_id)

    threads = [threading.Thread(target=claimer, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not breaches, breaches[:3]
    assert len(claimed) == len(set(claimed)) == total
    assert _statuses(engine) == Counter(completed=total)


def test_migration_0029_adds_the_member_and_takes_it_away():
    import importlib.util
    from pathlib import Path

    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.pool import StaticPool

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0029_write_job_membership.py"
    spec = importlib.util.spec_from_file_location("rev0029", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("0029", "0028")

    scratch = create_engine("sqlite://", poolclass=StaticPool)
    with scratch.begin() as connection:
        connection.execute(text("CREATE TABLE write_job (id CHAR(32) PRIMARY KEY, status VARCHAR)"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        assert "membership_id" in {column["name"] for column in inspect(connection).get_columns("write_job")}
        assert "ix_write_job_membership_id" in {index["name"] for index in inspect(connection).get_indexes("write_job")}
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        assert "membership_id" not in {column["name"] for column in inspect(connection).get_columns("write_job")}
