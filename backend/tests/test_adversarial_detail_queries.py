"""A review panel's detail reads each table once, however many rounds, jobs and attempts the panel has.

Each query is a round trip to a remote database (~70 ms to the Supabase pooler), and the proposal page lists every
panel's detail, so a per-job or per-attempt query made the page take seconds.
"""

import json

from sqlalchemy import event

from app.models import AgentRun, Client, Proposal, ReviewAttempt, ReviewCorrection, ReviewFinding, ReviewJob, \
    ReviewPanel, ReviewRound
from app.services.adversarial import service


def _panel(session, *, rounds: int, jobs: int, attempts: int) -> ReviewPanel:
    client = Client(company_name="Review Co")
    session.add(client)
    session.flush()
    proposal = Proposal(client_id=client.id, title="Reviewed")
    session.add(proposal)
    session.flush()
    run = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer")
    session.add(run)
    session.flush()
    panel = ReviewPanel(proposal_id=proposal.id, base_run_id=run.id, config_json="{}", request_json="{}",
                        baseline_hash="h")
    session.add(panel)
    session.flush()
    for number in range(1, rounds + 1):
        round_ = ReviewRound(panel_id=panel.id, number=number, revision_id=f"r{number}", packet_json="{}",
                             packet_hash="p", content_hash="c", draft_json="{}", expected_jobs=jobs,
                             report_json=json.dumps({"dropped_findings": 1}))
        session.add(round_)
        session.flush()
        if number == 1:  # Only the first round has a correction.
            session.add(ReviewCorrection(round_id=round_.id))
        session.add(ReviewFinding(round_id=round_.id, stable_key=f"f{number}", payload_json=json.dumps({"x": number})))
        # Jobs inserted in reverse profile order; detail lists them by profile, then shot.
        for j in reversed(range(jobs)):
            job = ReviewJob(round_id=round_.id, role="CFO", profile=f"reviewer-{j}", expected_model="m", shot=1)
            session.add(job)
            session.flush()
            # Attempts inserted newest first; detail lists them by number.
            for a in reversed(range(1, attempts + 1)):
                session.add(ReviewAttempt(job_id=job.id, number=a))
    session.commit()
    return panel


def _queries(session, engine, panel):
    seen = []

    def watch(conn, cursor, statement, params, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", watch)
    try:
        out = service.detail(session, panel)
    finally:
        event.remove(engine, "before_cursor_execute", watch)
    return out, len(seen)


def test_detail_groups_and_orders_children(db_session):
    panel = _panel(db_session, rounds=2, jobs=3, attempts=2)
    out = service.detail(db_session, panel)

    assert [r["number"] for r in out["rounds"]] == [1, 2]
    first, second = out["rounds"]
    assert first["correction"] is not None and second["correction"] is None
    assert [f["stable_key"] for f in first["findings"]] == ["f1"] and first["findings"][0]["x"] == 1
    assert [f["stable_key"] for f in second["findings"]] == ["f2"]
    for row in out["rounds"]:
        assert [j["profile"] for j in row["jobs"]] == ["reviewer-0", "reviewer-1", "reviewer-2"]
        for job in row["jobs"]:
            assert [a["number"] for a in job["attempts"]] == [1, 2]
            assert all(a["job_id"] == job["id"] for a in job["attempts"])
    assert out["citations"]["dropped_findings"] == 2


def test_detail_query_count_does_not_grow_with_jobs_or_attempts(db_session):
    from app.core import db

    small = _panel(db_session, rounds=1, jobs=1, attempts=1)
    large = _panel(db_session, rounds=3, jobs=4, attempts=3)
    db_session.expire_all()
    _, small_queries = _queries(db_session, db.engine, db_session.get(ReviewPanel, small.id))
    db_session.expire_all()
    _, large_queries = _queries(db_session, db.engine, db_session.get(ReviewPanel, large.id))
    assert large_queries == small_queries, (small_queries, large_queries)
