"""The unattended planning chain a write-from-input runs for an offering with planning enabled (Task 5).

Planning generation goes through the scripted gateway (hermes_client.chat_json patched); the story-point engine runs for
real on the scripted Jira plan. The chain never raises and never blocks the writer.
"""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import UUID

import pytest
from sqlmodel import Session, SQLModel, select

from app.models import AgentRun, Campaign, Client, EngineRun, PlanningDocument, Proposal, ProposalSource
from app.models.write_job import WriteJob
from app.services import hermes_client, write_jobs
from app.services import proposal_writer_service as pws
from app.services.engine_runs import mixed, pipeline
from app.services.offering_planning_chain import ChainResult, run_planning_chain
from app.services.planning_documents.catalog import DOCUMENT_CATALOG
from test_planning_document_schemas import valid_contents
from tests.test_ledger_attribution import gateway  # noqa: F401 (a fixture)
from tests.test_story_point_engine import jira_plan

STORY_KINDS = ["lean_canvas", "brd", "frd", "jira_plan", "jira_register"]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import app.core.db as db

    item = db.make_engine(f"sqlite:///{tmp_path / 'chain.db'}")
    SQLModel.metadata.create_all(item)
    monkeypatch.setattr(db, "engine", item)
    monkeypatch.setattr(pws, "_prepare_hermes", lambda _config: None)
    yield item
    item.dispose()


@pytest.fixture
def scripted(monkeypatch):
    state = {"calls": [], "fail_kind": None, "fail_with": "gateway"}  # fail_kind: a kind or a collection of kinds

    def chat_json(profile, system, user, model_cls, **options):
        kind = json.loads(user)["document_kind"]
        state["calls"].append(kind)
        failing = state["fail_kind"]
        if kind == failing or (isinstance(failing, (set, list, tuple)) and kind in failing):
            if state["fail_with"] == "invalid":
                raise hermes_client.HermesInvalidReply("Hermes profile p returned invalid JSON twice: bad shape")
            raise RuntimeError("Error code: 500 - gateway down")
        content = jira_plan() if kind == "jira_plan" else valid_contents()[kind]
        return model_cls.model_validate(content)

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    return state


@pytest.fixture
def target_date(monkeypatch):
    """A delivery target on the Jira-derived run, so the engine can recommend a row (it flags only rows that meet a
    target; engine_input_from_jira itself sets none)."""
    from datetime import date, timedelta

    from app.services.planning_documents import service as planning

    real = planning.engine_input_from_jira

    def with_target(proposal, version):
        inputs = real(proposal, version)
        capacity = inputs.capacity.model_copy(update={"target_date": date.today() + timedelta(days=3 * 365)})
        return inputs.model_copy(update={"capacity": capacity})

    monkeypatch.setattr(planning, "engine_input_from_jira", with_target)


@pytest.fixture
def writer(monkeypatch):
    """The proposal writer replaced by one that records its request and definition and saves a completed run."""
    seen = []

    def write(session, proposal_id, request, *, definition=None, on_run_created=None, **_options):
        seen.append({"request": request, "definition": definition})
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="running",
                       input_json=json.dumps({"offering_key": "x"}))
        session.add(run)
        session.commit()
        session.refresh(run)
        if on_run_created is not None:
            on_run_created(run)
        run.status = "completed"
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(pws, "run_proposal_writer", write)
    return seen


