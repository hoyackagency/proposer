"""WS14: every caller sets its ledger attribution, and the run and panel token roll-ups come from the ledger.

The model calls go through the real recording sites (hermes_client._complete behind a mock gateway, and
HermesTransport.review); the review worker's seams (FakeTransport, the reviser, the auditor) record their row the way
the real clients do, so the worker's attribution is what lands on it."""

import json
import re
from uuid import uuid4

import httpx
import pytest
from sqlmodel import Session, select

from app.core import db
from app.core.config import get_settings
from app.models import AgentRun, Campaign, Client, Proposal, QARecord
from app.models.adversarial import ReviewAttempt, ReviewCorrection, ReviewPanel
from app.models.llm_call import LlmCall
from app.models.visual import ProposalVisualRequest
from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import engine_pricing, hermes_client, llm_ledger
from app.services import proposal_writer_service as pws
from app.services.adversarial import transport as t
from app.services.adversarial.worker import process_panel
from tests.test_adversarial import FakeTransport, env, launch, no_commitments, result, writer  # noqa: F401 (env)
from tests.test_ledger_clients import USAGE, fake_request, ledger_db, review_env  # noqa: F401 (fixtures)
from tests.visual_fixtures import visual_db  # noqa: F401 (a fixture)

TWO = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}


def ledger(**where) -> list[LlmCall]:
    with Session(db.engine) as s:
        query = select(LlmCall).order_by(LlmCall.started_at)
        for name, value in where.items():
            query = query.where(getattr(LlmCall, name) == value)
        return list(s.exec(query).all())


def completion(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}], "usage": TWO}


@pytest.fixture
def gateway(monkeypatch):
    """Every hermes_client POST answered in process: responder(system, user) -> reply text; usage total 2 per call."""
    state = {"respond": lambda system, user: "{}", "sent": []}

    def handler(request):
        messages = json.loads(request.content)["messages"]
        state["sent"].append(messages)
        system = next((m["content"] for m in messages if m["role"] == "system"), "")
        user = "\n".join(m["content"] for m in messages if m["role"] == "user")
        return httpx.Response(200, json=completion(state["respond"](system, user)))

    real = httpx.Client

    class Client_(real):
        def __init__(self, *args, transport=None, **kwargs):
            super().__init__(*args, transport=transport or httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", Client_)
    monkeypatch.setattr(hermes_client, "preflight", lambda profile, **_: profile)
    # Gov sections one at a time: this suite's in-memory database is one SQLite connection shared by every thread, and
    # concurrent ledger writes collide on it. Each section still runs on a worker thread; the pipeline suite runs four
    # at once on a file database, as production runs them on pooled connections.
    monkeypatch.setattr(get_settings(), "gov_section_workers", 1)
    return state


def seed(session, **proposal_fields) -> Proposal:
    client = Client(company_name="Golden Co", contact_name="Pat Golden", billing_rate=150)
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Pilot", **proposal_fields)
    session.add(proposal)
    session.commit()
    session.add(QARecord(proposal_id=proposal.id, section="discovery", question_key="meeting_notes",
                         question="Notes", answer="Intake pilot."))
    session.commit()
    return proposal


def standard_reply(system, user):
    from tests.test_exhibits_writer import cost_model, writer_draft

    if system.startswith("You are Pricing Model Expert."):
        return cost_model().model_dump_json()
    if system.startswith("You are Hoyack Proposal Writer."):
        return writer_draft().model_dump_json()
    return "Estimate memo."


def assert_rows(rows, caller, **ids):
    assert rows and all(r.caller == caller for r in rows), [r.caller for r in rows]
    for name, value in ids.items():
        assert all(getattr(r, name) == value for r in rows), (name, [getattr(r, name) for r in rows])


# --- writer, planning, Thunderstaff, Gov, engine milestones ----------------------------------------------------


def test_writer_run_tokens_used(gateway):
    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
        assert run.status == "completed", run.error_message
        rows = ledger()
        assert len(rows) == len(gateway["sent"]) == 3  # estimate, pricing, writer
        assert_rows(rows, "writer.draft", proposal_id=proposal.id, agent_run_id=run.id, usage_source="gateway")
        assert [r.profile for r in rows] == ["proposal-estimator", "proposal-pricing", "proposal-writer"]  # WS18
        assert run.tokens_used == 6 == sum(r.total_tokens for r in rows)
        assert session.get(AgentRun, run.id).tokens_used == 6


def test_writer_run_tokens_used_counts_only_measured_rows(gateway, monkeypatch):
    gateway["respond"] = standard_reply
    measured = iter([True, False, True])
    real = llm_ledger.usage_fields
    monkeypatch.setattr(llm_ledger, "usage_fields", lambda usage: real(usage if next(measured) else None))
    with Session(db.engine, expire_on_commit=False) as session:
        run = pws.run_proposal_writer(session, seed(session).id, ProposalWriterRequest(force_llm=True))
    assert [r.usage_source for r in ledger()] == ["gateway", "none", "gateway"]
    assert run.tokens_used == 4  # the measured partial sum
    assert llm_ledger.total_tokens(agent_run_id=run.id) == (4, False)


def test_section_regeneration_rows(gateway):
    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
        before = {r.id for r in ledger()}
        saved = pws.regenerate_proposal_section(
            session, proposal.id, ProposalSectionRegenerateRequest(section_key="overview_objectives"))
        source = json.loads(saved.input_json)["source_regeneration_run_id"]
        rows = [r for r in ledger() if r.id not in before]
        assert_rows(rows, "writer.section", proposal_id=proposal.id, agent_run_id=__import__("uuid").UUID(source))


def test_pricing_regeneration_rows(gateway):
    gateway["respond"] = standard_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
        before = {r.id for r in ledger()}
        saved = pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="pricing"))
        assert saved.status == "section-regenerated"
    rows = [r for r in ledger() if r.id not in before]
    assert len(rows) == 1
    assert_rows(rows, "writer.pricing", proposal_id=proposal.id, agent_run_id=None)


