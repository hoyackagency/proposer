"""One running generation per workspace and Founder priority in the write queue (phase 3, plan 08: D-20, BILL-10,
BILL-11, ACC-13).

A job carries its plan's queue terms (alembic 0037, stamped at enqueue): ``priority`` (Founder 1, every other plan 0) and
``org_concurrency`` (one on Sales Rep and Founder). The claim takes the highest priority first, then the oldest, then
the lowest id, and skips a job whose workspace already has ``org_concurrency`` generations running: a running job or a
synchronous generation's reservation. A synchronous write for a busy workspace is refused with 409
``generation_in_progress``; a background write is queued, never refused for that.

The file runs on SQLite, and on Postgres when PIPELINE_DATABASE_URL is set (a schema of its own per test, the fixtures
of tests/test_generation_usage.py), which is where two claims can really race.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from northstar_auth.testing import make_plan
from sqlmodel import Session, select

from app.models import AgentRun, Client, Proposal
from app.models.write_job import RESERVATION_TTL, WriteJob
from app.services import generation_usage, write_jobs
from tests.test_generation_usage import (  # noqa: F401  (fixtures: api, engine, plans, blocking_writer)
    ACME, GLOBEX, POSTGRES_URL, _proposal, _regenerate, _reservations, _run_concurrently, _sync_writer, api,
    blocking_writer, engine, plans)

STARTER = make_plan("starter", "Sales Rep", proposal_generations_per_month=50, concurrent_generations=1)
FOUNDER = make_plan("founder", "Founder", proposal_generations_per_day=50, concurrent_generations=1, queue_priority=1)
LEGACY = make_plan("founders", "Founders", proposal_generations_per_month=50)  # no queue keys
CAP = 10  # the pipeline cap: high enough that only the workspace rule and the order are observed

SYNC = "/api/v1/proposals/{}/agents/write-proposal"


@pytest.fixture(autouse=True)
def _organization_plans():
    """Overrides tests/conftest.py's fake of the same name: the tests set plans through ``plans``."""


def _queue(engine, organization: UUID | None = ACME, kind: str = "write_proposal") -> UUID:
    """A new proposal of the workspace and a background write for it, stamped from the workspace's plan."""
    proposal_id = _proposal(engine, organization)
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal_id, kind, {}).id
    time.sleep(0.01)  # distinct created_at, so the oldest-first order is observable
    return job_id


def _status(engine, job_id: UUID) -> str:
    with Session(engine) as session:
        return session.get(WriteJob, job_id).status


def _settle(engine, job_id: UUID, how: str = "completed") -> None:
    write_jobs._finish(engine, job_id, how, error=None if how == "completed" else "boom")


def _claims(engine, count: int) -> list[UUID | None]:
    return [write_jobs.claim_next(engine, CAP) for _ in range(count)]


def _hold(engine, organization: UUID, *, status: str, kind: str = "write_proposal", age: timedelta = timedelta(0),
          org_concurrency: int | None = 1) -> UUID:
    """A job or reservation row of the workspace as it is while a generation runs."""
    proposal_id = _proposal(engine, organization)
    with Session(engine) as session:
        job = WriteJob(proposal_id=proposal_id, kind=kind, status=status, org_concurrency=org_concurrency,
                       created_at=datetime.now(timezone.utc) - age)
        session.add(job)
        session.commit()
        return job.id


# --- BILL-11: Founder jobs go first ---------------------------------------------------------------------------------

def test_a_founder_job_is_claimed_before_an_older_sales_rep_job(engine, plans):
    plans[ACME], plans[GLOBEX] = STARTER, FOUNDER
    sales_rep = _queue(engine, ACME)
    founder = _queue(engine, GLOBEX)

    assert _claims(engine, 3) == [founder, sales_rep, None]


def test_with_no_founder_job_waiting_the_queue_is_oldest_first(engine, plans):
    plans[ACME], plans[GLOBEX] = STARTER, LEGACY
    first, second, third = _queue(engine, ACME), _queue(engine, GLOBEX), _queue(engine, uuid4())

    assert _claims(engine, 4) == [first, second, third, None]


def test_with_only_founder_jobs_they_run_in_arrival_order(engine, plans):
    plans["default"] = FOUNDER
    jobs = [_queue(engine, uuid4()) for _ in range(3)]

    assert _claims(engine, 3) == jobs