def seed(engine, *, key="greenfield", kinds=STORY_KINDS, methodology="story_points", gate=False, enabled=True,
         generate="before_write", offering=True):
    with Session(engine, expire_on_commit=False) as session:
        owner = Client(company_name="Acme")
        session.add(owner)
        session.commit()
        campaign_id = None
        if offering:
            planning = {"enabled": enabled, "document_profile": "software_development", "kinds": kinds,
                        "methodology": methodology, "max_block_hours": 100, "generate": generate}
            campaign = Campaign(name=key.title(), kind="offering", offering_key=key, planning_json=json.dumps(planning),
                                review_gate_default=gate)
            session.add(campaign)
            session.commit()
            campaign_id = campaign.id
        proposal = Proposal(client_id=owner.id, title="Portal", offering_id=campaign_id,
                            document_profile="software_development", planning_document_kinds_json=json.dumps(kinds),
                            bidding_methodology=methodology, max_block_hours=100)
        session.add(proposal)
        session.commit()
        write_jobs.upsert_input_record(session, proposal.id, "Client wants a scheduling portal.")
        return proposal


def background_write(engine, proposal_id, payload) -> UUID:
    """One write-from-input through the queue (the only path that runs the chain); the writer run's id."""
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal_id, "write_from_input", payload).id
    assert write_jobs.claim_next(engine, 1) == job_id
    write_jobs.execute(engine, job_id)
    with Session(engine) as session:
        return session.get(WriteJob, job_id).agent_run_id


def recorded_chain(engine, run_id) -> dict:
    with Session(engine) as session:
        return json.loads(session.get(AgentRun, run_id).input_json)["planning_chain"]


def chain(engine, proposal, **kwargs) -> ChainResult:
    with Session(engine) as session:
        return run_planning_chain(session, proposal.id, budget_seconds=kwargs.pop("budget_seconds", 900), **kwargs)


def docs(engine, proposal_id):
    with Session(engine) as session:
        rows = session.exec(select(PlanningDocument).where(PlanningDocument.proposal_id == proposal_id)).all()
        return {row.kind: max(row.versions, key=lambda v: v.version).status for row in rows}


def engine_runs(engine, proposal_id):
    with Session(engine) as session:
        return list(session.exec(select(EngineRun).where(EngineRun.proposal_id == proposal_id)).all())


def test_chain_priced_sets_recommended_offer(engine, scripted, target_date):
    proposal = seed(engine)
    result = chain(engine, proposal)

    assert result.status == "priced", result
    assert result.reason is None
    assert result.documents == STORY_KINDS
    assert scripted["calls"] == ["lean_canvas", "brd", "frd", "jira_plan"]
    assert set(docs(engine, proposal.id).values()) == {"reviewed"}
    [run] = engine_runs(engine, proposal.id)
    assert run.adopted and run.created_by == "offering_chain" and run.status == "complete"
    recommended = run.outputs["client"]["recommended"]
    assert recommended and result.offer_row_id == recommended and result.engine_run_id == run.id
    with Session(engine) as session:
        offer = session.get(Proposal, proposal.id).engine_offer
    assert offer == {"run_id": str(run.id), "row_id": recommended}
    dumped = result.model_dump(mode="json")
    assert dumped["engine_run_id"] == str(run.id) and json.dumps(dumped)


def test_chain_reviews_in_catalog_order(engine, scripted, monkeypatch):
    from app.services import offering_planning_chain as module

    order = []
    real = module.review_document

    def spy(session, proposal_id, document_id, *, channel):
        assert channel == "agent"
        order.append(session.get(PlanningDocument, document_id).kind)
        return real(session, proposal_id, document_id, channel=channel)

    monkeypatch.setattr(module, "review_document", spy)
    chain(engine, seed(engine))
    assert order == sorted(STORY_KINDS, key=lambda kind: DOCUMENT_CATALOG[kind]["order"])
    assert order.index("jira_plan") < order.index("jira_register")


def test_chain_gated_leaves_drafts_unreviewed_and_no_run(engine, scripted):
    proposal = seed(engine, gate=True)
    result = chain(engine, proposal)

    assert result.status == "gated"
    assert result.documents == STORY_KINDS
    assert set(docs(engine, proposal.id).values()) == {"draft"}
    assert engine_runs(engine, proposal.id) == []
    with Session(engine) as session:
        assert session.get(Proposal, proposal.id).engine_offer is None
        assert session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal.id)).all() == []