def test_planning_rows_and_tokens(gateway):
    from tests.test_hermes_provider import NARRATIVE_JSON, SCOPE_JSON

    gateway["respond"] = lambda system, user: SCOPE_JSON if "Planning Scope Sizer" in system else NARRATIVE_JSON
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(engagement_kind="greenfield", force_llm=True))
    assert run.status == "completed", run.error_message
    rows = ledger()
    assert [r.caller for r in rows] == ["planning.sizing", "planning.narrative", "planning.narrative"]
    assert_rows(rows[:1], "planning.sizing", proposal_id=proposal.id, agent_run_id=run.id)
    assert_rows(rows[1:], "planning.narrative", proposal_id=proposal.id, agent_run_id=run.id)
    assert run.tokens_used == 6


def test_thunderstaff_rows_and_tokens(gateway, monkeypatch):
    output = {"connectors": [{"label": "Mailbox", "category": "email", "complexity": "low"}],
              "overview_objectives": "Automate intake.", "issues_you_face": "Manual entry.",
              "solutions_that_define_success": "One record per job.", "scope_limitations": [],
              "executive_summary": "Pat, thank you."}
    gateway["respond"] = lambda system, user: json.dumps(output)
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _p: [Campaign(name="Subscription", variant="thunderstaff_subscription")])
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = seed(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(force_llm=True))
    rows = ledger()
    assert len(rows) == 1
    assert_rows(rows, "thunderstaff.stage_one", proposal_id=proposal.id, agent_run_id=run.id)
    assert run.tokens_used == 2


def gov_reply(system, user):
    from tests.test_gov import acme_narrative, acme_outline

    if "Estimate the supplied scope" in user:
        return json.dumps({"billing_rate": 150, "recommended_weekly_hours": 20, "total_hours": 40, "total_budget": 6000,
                           "milestones": [{"milestone": "M1", "scope": "All", "hours": 40, "estimate": 6000,
                                           "tasks": [{"task": "Build", "hours": 40}]}]})
    if "Select only connectors" in user:
        return json.dumps({"connectors": [{"label": "Mailbox", "category": "email", "complexity": "low"}]})
    if "Write the shared plan" in user:
        return acme_outline().model_dump_json()
    section = re.search(r"\nSection: (\S+)\n", user)  # one call per section, named on the prompt's marker line
    if section:
        return acme_narrative(section_id=section.group(1)).model_dump_json()
    return "{}"


