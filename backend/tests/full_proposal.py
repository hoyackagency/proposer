"""One proposal with a row of every child kind, for the cascade tests (WS15 Task 4) and delete_proposal's (Task 5).

build_full_proposal adds and commits: a client; the proposal; one row of each of its 14 direct children; the review
tree below its panel three levels deep (round, job, attempt) with a finding, a correction and an answer pass; two
llm_call rows naming the proposal (the ledger has no foreign keys and outlives what it describes); and a second
proposal of the same client with one agentrun, which a delete of the first must leave alone. The assert_ helpers are
the cascade checks, shared by the SQLite and the Postgres tests.
"""

from uuid import uuid4

import pytest
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

from app.models import (
    AgentRun, Client, CrossExamination, EngineRun, GeneratedDocument, LlmCall, PainChainAnalysis, PricingModel,
    Proposal, ProposalVisualCandidate, ProposalVisualRequest, ProposalVisualSlot, QARecord, Transcript,
)
from app.models.adversarial import (
    ReviewAnswerPass, ReviewAttempt, ReviewCorrection, ReviewDispatch, ReviewFinding, ReviewJob, ReviewPanel,
    ReviewRound,
)

# (table, column) for the 21 foreign keys a proposal's delete cascades along, over 19 tables (reviewanswerpass points at
# the proposal, the panel and the round). The review tables below the panel are reached through their parent's id.
CHILD_FKS = (
    ("agentrun", "proposal_id"), ("crossexamination", "proposal_id"), ("engine_run", "proposal_id"),
    ("generateddocument", "proposal_id"), ("painchainanalysis", "proposal_id"), ("pricingmodel", "proposal_id"),
    ("proposal_visual_candidate", "proposal_id"), ("proposal_visual_request", "proposal_id"),
    ("proposal_visual_slot", "proposal_id"), ("qarecord", "proposal_id"), ("reviewanswerpass", "proposal_id"),
    ("reviewdispatch", "proposal_id"), ("reviewpanel", "proposal_id"), ("transcript", "proposal_id"),
    ("reviewround", "panel_id"), ("reviewjob", "round_id"), ("reviewfinding", "round_id"),
    ("reviewcorrection", "round_id"), ("reviewanswerpass", "panel_id"), ("reviewanswerpass", "round_id"),
    ("reviewattempt", "job_id"),
)

# Proposal's 14 child lists.
CHILD_LISTS = (
    "agent_runs", "cross_examinations", "pain_chains", "documents", "transcripts", "qa_records", "pricing_models",
    "engine_runs", "visual_slots", "visual_candidates", "visual_requests", "review_panels", "review_dispatches",
    "review_answer_passes",
)


def build_full_proposal(session: Session) -> Proposal:
    client = Client(company_name="Cascade Co")
    proposal = Proposal(client_id=client.id, title="Everything attached")
    other = Proposal(client_id=client.id, title="Left alone")
    run = AgentRun(proposal_id=proposal.id, agent_name="pain_chain")
    panel = ReviewPanel(proposal_id=proposal.id, base_run_id=run.id, config_json="{}", request_json="{}",
                        baseline_hash="h")
    round_ = ReviewRound(panel_id=panel.id, number=1, revision_id="r1", packet_json="{}", packet_hash="p",
                         content_hash="c", draft_json="{}", expected_jobs=1)
    job = ReviewJob(round_id=round_.id, role="CFO", profile="reviewer-cfo", expected_model="m", shot=1)
    # Flushed parents first, level by level, the way the app writes children (by id, never through a relationship).
    for parents in ([client], [proposal, other], [run, panel], [round_], [job]):
        session.add_all(parents)
        session.flush()
    session.add_all([
        AgentRun(proposal_id=other.id, agent_name="pain_chain"),
        CrossExamination(proposal_id=proposal.id),
        PainChainAnalysis(proposal_id=proposal.id),
        GeneratedDocument(proposal_id=proposal.id, format="pdf", storage_key="k", filename="p.pdf"),
        Transcript(proposal_id=proposal.id, content="We need a portal."),
        QARecord(proposal_id=proposal.id, section="scope", question_key="q1", question="What?", answer="A portal."),
        PricingModel(proposal_id=proposal.id, model_type="hourly"),
        EngineRun(proposal_id=proposal.id, status="complete", inputs_json="{}", outputs_json="{}", versions_json="{}"),
        ProposalVisualSlot(proposal_id=proposal.id, slot="cover"),
        ProposalVisualCandidate(proposal_id=proposal.id, slot="cover", scene="s", prompt="p", model="m",
                                resolution="1K", aspect_ratio="16:9", seed=1),
        ProposalVisualRequest(proposal_id=proposal.id),
        ReviewDispatch(writer_run_id=uuid4(), proposal_id=proposal.id, panel_id=panel.id),
        ReviewAttempt(job_id=job.id, number=1),
        ReviewFinding(round_id=round_.id, stable_key="f1", payload_json="{}"),
        ReviewCorrection(round_id=round_.id),
        ReviewAnswerPass(panel_id=panel.id, round_id=round_.id, proposal_id=proposal.id, base_run_id=run.id,
                         answers_json="{}"),
        LlmCall(caller="writer", profile="proposal-writer", requested_model="m", outcome="ok", proposal_id=proposal.id),
        LlmCall(caller="reviewer", profile="reviewer-cfo", requested_model="m", outcome="ok", proposal_id=proposal.id),
    ])
    session.commit()
    return proposal