def test_proposal_gate_overrides_offering_default(engine, scripted):
    proposal = seed(engine, gate=True)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        row.review_gate = False
        session.add(row)
        session.commit()
    assert chain(engine, proposal).status == "priced"


def test_chain_failure_mid_generation_never_blocks_write(engine, scripted, writer):
    proposal = seed(engine)
    scripted["fail_kind"] = "frd"  # the third kind
    run_id = background_write(engine, proposal.id, {"input_text": "Scheduling portal notes."})
    with Session(engine) as session:
        assert session.get(AgentRun, run_id).status == "completed"
    assert len(writer) == 1
    recorded = recorded_chain(engine, run_id)
    assert recorded["status"] == "failed"
    assert "frd" in recorded["reason"] and "generate" in recorded["reason"]
    assert engine_runs(engine, proposal.id) == []


def test_chain_exception_is_caught_and_reported(engine, scripted, monkeypatch):
    from app.services import offering_planning_chain as module

    def boom(*args, **kwargs):
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(module, "create_run_from_jira", boom)
    result = chain(engine, seed(engine))
    assert result.status == "failed" and "engine_run" in result.reason and "engine exploded" in result.reason


def test_chain_timeout_between_steps(engine, scripted):
    proposal = seed(engine)
    ticks = iter([0.0, 1000.0])
    result = chain(engine, proposal, budget_seconds=900, now=lambda: next(ticks, 2000.0))

    assert result.status == "timeout"
    assert "generate" in result.reason
    assert set(docs(engine, proposal.id).values()) == {"draft"}
    assert engine_runs(engine, proposal.id) == []


def test_no_recommended_row(engine, scripted, monkeypatch, target_date):
    def recommend_none(rows, approved=False):
        for row in rows:
            row["recommended"] = False

    monkeypatch.setattr(pipeline, "recommend", recommend_none)
    monkeypatch.setattr(mixed, "recommend", recommend_none)
    proposal = seed(engine)
    result = chain(engine, proposal)

    assert result.status == "no_recommended_row"
    [run] = engine_runs(engine, proposal.id)
    assert run.adopted and result.engine_run_id == run.id and result.offer_row_id is None
    with Session(engine) as session:
        assert session.get(Proposal, proposal.id).engine_offer is None


def test_ai_governance_fallback_reviews_docs_without_engine_run(engine, scripted):
    proposal = seed(engine, key="ai_governance", kinds=["lean_canvas", "brd"], methodology="bottom_up")
    result = chain(engine, proposal)

    assert result.status == "fallback"
    assert "bottom_up" in result.reason
    assert docs(engine, proposal.id) == {"lean_canvas": "reviewed", "brd": "reviewed"}
    assert engine_runs(engine, proposal.id) == []
    with Session(engine) as session:
        sources = session.exec(select(ProposalSource).where(ProposalSource.proposal_id == proposal.id,
                                                            ProposalSource.kind == "planning_document")).all()
    assert len(sources) == 2 and all(source.selected and not source.archived for source in sources)


@pytest.mark.parametrize("options,reason", [
    ({"offering": False}, "no_offering"),
    ({"enabled": False}, "planning_disabled"),
    ({"generate": "off"}, "generate_off"),
])
def test_skipped_without_offering(engine, scripted, options, reason):
    proposal = seed(engine, **options)
    result = chain(engine, proposal)
    assert (result.status, result.reason) == ("skipped", reason)
    assert scripted["calls"] == [] and docs(engine, proposal.id) == {}