def gov_proposal(session):
    from tests.test_gov import acme_context

    return seed(session, proposal_template="gov", msa_template="none", bid_context_json=acme_context().model_dump_json())


def test_gov_cost_and_narrative_rows(gateway):
    gateway["respond"] = gov_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = gov_proposal(session)
        run = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
    assert run.status in {"completed", "needs_review"}, run.error_message
    rows = ledger()
    assert [r.caller for r in rows] == ["gov.cost", "gov.outline"] + ["gov.narrative"] * 8
    assert_rows(rows[:1], "gov.cost", proposal_id=proposal.id, agent_run_id=run.id)
    assert_rows(rows[1:2], "gov.outline", proposal_id=proposal.id, agent_run_id=run.id)
    # The section calls run on worker threads; their rows still carry the run, so the run counts their tokens.
    assert_rows(rows[2:], "gov.narrative", proposal_id=proposal.id, agent_run_id=run.id)
    assert run.tokens_used == 20 == sum(r.total_tokens for r in rows)


def test_gov_connectors_rows(gateway, monkeypatch):
    gateway["respond"] = gov_reply
    monkeypatch.setattr(pws, "_proposal_campaigns", lambda _p: [Campaign(name="Subscription", variant="thunderstaff_subscription")])
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = gov_proposal(session)
        try:
            run_id = pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest()).id
        except Exception:  # a Gov failure raises after saving the run; the rows are what is checked here
            run_id = session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).one().id
    rows = ledger(caller="gov.connectors")
    assert len(rows) == 1
    assert_rows(rows, "gov.connectors", proposal_id=proposal.id, agent_run_id=run_id)


def test_gov_section_regeneration_rows(gateway):
    gateway["respond"] = gov_reply
    with Session(db.engine, expire_on_commit=False) as session:
        proposal = gov_proposal(session)
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest())
        before = {r.id for r in ledger()}
        pws.regenerate_proposal_section(session, proposal.id, ProposalSectionRegenerateRequest(section_key="executive_summary"))
    rows = [r for r in ledger() if r.id not in before]
    assert len(rows) == 1
    assert_rows(rows, "gov.narrative", proposal_id=proposal.id, agent_run_id=None)


def test_engine_milestones_rows_inherit_the_run_ids(gateway, db_session):
    gateway["respond"] = lambda system, user: json.dumps({"items": [{"id": "M1", "scope": "Builds intake."}]})
    view = engine_pricing.OfferView(run_id="r", row={}, milestones=[{"id": "M1", "titles": ["Intake"]}], hours={},
                                    start_date="2026-10-19")
    proposal_id, run_id = uuid4(), uuid4()
    with llm_ledger.scope(proposal_id=proposal_id, agent_run_id=run_id):
        assert engine_pricing.describe_milestones(view, ProposalWriterRequest(), session=db_session) == {"M1": "Builds intake."}
    assert_rows(ledger(), "engine.milestones", proposal_id=proposal_id, agent_run_id=run_id)


def test_scope_keeps_what_it_does_not_set():
    proposal_id, run_id = uuid4(), uuid4()
    with llm_ledger.scope(proposal_id=proposal_id, agent_run_id=run_id):
        with llm_ledger.scope(caller="gov.cost"):
            assert (llm_ledger.current().caller, llm_ledger.current().agent_run_id) == ("gov.cost", run_id)
        assert llm_ledger.current().caller == "unattributed"
    assert llm_ledger.current().proposal_id is None
    with pytest.raises(ValueError):
        llm_ledger.scope(caller="nope").__enter__()
    with pytest.raises(TypeError):
        llm_ledger.scope(run=run_id).__enter__()


def test_total_tokens_flag_is_false_without_rows():
    assert llm_ledger.total_tokens(panel_id=uuid4()) == (0, False)


# --- adversarial review ----------------------------------------------------------------------------------------