def _count(connection, table: str, column: str, values: list) -> int:
    """Typed columns, so the ids bind as each dialect stores them (32 hex characters on SQLite, uuid on Postgres)."""
    t = SQLModel.metadata.tables[table]
    return sum(connection.execute(select(func.count()).select_from(t).where(t.c[column] == value)).scalar()
               for value in values)


def tree_ids(connection, proposal_id) -> dict[str, list]:
    """The ids the 21 foreign keys point at: the proposal, its review panels, their rounds, their jobs."""
    def ids(table: str, column: str, values: list) -> list:
        t = SQLModel.metadata.tables[table]
        return [row for value in values
                for row in connection.execute(select(t.c.id).where(t.c[column] == value)).scalars()]
    panels = ids("reviewpanel", "proposal_id", [proposal_id])
    rounds = ids("reviewround", "panel_id", panels)
    jobs = ids("reviewjob", "round_id", rounds)
    return {"proposal_id": [proposal_id], "panel_id": panels, "round_id": rounds, "job_id": jobs}


def child_counts(connection, ids: dict[str, list]) -> dict[str, int]:
    """Rows that point at the proposal's tree, along each of the 21 foreign keys."""
    return {f"{table}.{column}": _count(connection, table, column, ids[column]) for table, column in CHILD_FKS}


def assert_delete_cascades(engine, loaded: bool = False) -> None:
    """Build, delete the proposal with session.delete, and count what is left: every child gone, the llm_call rows and
    the other proposal's agentrun kept. The delete runs in a fresh session, so the children are not loaded and the
    database's ON DELETE CASCADE removes them; loaded=True first loads every relationship down to the attempts, so the
    ORM deletes those rows itself."""
    with Session(engine) as session:
        proposal = build_full_proposal(session)
        proposal_id = proposal.id
        other_id = session.exec(select(Proposal.id).where(Proposal.client_id == proposal.client_id,
                                                          Proposal.id != proposal_id)).one()
    with engine.connect() as connection:
        ids = tree_ids(connection, proposal_id)
        assert child_counts(connection, ids) == {f"{t}.{c}": 1 for t, c in CHILD_FKS}

    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        if loaded:
            for panel in proposal.review_panels:
                for round_ in panel.rounds:
                    for job in round_.jobs:
                        assert job.attempts
            assert all(getattr(proposal, name) for name in CHILD_LISTS)
        session.delete(proposal)
        session.commit()

    with engine.connect() as connection:
        assert child_counts(connection, ids) == {f"{t}.{c}": 0 for t, c in CHILD_FKS}
        assert _count(connection, "llm_call", "proposal_id", [proposal_id]) == 2
        assert _count(connection, "agentrun", "proposal_id", [other_id]) == 1


def assert_client_with_proposals_is_restricted(engine) -> None:
    with Session(engine) as session:
        client_id = build_full_proposal(session).client_id
    with Session(engine) as session:
        session.delete(session.get(Client, client_id))
        with pytest.raises(IntegrityError):
            session.commit()