def test_write_job_records_chain_result_on_run(engine, scripted, writer):
    proposal = seed(engine)
    with Session(engine) as session:
        job = write_jobs.enqueue(session, proposal.id, "write_from_input", {"input_text": "Scheduling portal notes."})
    assert write_jobs.claim_next(engine, 1) == job.id
    write_jobs.execute(engine, job.id)

    with Session(engine) as session:
        settled = session.get(WriteJob, job.id)
        assert settled.status == "completed", settled.error
        data = json.loads(session.get(AgentRun, settled.agent_run_id).input_json)
    assert data["planning_chain"]["status"] == "priced"
    assert data["planning_chain"]["engine_run_id"] == str(engine_runs(engine, proposal.id)[0].id)
    assert data["offering_key"] == "x"  # the writer's own input is kept


def test_writer_sees_auto_reviewed_planning_sources(engine, scripted, writer):
    proposal = seed(engine, key="ai_governance", kinds=["lean_canvas", "brd"], methodology="bottom_up")
    background_write(engine, proposal.id, {"input_text": "Scheduling portal notes."})

    [call] = writer
    definition = call["definition"]
    assert definition is not None
    assert "Scheduling portal notes." in definition.text
    for kind in ("lean_canvas", "brd"):
        assert f"Supporting Document: {DOCUMENT_CATALOG[kind]['title']}" in definition.text
    from app.models.proposal_source import ProposalDefinitionSnapshot

    with Session(engine) as session:
        snapshot = session.get(ProposalDefinitionSnapshot, definition.snapshot_id)
        manifest = json.loads(snapshot.manifest_json)
    assert sum(1 for item in manifest if item.get("kind") == "planning_document") == 2


def test_gated_or_skipped_write_keeps_legacy_writer_input(engine, scripted, writer):
    proposal = seed(engine, gate=True)
    run_id = background_write(engine, proposal.id, {"input_text": "Notes."})
    assert recorded_chain(engine, run_id)["status"] == "gated"
    assert writer[0]["definition"] is None


def test_supplied_snapshot_runs_the_chain(engine, scripted, writer):
    """A brief write (Phase 12 OD-6) runs the chain like a free-text write; tests/test_brief_planning_chain.py has the rest."""
    from app.services.proposal_definition import compose_definition, create_snapshot

    proposal = seed(engine)
    with Session(engine) as session:
        from app.models import QARecord

        session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="goal", question="Goal",
                             answer="A scheduling portal"))
        session.commit()
        snapshot = create_snapshot(session, proposal.id, compose_definition(session, proposal.id).definition_hash)
        snapshot_id = snapshot.id
    recorded = recorded_chain(engine, background_write(engine, proposal.id, {"definition_snapshot_id": str(snapshot_id)}))
    assert recorded["status"] == "priced", recorded
    assert "jira_plan" in scripted["calls"]
    assert writer[0]["definition"].snapshot_id != snapshot_id  # a fresh snapshot with the reviewed documents


def test_chain_prices_cheapest_row_when_no_target(engine, scripted):
    """Production-shaped: engine_input_from_jira sets no target date, so the engine recommends no row (R4)."""
    proposal = seed(engine)
    result = chain(engine, proposal)

    assert (result.status, result.reason) == ("priced", "no_target_cheapest_row")
    [run] = engine_runs(engine, proposal.id)
    assert run.inputs["capacity"]["target_date"] is None
    assert run.outputs["client"]["recommended"] is None  # the engine's outputs are untouched
    eligible = [row for row in run.outputs["client"]["menu"] if row["priced"] and row["selectable"]]
    assert eligible
    cheapest = min(eligible, key=lambda row: Decimal(row["fee"]))["row_id"]
    assert result.offer_row_id == cheapest and result.engine_run_id == run.id and run.adopted
    with Session(engine) as session:
        assert session.get(Proposal, proposal.id).engine_offer == {"run_id": str(run.id), "row_id": cheapest}


def test_recommended_row_wins_over_cheapest_when_target_present(engine, scripted, target_date):
    proposal = seed(engine)
    result = chain(engine, proposal)
    [run] = engine_runs(engine, proposal.id)
    assert (result.status, result.reason) == ("priced", None)
    assert result.offer_row_id == run.outputs["client"]["recommended"]