def record_row(usage):
    """What a real client does per POST: one row, attributed by whoever called it."""
    handle = llm_ledger.open_call(profile="proposal-writer", requested_model="hermes-agent", request_chars=1)
    handle.http_status, handle.usage = 200, usage
    llm_ledger.close_call(handle, outcome="ok")


class LedgeredTransport(FakeTransport):
    def review(self, r, packet, attempt_id, attestation):
        record_row({"total_tokens": 100})
        return super().review(r, packet, attempt_id, attestation)


def ledgered_writer(usage):
    inner = writer([("executive_summary", "Proposed approach with buyer acceptance.")])

    def reviser(prepared):
        record_row(usage)
        return inner(prepared)

    reviser.calls = inner.calls
    return reviser


def ledgered_auditor(usage, seen=None):
    def auditor(prepared, request):
        if seen is not None:
            seen.append(request)
        record_row(usage)
        return no_commitments(request.prompt)

    return auditor


@pytest.fixture
def panel_env(env, monkeypatch):
    """test_adversarial's panel world without its autouse offline _call_json (these tests pass the seams)."""
    # Concurrent reviewers need independent transactions for their ledger rows.
    # The panel fixture provides a file-backed WAL engine; the global unit fixture
    # otherwise shares one in-memory SQLite connection across all worker threads.
    monkeypatch.setattr(db, "engine", env[0])
    FakeTransport.calls, FakeTransport.behavior, FakeTransport.active = [], "clean", set()
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    return env


def correction(env):
    with Session(env[0]) as s:
        row = s.exec(select(ReviewCorrection)).one()
        return row, json.loads(row.correction_json)


def test_review_attempt_rows(panel_env):
    env = panel_env
    panel = launch(env)
    process_panel(env[0], panel, LedgeredTransport)
    rows = ledger()
    assert len(rows) == 16
    assert_rows(rows, "review.attempt", proposal_id=env[1], panel_id=panel)
    with Session(env[0]) as s:
        attempts = {a.id for a in s.exec(select(ReviewAttempt)).all()}
    assert {r.attempt_id for r in rows} == attempts and len(attempts) == 16


def test_panel_usage_complete_when_revision_measured(panel_env):
    env = panel_env
    FakeTransport.behavior = "correctable"
    panel = launch(env)
    process_panel(env[0], panel, LedgeredTransport, ledgered_writer({"total_tokens": 300}), ledgered_auditor({"total_tokens": 50}))
    assert_rows(ledger(caller="review.revision"), "review.revision", proposal_id=env[1], panel_id=panel, attempt_id=None)
    assert_rows(ledger(caller="review.audit"), "review.audit", proposal_id=env[1], panel_id=panel, attempt_id=None)
    row, record = correction(env)
    assert record["usage"] == {"tokens": 350, "estimated": False, "method": "gateway_usage"}
    assert row.tokens_used == 350
    data = result(env, panel)
    assert data["revision_status"] == "applied"
    assert data["usage_complete"] is True and data["tokens_used"] == 16 * 100 + 350


def test_panel_estimated_when_audit_unmeasured(panel_env):
    env = panel_env
    FakeTransport.behavior = "correctable"
    panel = launch(env)
    process_panel(env[0], panel, LedgeredTransport, ledgered_writer({"total_tokens": 300}), ledgered_auditor(None))
    assert [r.usage_source for r in ledger(caller="review.audit")] == ["none"]
    row, record = correction(env)
    assert record["usage"]["estimated"] is True and record["usage"]["method"] == "utf8_bytes_div_4"
    data = result(env, panel)
    assert data["usage_complete"] is False and data["tokens_used"] is None


def test_reserved_tokens_unchanged(panel_env):
    env = panel_env
    FakeTransport.behavior = "correctable"
    reviser, audits = ledgered_writer({"total_tokens": 300}), []
    panel = launch(env)
    process_panel(env[0], panel, LedgeredTransport, reviser, ledgered_auditor({"total_tokens": 50}, audits))
    assert correction(env)[1]["usage"]["estimated"] is False
    # Attempts reconcile to their measured usage; the revision and the audit keep their reservations.
    expected = 16 * 100 + reviser.calls[0].reserve_tokens + audits[0].reserve_tokens
    with Session(env[0]) as s:
        assert s.get(ReviewPanel, panel).reserved_tokens == expected