def test_two_waiting_jobs_of_the_same_priority_are_claimed_in_arrival_order_then_by_id(engine, plans):
    plans["default"] = FOUNDER
    earlier, later = _queue(engine, uuid4()), _queue(engine, uuid4())
    with Session(engine) as session:  # a tie in created_at falls to the lower id
        stamp = datetime.now(timezone.utc) + timedelta(minutes=1)
        twins = sorted((_queue(engine, uuid4()), _queue(engine, uuid4())), key=str)
        for twin in twins:
            job = session.get(WriteJob, twin)
            job.created_at = stamp
            session.add(job)
        session.commit()

    assert _claims(engine, 5) == [earlier, later, *twins, None]


def test_the_claim_order_is_priority_descending_then_created_at_then_id(engine, plans):
    plans["default"] = STARTER
    old_sales = _queue(engine, uuid4())
    plans["default"] = FOUNDER
    old_founder = _queue(engine, uuid4())
    plans["default"] = STARTER
    new_sales = _queue(engine, uuid4())
    plans["default"] = FOUNDER
    new_founder = _queue(engine, uuid4())

    assert _claims(engine, 5) == [old_founder, new_founder, old_sales, new_sales, None]
    assert _claims(engine, 1) == [None]  # nothing left, and the order is the same on every call


def test_a_job_queued_before_the_migration_keeps_its_place_behind_founder_jobs_and_ahead_of_none(engine, plans):
    """A job with priority 0 and no concurrency limit (what every job queued before 0037 has) is claimed in arrival
    order among the priority 0 jobs, whatever its workspace is running."""
    plans["default"] = FOUNDER
    _hold(engine, ACME, status="running")  # the workspace is busy
    old = _hold(engine, ACME, status="queued", org_concurrency=None)
    founder = _queue(engine, GLOBEX)

    assert _claims(engine, 3) == [founder, old, None]


def test_priority_only_reorders_waiting_jobs_and_the_workspaces_own_limit_still_holds(engine, plans):
    """Founder priority cannot starve a Sales Rep job without bound: a Founder workspace runs one at a time, so a
    waiting Sales Rep job is passed over once per finished Founder job and then runs."""
    plans[GLOBEX] = FOUNDER
    plans[ACME] = STARTER
    sales_rep = _queue(engine, ACME)
    founder_jobs = [_queue(engine, GLOBEX) for _ in range(3)]  # one workspace: one at a time

    first = write_jobs.claim_next(engine, CAP)
    second = write_jobs.claim_next(engine, CAP)

    assert (first, second) == (founder_jobs[0], sales_rep)  # the Sales Rep job did not wait for all three
    assert write_jobs.claim_next(engine, CAP) is None
    _settle(engine, founder_jobs[0])
    assert write_jobs.claim_next(engine, CAP) == founder_jobs[1]


# --- BILL-10: one running generation per workspace ------------------------------------------------------------------

def test_a_second_job_of_a_workspace_waits_while_the_first_runs_and_other_workspaces_go_past_it(engine, plans):
    plans["default"] = STARTER
    first, second = _queue(engine, ACME), _queue(engine, ACME)
    other = _queue(engine, GLOBEX)

    assert write_jobs.claim_next(engine, CAP) == first
    assert write_jobs.claim_next(engine, CAP) == other  # past the waiting second job of the busy workspace
    assert write_jobs.claim_next(engine, CAP) is None
    assert _status(engine, second) == "queued"


@pytest.mark.parametrize("how", ["completed", "failed"])
def test_the_second_job_is_claimed_when_the_first_finishes_or_fails(engine, plans, how):
    plans["default"] = STARTER
    first, second = _queue(engine, ACME), _queue(engine, ACME)
    assert write_jobs.claim_next(engine, CAP) == first
    assert write_jobs.claim_next(engine, CAP) is None

    _settle(engine, first, how)

    assert write_jobs.claim_next(engine, CAP) == second


def test_zero_running_admits_a_claim_and_one_running_admits_none(engine, plans):
    """The boundary with a limit of one, in integers: nothing is rounded or estimated."""
    plans["default"] = STARTER
    waiting = _queue(engine, ACME)
    assert write_jobs.claim_next(engine, CAP) == waiting  # zero running
    again = _queue(engine, ACME)
    assert write_jobs.claim_next(engine, CAP) is None  # one running
    assert _status(engine, again) == "queued"


def test_a_limit_of_two_admits_two_and_refuses_the_third(engine, plans):
    plans["default"] = STARTER
    jobs = [_queue(engine, ACME) for _ in range(3)]
    with Session(engine) as session:
        for job_id in jobs:
            job = session.get(WriteJob, job_id)
            job.org_concurrency = 2
            session.add(job)
        session.commit()

    assert _claims(engine, 3) == [jobs[0], jobs[1], None]