def test_sync_write_skips_chain_and_records_reason(engine, scripted, writer):
    proposal = seed(engine)
    with Session(engine) as session:
        run = write_jobs.run_write(session, proposal.id, "write_from_input", {"input_text": "Scheduling portal notes."})
        run_id = run.id
    assert recorded_chain(engine, run_id) == ChainResult(status="skipped", reason="sync_request").model_dump(mode="json")
    assert scripted["calls"] == [] and docs(engine, proposal.id) == {}
    assert writer[0]["definition"] is None


def test_sync_route_skips_chain(engine, scripted, writer, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.deps import get_session
    from app.api.routes import agents
    from app.main import app

    def session():
        with Session(engine) as item:
            yield item

    monkeypatch.setattr(agents, "run_proposal_writer", pws.run_proposal_writer)  # the route's own name: the stub
    app.dependency_overrides[get_session] = session
    try:
        response = TestClient(app).post(f"/api/v1/proposals/{seed(engine).id}/agents/write-from-input",
                                        json={"input_text": "Notes."})
    finally:
        app.dependency_overrides.pop(get_session, None)
    assert response.status_code == 200, response.text
    assert recorded_chain(engine, UUID(response.json()["id"]))["reason"] == "sync_request"
    assert scripted["calls"] == []


def test_background_writer_failure_still_records_chain(engine, scripted, monkeypatch):
    def failing(session, proposal_id, request, *, definition=None, on_run_created=None, **_options):
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status="running", input_json="{}")
        session.add(run)
        session.commit()
        session.refresh(run)
        on_run_created(run)
        run.status, run.error_message = "failed", "writer broke"
        session.add(run)
        session.commit()
        raise RuntimeError("writer broke")

    monkeypatch.setattr(pws, "run_proposal_writer", failing)
    proposal = seed(engine, key="ai_governance", kinds=["lean_canvas", "brd"], methodology="bottom_up")
    run_id = background_write(engine, proposal.id, {"input_text": "Notes."})
    assert run_id is not None
    with Session(engine) as session:
        assert session.exec(select(WriteJob)).first().status == "failed"
    assert recorded_chain(engine, run_id)["status"] == "fallback"


def ungate(engine, proposal_id) -> None:
    with Session(engine) as session:
        row = session.get(Proposal, proposal_id)
        row.review_gate = False
        session.add(row)
        session.commit()


def test_chain_skips_when_owner_reviewed_document(engine, scripted):
    """R7: once the owner has reviewed a planning document, a redraft's chain leaves planning alone."""
    from app.services.planning_documents.service import review_document

    proposal = seed(engine, gate=True)
    assert chain(engine, proposal).status == "gated"
    with Session(engine) as session:
        brd = session.exec(select(PlanningDocument).where(PlanningDocument.proposal_id == proposal.id,
                                                          PlanningDocument.kind == "brd")).one()
        review_document(session, proposal.id, brd.id, channel="owner")
    ungate(engine, proposal.id)
    calls = list(scripted["calls"])

    result = chain(engine, proposal)
    assert (result.status, result.reason) == ("skipped", "already_planned")
    assert scripted["calls"] == calls
    assert docs(engine, proposal.id)["brd"] == "reviewed" and docs(engine, proposal.id)["lean_canvas"] == "draft"
    assert engine_runs(engine, proposal.id) == []


@pytest.mark.parametrize("planned", ["offer_and_adopted_run", "adopted_run_only", "offer_only"])
def test_chain_skips_when_offer_or_adopted_run_exists(engine, scripted, planned):
    proposal = seed(engine)
    if planned == "offer_only":
        with Session(engine) as session:
            row = session.get(Proposal, proposal.id)
            row.engine_offer_json = json.dumps({"run_id": "00000000-0000-0000-0000-000000000000", "row_id": "r1"})
            session.add(row)
            session.commit()
    else:
        assert chain(engine, proposal).status == "priced"
        if planned == "adopted_run_only":
            with Session(engine) as session:
                row = session.get(Proposal, proposal.id)
                row.engine_offer_json = None
                session.add(row)
                session.commit()
    calls, runs = len(scripted["calls"]), len(engine_runs(engine, proposal.id))

    result = chain(engine, proposal)
    assert (result.status, result.reason) == ("skipped", "already_planned")
    assert len(scripted["calls"]) == calls and len(engine_runs(engine, proposal.id)) == runs