def test_review_completes_when_ledger_insert_fails(panel_env, monkeypatch):
    env = panel_env
    class Broken:
        def connect(self, *a, **k):
            raise RuntimeError("db down")
        raw_connection = connect

    FakeTransport.behavior = "correctable"
    monkeypatch.setattr(db, "engine", Broken())
    panel = launch(env)
    process_panel(env[0], panel, LedgeredTransport, ledgered_writer({"total_tokens": 300}), ledgered_auditor({"total_tokens": 50}))
    data = result(env, panel)
    assert data["status"] == "completed" and data["revision_status"] == "applied"
    assert correction(env)[1]["usage"]["estimated"] is True  # nothing measured could be read back


# --- the review transport: HTTP status and the cap refusal -----------------------------------------------------


def test_transport_error_carries_the_http_status(review_env, monkeypatch):
    import urllib.error

    transport, reviewer, packet = review_env

    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", {}, None)

    monkeypatch.setattr(t.urllib.request, "urlopen", refuse)
    with pytest.raises(t.TransportError) as caught:
        transport._request("http://gateway/v1/chat/completions", {"x": 1})
    assert caught.value.status == 502


def test_review_http_error_row_records_the_status(review_env, monkeypatch):
    import urllib.error

    transport, reviewer, packet = review_env
    real = transport._request

    def refuse(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 502, "Bad Gateway", {}, None)

    def route(url, body=None, headers=None):
        if url.endswith("/models"):
            return {"data": [{"id": "hermes-agent"}]}, {}
        if url.endswith("/toolsets"):
            return {"data": []}, {}
        return real(url, body, headers)

    monkeypatch.setattr(transport, "_request", route)
    attestation = transport.preflight(reviewer)
    monkeypatch.setattr(t.urllib.request, "urlopen", refuse)
    with llm_ledger.attribution("review.attempt"), pytest.raises(t.TransportError):
        transport.review(reviewer, packet, "attempt-5", attestation)
    (row,) = ledger()
    assert (row.outcome, row.http_status, row.caller, row.idempotency_key) == ("error", 502, "review.attempt", "attempt-5")


def test_review_cap_refusal_records_one_refused_row_and_sends_nothing(review_env, monkeypatch):
    transport, reviewer, packet = review_env
    posts = []
    monkeypatch.setattr(transport, "_request", fake_request(reviewer, lambda: posts.append(1) or ({}, {})))
    attestation = transport.preflight(reviewer)
    monkeypatch.setattr(get_settings(), "hermes_max_message_chars", 10)
    with llm_ledger.attribution("review.attempt"), pytest.raises(t.MessageTooLarge):
        transport.review(reviewer, packet, "attempt-6", attestation)
    (row,) = ledger()
    assert (row.outcome, row.http_status, row.caller, row.idempotency_key) == ("refused", None, "review.attempt", "attempt-6")
    assert row.request_chars > 10 and row.usage_source == "none"
    assert posts == [] and llm_ledger.current_handle() is None


# --- visuals ---------------------------------------------------------------------------------------------------


def test_visuals_scenes_rows(visual_db):
    from tests.test_visuals_worker import Clock, scenes_for
    from tests.visual_fixtures import FakeComfy
    from app.services.visuals import service, worker

    def write_scenes(*args, **kwargs):
        record_row(USAGE)
        return scenes_for(*args, **kwargs)

    deps = worker.Deps(comfy=lambda: FakeComfy(), write_scenes=write_scenes, now=Clock())
    service.start_generation(visual_db.session, visual_db.proposal)
    worker.tick(visual_db.engine, deps)
    with Session(visual_db.engine) as s:
        request = s.exec(select(ProposalVisualRequest)).one()
    assert request.status == "done"
    assert_rows(ledger(), "visuals.scenes", proposal_id=visual_db.proposal.id, visual_request_id=request.id)