def test_a_job_with_no_concurrency_limit_is_claimed_under_todays_rules_only(engine, plans):
    plans["default"] = LEGACY
    first, second = _queue(engine, ACME), _queue(engine, ACME)
    assert _claims(engine, 2) == [first, second]  # one workspace, two running: the cap and the member rule only


def test_the_pipeline_cap_and_the_member_rule_still_hold(engine, plans):
    plans["default"] = STARTER
    jobs = [_queue(engine, uuid4()) for _ in range(3)]

    assert write_jobs.claim_next(engine, 2) == jobs[0]
    assert write_jobs.claim_next(engine, 2) == jobs[1]
    assert write_jobs.claim_next(engine, 2) is None  # the cap of two


def test_a_claimed_job_is_claimed_once(engine, plans):
    plans["default"] = STARTER
    job = _queue(engine, ACME)
    assert write_jobs.claim_next(engine, CAP) == job
    assert write_jobs.claim_next(engine, CAP) is None
    assert _status(engine, job) == "running"


def test_a_repeated_enqueue_for_a_proposal_with_an_active_job_changes_nothing(engine, plans):
    plans["default"] = STARTER
    proposal_id = _proposal(engine, ACME)
    with Session(engine) as session:
        write_jobs.enqueue(session, proposal_id, "write_proposal", {})
    with Session(engine) as session, pytest.raises(write_jobs.WriteBusy):
        write_jobs.enqueue(session, proposal_id, "write_proposal", {})
    with Session(engine) as session:
        assert len(session.exec(select(WriteJob)).all()) == 1


def test_a_background_write_is_queued_not_refused_while_the_workspace_is_busy(api, engine, plans):
    plans["default"] = FOUNDER
    _hold(engine, ACME, status="running")
    proposal_id = _proposal(engine, ACME)

    queued = api.post(f"/api/v1/proposals/{proposal_id}/agents/write-proposal?background=true")

    assert queued.status_code == 202, queued.text
    assert queued.json()["status"] == "queued"


# --- a synchronous generation counts as running, and a busy workspace refuses one ------------------------------------

def test_a_synchronous_write_in_flight_holds_the_workspaces_place_against_a_queued_job(engine, plans):
    plans["default"] = STARTER
    waiting = _queue(engine, ACME)
    reservation = _hold(engine, ACME, status=write_jobs.RESERVED)

    assert write_jobs.claim_next(engine, CAP) is None

    write_jobs.release(engine, reservation)
    assert write_jobs.claim_next(engine, CAP) == waiting


def test_a_reservation_past_its_time_to_live_no_longer_counts_so_a_crashed_request_cannot_block_a_workspace(engine, plans):
    plans["default"] = STARTER
    waiting = _queue(engine, ACME)
    _hold(engine, ACME, status=write_jobs.RESERVED, age=RESERVATION_TTL + timedelta(minutes=1))

    assert write_jobs.claim_next(engine, CAP) == waiting


def test_a_section_regeneration_in_flight_does_not_hold_the_workspaces_place(engine, plans):
    plans["default"] = STARTER
    waiting = _queue(engine, ACME)
    _hold(engine, ACME, status=write_jobs.RESERVED, kind=generation_usage.SECTION_KIND)

    assert write_jobs.claim_next(engine, CAP) == waiting


@pytest.mark.parametrize("how", ["recover", "reap"])
def test_a_job_recovered_or_reaped_as_failed_stops_counting_as_running(engine, plans, how):
    plans["default"] = STARTER
    stuck, waiting = _queue(engine, ACME), _queue(engine, ACME)
    assert write_jobs.claim_next(engine, CAP) == stuck
    assert write_jobs.claim_next(engine, CAP) is None  # the stuck job holds the workspace

    if how == "recover":
        write_jobs.recover_interrupted(engine)  # a restart
    else:
        ended = threading.Thread(target=lambda: None)
        ended.start()
        ended.join()
        write_jobs.reap_dead(engine, {stuck: ended})  # the thread died

    assert _status(engine, stuck) == "failed"
    assert write_jobs.claim_next(engine, CAP) == waiting