def test_first_time_chain_runs_even_after_agent_only_drafts(engine, scripted):
    """Agent drafts from a gated run are not owner choices: the next chain still plans (not already_planned)."""
    proposal = seed(engine, gate=True)
    assert chain(engine, proposal).status == "gated"
    ungate(engine, proposal.id)
    result = chain(engine, proposal)
    assert result.status == "priced", result
    assert set(docs(engine, proposal.id).values()) == {"reviewed"}


def test_chain_times_out_between_kinds_keeping_drafts(engine, scripted):
    """R9: each model call costs 400 s on the injected clock; past 900 s the chain stops before the next kind."""
    proposal = seed(engine)
    result = chain(engine, proposal, budget_seconds=900, now=lambda: 400.0 * len(scripted["calls"]))

    assert result.status == "timeout"
    assert "before jira_plan" in result.reason and "generate" in result.reason
    assert result.documents == ["lean_canvas", "brd", "frd"]
    assert scripted["calls"] == ["lean_canvas", "brd", "frd"]
    assert docs(engine, proposal.id) == {"lean_canvas": "draft", "brd": "draft", "frd": "draft"}
    assert engine_runs(engine, proposal.id) == []


def test_default_budget_fits_sequential_generation():
    from app.core.config import Settings

    assert Settings.model_fields["offering_planning_budget_seconds"].default == 1800


def test_invalid_database_document_is_skipped_and_the_chain_still_prices(engine, scripted):
    proposal = seed(engine, kinds=["lean_canvas", "brd", "frd", "database", "jira_plan", "jira_register"])
    scripted["fail_kind"], scripted["fail_with"] = "database", "invalid"
    result = chain(engine, proposal)
    assert result.status == "priced", result.reason
    assert "database" not in result.documents and "jira_plan" in result.documents
    assert "database" not in result.reviewed
    assert result.skipped_documents == ["database"]


def test_a_gateway_failure_on_an_optional_kind_still_stops_the_chain(engine, scripted):
    proposal = seed(engine, kinds=["lean_canvas", "brd", "frd", "database", "jira_plan", "jira_register"])
    scripted["fail_kind"] = "database"  # a call that failed, not a reply that stayed invalid
    result = chain(engine, proposal)
    assert result.status == "failed" and "generate:database" in result.reason
    assert "jira_plan" not in scripted["calls"] and result.skipped_documents == []


def test_the_reason_names_the_kind_that_stopped_the_run_not_a_skipped_one(engine, scripted):
    proposal = seed(engine, kinds=["lean_canvas", "brd", "frd", "database", "jira_plan", "jira_register"])
    scripted["fail_kind"], scripted["fail_with"] = {"database", "jira_plan"}, "invalid"
    result = chain(engine, proposal)
    assert result.status == "failed"
    assert result.reason.startswith("generate:jira_plan"), result.reason
    assert result.skipped_documents == ["database"]


def test_a_chain_without_story_points_still_stops_on_a_database_failure(engine, scripted):
    proposal = seed(engine, methodology="sfp",
                    kinds=["lean_canvas", "brd", "frd", "database", "jira_plan", "jira_register"])
    scripted["fail_kind"], scripted["fail_with"] = "database", "invalid"
    result = chain(engine, proposal)
    assert result.status == "failed" and "generate:database" in result.reason
    assert result.skipped_documents == []


# --- through the in-process gateway and the real chat_json (no scripted replacement of the client) ---------------------

DB_KINDS = ["lean_canvas", "brd", "frd", "database", "jira_plan", "jira_register"]


def gateway_replies(gateway, *, database="valid", jira=None):
    """Answer each call by document kind: ``database`` is "valid", "invalid" (every attempt) or "down" (the gateway fails
    the call); ``jira`` is the list of replies for the Jira plan, in order."""
    import re

    import httpx

    jira_replies = iter(jira) if jira is not None else None

    def respond(_system, user):
        kind = re.search(r'"document_kind": "(\w+)"', user).group(1)
        gateway["kinds"].append(kind)
        if kind == "database" and database == "down":
            raise httpx.ConnectError("gateway down")
        if kind == "database" and database == "invalid":
            return "this is not JSON"
        if kind == "jira_plan":
            return json.dumps(next(jira_replies) if jira_replies is not None else jira_plan())
        return json.dumps(valid_contents()[kind])

    gateway["kinds"] = []
    gateway["respond"] = respond


def test_a_database_reply_that_stays_invalid_is_skipped_and_the_chain_prices(engine, gateway, target_date):
    proposal = seed(engine, kinds=DB_KINDS)
    gateway_replies(gateway, database="invalid")
    result = chain(engine, proposal)

    assert result.status == "priced", result
    assert result.skipped_documents == ["database"]
    assert "database" not in result.documents
    assert gateway["kinds"].count("database") == 3  # the reply and its two corrections, all invalid


def test_a_database_call_the_gateway_fails_stops_the_chain(engine, gateway):
    proposal = seed(engine, kinds=DB_KINDS)
    gateway_replies(gateway, database="down")
    result = chain(engine, proposal)

    assert result.status == "failed" and "generate:database" in result.reason
    assert result.skipped_documents == []
    assert "jira_plan" not in gateway["kinds"]


def test_a_real_model_plan_is_corrected_inside_generation_and_the_chain_prices_it(engine, gateway, target_date):
    from pathlib import Path

    fixtures = Path(__file__).parent / "fixtures" / "jira_plans"
    refused = json.loads((fixtures / "real_unknown_coverage_keys.json").read_text())
    accepted = json.loads((fixtures / "real_unknown_coverage_keys.json").read_text())
    for task in accepted["tasks"]:
        task["coverage_key"] = "functional.build"
    proposal = seed(engine)
    gateway_replies(gateway, jira=[refused, accepted])
    result = chain(engine, proposal)

    assert result.status == "priced", result
    assert gateway["kinds"].count("jira_plan") == 2  # the engine's refusal reached the model before anything was stored
    [run] = engine_runs(engine, proposal.id)
    assert run.status == "complete" and run.adopted


@pytest.mark.parametrize("level", ["write", "proposal", "client", "workspace"])
def test_a_rate_of_zero_stops_before_the_engine_prices_the_work(engine, scripted, target_date, monkeypatch, level):
    from app.services import commercial
    from tests.settings_fixtures import HOYACK_SETTINGS

    proposal = seed(engine)
    with Session(engine) as session:
        row = session.get(Proposal, proposal.id)
        client = session.get(Client, row.client_id)
        row.billing_rate_override = 0 if level == "proposal" else None
        client.billing_rate = 0 if level == "client" else None
        session.add(row)
        session.add(client)
        session.commit()
    if level == "workspace":
        settings = HOYACK_SETTINGS.model_copy(update={
            "commercial": HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": 0})})
        monkeypatch.setattr(commercial, "get_org_settings", lambda *a, **k: settings)
    result = chain(engine, proposal, **({"billing_rate_override": 0} if level == "write" else {}))
    assert (result.status, result.reason) == ("fallback", "prices_hidden")
    with Session(engine) as session:
        assert session.get(Proposal, proposal.id).engine_offer is None
    assert engine_runs(engine, proposal.id) == []
    assert set(docs(engine, proposal.id).values()) == {"reviewed"}