def test_a_synchronous_write_for_a_busy_workspace_is_refused_with_409_and_creates_nothing(api, engine, plans,
                                                                                         monkeypatch):
    plans["default"] = FOUNDER
    _hold(engine, ACME, status="running")
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch, during=lambda _: pytest.fail("the writer must not run"))

    refused = api.post(SYNC.format(proposal_id))

    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert detail["code"] == "generation_in_progress"
    assert "one generation" in detail["message"].lower() and "per workspace" in detail["message"].lower()
    assert _reservations(engine) == []  # nothing reserved
    with Session(engine) as session:
        assert session.exec(select(AgentRun)).all() == []  # nothing written


def test_a_synchronous_write_is_refused_while_another_synchronous_write_of_the_workspace_is_reserved(
        api, engine, plans, monkeypatch):
    plans["default"] = STARTER
    _hold(engine, ACME, status=write_jobs.RESERVED)
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    refused = api.post(SYNC.format(proposal_id))

    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "generation_in_progress")


def test_the_same_request_for_an_idle_workspace_proceeds(api, engine, plans, monkeypatch):
    plans["default"] = FOUNDER
    _hold(engine, GLOBEX, status="running")  # another workspace is busy: not this one
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    assert api.post(SYNC.format(proposal_id)).status_code == 200
    assert _reservations(engine) == []


def test_a_queued_job_does_not_make_a_workspace_busy_for_a_synchronous_write(api, engine, plans, monkeypatch):
    plans["default"] = STARTER
    _queue(engine, ACME)  # waiting, not running
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    assert api.post(SYNC.format(proposal_id)).status_code == 200


def test_a_plan_with_no_concurrency_key_never_refuses_a_synchronous_write_as_busy(api, engine, plans, monkeypatch):
    plans["default"] = LEGACY
    _hold(engine, ACME, status="running", org_concurrency=None)
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    assert api.post(SYNC.format(proposal_id)).status_code == 200


def test_the_limit_refusal_comes_before_the_busy_refusal(api, engine, plans):
    plans["default"] = make_plan("founder", "Founder", proposal_generations_per_day=1, concurrent_generations=1,
                                 queue_priority=1)
    _hold(engine, ACME, status="running")
    proposal_id = _proposal(engine, ACME)

    refused = api.post(SYNC.format(proposal_id))

    assert (refused.status_code, refused.json()["detail"]["code"]) == (402, "generation_limit_reached")


def test_a_section_regeneration_is_not_refused_by_a_running_full_generation(api, engine, plans, monkeypatch):
    plans["default"] = FOUNDER
    _hold(engine, ACME, status="running")
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    assert _regenerate(api, proposal_id).status_code == 200


def test_a_section_regeneration_in_flight_does_not_make_the_workspace_busy_for_a_full_write(api, engine, plans,
                                                                                            monkeypatch):
    plans["default"] = FOUNDER
    _hold(engine, ACME, status=write_jobs.RESERVED, kind=generation_usage.SECTION_KIND)
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    assert api.post(SYNC.format(proposal_id)).status_code == 200


def test_the_plan_comes_from_the_workspace_not_from_the_request(api, engine, plans, monkeypatch):
    """A request cannot lift the one-at-a-time rule: a body field naming a limit changes nothing."""
    plans["default"] = FOUNDER
    _hold(engine, ACME, status="running")
    proposal_id = _proposal(engine, ACME)
    _sync_writer(monkeypatch)

    refused = api.post(SYNC.format(proposal_id), json={"concurrent_generations": 9, "org_concurrency": 9})

    assert refused.status_code == 409, refused.text


# --- the race: two workers, two requests, one workspace -------------------------------------------------------------

@pytest.mark.skipif(not POSTGRES_URL, reason="claims only race on Postgres (PIPELINE_DATABASE_URL)")
def test_two_workers_claiming_at_the_same_instant_start_one_job_of_a_workspace(engine, plans):
    plans["default"] = STARTER
    for _ in range(8):  # a fresh workspace each round: the race is a matter of timing
        organization = uuid4()
        jobs = [_queue(engine, organization), _queue(engine, organization)]
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait()
            return write_jobs.claim_next(engine, CAP)

        with ThreadPoolExecutor(2) as pool:
            claimed = [future.result() for future in [pool.submit(claim), pool.submit(claim)]]

        assert sorted(str(job) for job in claimed if job is not None) == [str(jobs[0])], claimed
        assert [_status(engine, job) for job in jobs] == ["running", "queued"]


@pytest.mark.skipif(not POSTGRES_URL, reason="claims only race on Postgres (PIPELINE_DATABASE_URL)")
def test_workers_claiming_together_start_one_job_per_workspace(engine, plans):
    plans["default"] = STARTER
    organizations = [uuid4() for _ in range(3)]
    jobs = [[_queue(engine, organization) for _ in range(2)] for organization in organizations]
    barrier = threading.Barrier(6)

    def claim():
        barrier.wait()
        return write_jobs.claim_next(engine, CAP)

    with ThreadPoolExecutor(6) as pool:
        claimed = [future.result() for future in [pool.submit(claim) for _ in range(6)]]

    assert sorted(str(job) for job in claimed if job is not None) == sorted(str(pair[0]) for pair in jobs)
    with Session(engine) as session:
        running = session.exec(select(WriteJob).where(WriteJob.status == "running")).all()
    assert len(running) == 3


@pytest.mark.skipif(not POSTGRES_URL, reason="requests only race on Postgres (PIPELINE_DATABASE_URL)")
def test_synchronous_writes_arriving_together_for_one_workspace_run_one(api, engine, plans, blocking_writer):
    plans["default"] = FOUNDER
    proposals = [_proposal(engine, ACME) for _ in range(4)]

    answers = _run_concurrently(api, blocking_writer, len(proposals), lambda client, index: client.post(
        SYNC.format(proposals[index])))

    assert answers == [200, 409, 409, 409]
    assert _reservations(engine) == []


# --- the two admissions exclude each other: a synchronous write's check and the worker's claim -----------------------

def _occupied(engine, organization: UUID) -> int:
    with Session(engine) as session:
        return generation_usage.running_generations(session, organization)


def _admit_synchronously(engine, proposal_id: UUID) -> UUID | None:
    """What the write route does for a full write: the check (refusing a busy workspace), then the reservation, whose
    commit ends the check's locks. None when the workspace was busy."""
    with Session(engine) as session:
        try:
            generation_usage.check(session, proposal_id, "write_proposal", refuse_busy=True)
        except generation_usage.GenerationInProgress:
            session.rollback()
            return None
        return write_jobs.reserve(session, proposal_id, "write_proposal")


@pytest.mark.skipif(not POSTGRES_URL, reason="claims only race on Postgres (PIPELINE_DATABASE_URL)")
def test_a_claim_waits_for_a_synchronous_write_that_has_counted_but_not_yet_reserved(engine, plans, monkeypatch):
    """The synchronous check has counted the workspace idle and its reservation is not committed. A claim for the same
    workspace must not run in that gap: it waits, then finds the reservation and claims nothing."""
    plans["default"] = STARTER
    organization = uuid4()
    queued = _queue(engine, organization)
    sync_proposal = _proposal(engine, organization)
    counted, proceed = threading.Event(), threading.Event()
    real = generation_usage.running_generations

    def count_then_wait(session, organization_id):
        found = real(session, organization_id)
        counted.set()
        assert proceed.wait(10)
        return found

    monkeypatch.setattr(generation_usage, "running_generations", count_then_wait)
    with ThreadPoolExecutor(2) as pool:
        admission = pool.submit(_admit_synchronously, engine, sync_proposal)
        assert counted.wait(10)
        claim = pool.submit(write_jobs.claim_next, engine, CAP)
        time.sleep(1.0)  # long enough for an unblocked claim to have finished
        claimed_inside_the_gap = claim.done()
        proceed.set()
        reservation, claimed = admission.result(15), claim.result(15)

    assert not claimed_inside_the_gap, "the claim ran between the synchronous check's count and its reservation"
    assert reservation is not None and claimed is None
    assert _status(engine, queued) == "queued"
    assert _occupied(engine, organization) == 1


@pytest.mark.skipif(not POSTGRES_URL, reason="claims only race on Postgres (PIPELINE_DATABASE_URL)")
def test_a_synchronous_write_and_a_claim_arriving_together_never_both_take_the_workspaces_place(engine, plans):
    plans["default"] = STARTER
    for _ in range(25):
        organization = uuid4()
        queued = _queue(engine, organization)
        sync_proposal = _proposal(engine, organization)
        barrier = threading.Barrier(2)

        def admit():
            barrier.wait()
            return _admit_synchronously(engine, sync_proposal)

        def claim():
            barrier.wait()
            return write_jobs.claim_next(engine, CAP)

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(admit), pool.submit(claim)]
            admitted, claimed = futures[0].result(30), futures[1].result(30)

        assert _occupied(engine, organization) == 1, (admitted, claimed)
        assert (admitted is None) != (claimed is None), (admitted, claimed)
        assert _status(engine, queued) == ("running" if claimed is not None else "queued")
