"""One billing-rate resolver (Unified Settings step 5, spec 7.4): request override, then the proposal's override, then
the client's rate, then the organization default; with none of them the write is refused, naming the setting."""

import json
import uuid

import pytest
from sqlmodel import Session, select

import app.services.proposal_writer_service as pws
from app.models import AgentRun, Client, Proposal, WriteJob
from app.schemas.planning import PlanningProposalPricingRequest, PlanningScopeInputs
from app.schemas.proposal_writer import PricingCostModel, ProposalWriterRequest
from app.services import write_jobs
from app.services.commercial import (
    BILLING_RATE_MISSING, BillingRateMissing, billing_rate_for, plain_number, resolve_billing_rate,
)
from app.services.pricing.planning import PlanningPricingError
from tests.settings_fixtures import ACME, HOYACK_SETTINGS, make_proposal, with_commercial
from tests.settings_fixtures import http, owner_client, signed_in  # noqa: F401


def test_order_is_request_proposal_client_then_default():
    c = HOYACK_SETTINGS.commercial
    assert resolve_billing_rate(c, Client(billing_rate=175), Proposal(billing_rate_override=160), 150) == 150
    assert resolve_billing_rate(c, Client(billing_rate=175), Proposal(billing_rate_override=160)) == 160
    assert resolve_billing_rate(c, Client(billing_rate=175), Proposal()) == 175
    assert resolve_billing_rate(c, Client(billing_rate=None), Proposal()) == 125


@pytest.mark.parametrize(("override", "own", "client", "workspace", "rate"), [
    (None, None, None, 0, 0), (None, None, 0, 125, 0), (None, 0, 175, 125, 0), (0, 160, 175, 125, 0),  # 0 at each level
    (None, None, 175, 0, 175), (None, 160, 0, 0, 160), (90, 0, 0, 0, 90),  # a rate above a level at 0
])
def test_zero_is_an_answer_and_only_an_empty_rate_passes_on(override, own, client, workspace, rate):
    c = HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": workspace})
    assert resolve_billing_rate(c, Client(billing_rate=client), Proposal(billing_rate_override=own), override) == rate


def test_no_client_and_no_proposal_use_the_default():
    assert resolve_billing_rate(HOYACK_SETTINGS.commercial, None, None) == 125


def test_nothing_resolves_is_refused_naming_the_setting():
    c = HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": None})
    with pytest.raises(BillingRateMissing) as err:
        resolve_billing_rate(c, Client(billing_rate=None), Proposal())
    assert str(err.value) == BILLING_RATE_MISSING and "Default billing rate".lower() in str(err.value).lower()
    assert isinstance(err.value, PlanningPricingError)


def test_the_rate_is_read_from_the_proposals_organization(db_session):
    proposal = make_proposal(db_session, ACME)
    client = db_session.get(Client, proposal.client_id)
    client.billing_rate = None
    with_commercial(db_session, ACME, default_billing_rate=140)
    assert billing_rate_for(db_session, client, proposal) == 140
    assert billing_rate_for(db_session, client, make_proposal(db_session, None)) == 125  # the null row


def test_plain_number():
    assert plain_number(125.0) == 125 and isinstance(plain_number(125.0), int)
    assert plain_number(162.5) == 162.5


def _rateless_proposal(session: Session, organization_id=None, **fields) -> Proposal:
    proposal = make_proposal(session, organization_id)
    client = session.get(Client, proposal.client_id)
    client.billing_rate = None
    session.add(client)
    for name, value in fields.items():
        setattr(proposal, name, value)
    session.add(proposal)
    session.commit()
    return proposal


def test_planning_and_gov_use_the_same_default(db_session, monkeypatch):  # was a refusal; now the org default
    from app.services import gov_writer_service as gov
    from app.services.pricing_service import create_planning_pricing

    proposal = _rateless_proposal(db_session)
    scope = PlanningScopeInputs(engagement_kind="greenfield", functional_areas=2, has_ux=False, rationale="Synthetic")
    record = create_planning_pricing(db_session, proposal, PlanningProposalPricingRequest(scope=scope))
    assert json.loads(record.value_outputs_json)["billing_rate"] == 125

    gov_proposal = _rateless_proposal(db_session, proposal_template="gov")
    estimate = PricingCostModel.model_validate({"milestones": [{"milestone": "M1", "scope": "All", "hours": 10, "estimate": 0}]})
    prompts = []
    monkeypatch.setattr(gov, "_call_json", lambda prompt, *a, **k: prompts.append(prompt) or estimate)
    client = db_session.get(Client, gov_proposal.client_id)
    price, _, _, _ = gov._price(db_session, gov_proposal, client, [], [], None,
                                ProposalWriterRequest(pricing_method="t_and_m"), {})
    assert "$1,250.00" in json.dumps(price.table.rows) and "$125.00 / hour" in json.dumps(price.table.rows)
    assert "Billing rate: 125.0." in prompts[0]


def test_gov_pricing_without_a_rate_is_refused_with_the_message(db_session, monkeypatch):
    from app.services import gov_writer_service as gov

    with_commercial(db_session, default_billing_rate=None)
    proposal = _rateless_proposal(db_session, proposal_template="gov")
    monkeypatch.setattr(gov, "_call_json", lambda *a, **k: pytest.fail("gov.cost was called"))
    with pytest.raises(BillingRateMissing, match="Settings, under Proposals, Commercial"):
        gov._price(db_session, proposal, db_session.get(Client, proposal.client_id), [], [], None,
                   ProposalWriterRequest(pricing_method="t_and_m"), {})


def test_sync_write_without_a_rate_answers_422(owner_client, db_session, monkeypatch):
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: pytest.fail("the writer ran"))
    with_commercial(db_session, ACME, default_billing_rate=None)
    proposal = _rateless_proposal(db_session, ACME)
    for path, body in (("write-proposal", {}), ("write-from-input", {"input_text": "Notes."})):
        response = owner_client.post(f"/api/v1/proposals/{proposal.id}/agents/{path}", json=body)
        assert response.status_code == 422, (path, response.text)
        assert response.json()["detail"] == BILLING_RATE_MISSING
    db_session.expire_all()
    assert db_session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all() == []


def test_planning_write_without_a_rate_answers_422(owner_client, db_session, monkeypatch):
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: pytest.fail("the writer ran"))
    with_commercial(db_session, ACME, default_billing_rate=None)
    proposal = _rateless_proposal(db_session, ACME)
    response = owner_client.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal",
                                 json={"engagement_kind": "greenfield"})
    assert response.status_code == 422 and response.json()["detail"] == BILLING_RATE_MISSING
    db_session.expire_all()
    assert db_session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all() == []


def test_background_write_without_a_rate_fails_the_job_with_the_message(owner_client, db_session):
    import app.core.db as db

    with_commercial(db_session, ACME, default_billing_rate=None)
    proposal = _rateless_proposal(db_session, ACME)
    response = owner_client.post(f"/api/v1/proposals/{proposal.id}/agents/write-proposal?background=true", json={})
    assert response.status_code == 202, response.text
    job_id = write_jobs.claim_next(db.engine, 1)
    assert str(job_id) == response.json()["id"]
    write_jobs.execute(db.engine, job_id)
    db_session.expire_all()
    job = db_session.get(WriteJob, job_id)
    assert job.status == "failed" and job.error == BILLING_RATE_MISSING
    assert db_session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all() == []


def test_sales_handoff_without_a_rate_is_refused_before_anything_is_made(engine_api):
    """A workspace with no default billing rate (a new client workspace starts with none) refuses a Sales handoff
    whose prospect has no client rate, with 422 and the message, and makes no client, proposal, handoff or job: the
    draft would fail at once while the prospect waits. Sales-Funnel-Hub keeps the delivery, shows it failed to the
    owner and retries it; the same delivery is accepted once the owner sets the rate. No rate is ever invented."""
    from app.models import SalesFunnelHandoff
    from tests import test_sales_funnel as funnel

    api, engine = engine_api
    with Session(engine) as session:
        with_commercial(session, funnel.ORGANIZATION_ID, default_billing_rate=None)
    body = funnel.brief()
    response = funnel.receive(api, body)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == BILLING_RATE_MISSING
    with Session(engine) as session:
        for model in (Client, Proposal, SalesFunnelHandoff, WriteJob):
            assert session.exec(select(model)).all() == [], model.__name__

    with Session(engine) as session:
        with_commercial(session, funnel.ORGANIZATION_ID, default_billing_rate=140)
    retried = funnel.receive(api, body)
    assert retried.status_code == 202, retried.text
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(retried.json()["writeJobId"]))
        assert job is not None and job.status == "queued"


def test_sales_handoff_for_a_prospect_whose_client_has_a_rate_needs_no_default(engine_api):
    """A returning prospect's client rate applies, so the workspace default is not needed."""
    from tests import test_sales_funnel as funnel

    api, engine = engine_api
    funnel.rated(engine)
    first = funnel.receive(api, funnel.brief(revision=1), idempotency_key="rev-1")
    assert first.status_code == 202, first.text
    with Session(engine) as session:
        client = session.get(Client, session.get(Proposal, uuid.UUID(first.json()["proposalId"])).client_id)
        client.billing_rate = 150
        session.add(client)
        session.commit()
        with_commercial(session, funnel.ORGANIZATION_ID, default_billing_rate=None)
    second = funnel.receive(api, funnel.brief(revision=2), idempotency_key="rev-2")
    assert second.status_code == 202, second.text


@pytest.fixture
def engine_api(tmp_path, monkeypatch):
    """tests/test_sales_funnel.py's file engine and signed client, seeded with the Hoyack settings."""
    from fastapi.testclient import TestClient
    from sqlmodel import SQLModel

    import app.core.db as db
    from app.api.deps import get_session
    from app.core.config import get_settings
    from app.main import app
    from tests import test_sales_funnel as funnel
    from tests.settings_fixtures import seed_hoyack_settings

    engine = db.make_engine(f"sqlite:///{tmp_path / 'handoff.db'}")
    SQLModel.metadata.create_all(engine)
    seed_hoyack_settings(engine)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", funnel.SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", funnel.ORGANIZATION_ID)

    def session():
        with Session(engine) as item:
            yield item

    app.dependency_overrides[get_session] = session
    try:
        yield TestClient(app), engine
    finally:
        app.dependency_overrides.pop(get_session, None)
        engine.dispose()


def _captured_pricing_prompts(db_session, monkeypatch, client_rate):
    from tests.test_fixed_price_pricing import captured_tasks

    request = ProposalWriterRequest(pricing_method="t_and_m")
    prop, client, tasks = captured_tasks(db_session, monkeypatch, request)
    client.billing_rate = client_rate
    db_session.add(client)
    db_session.commit()
    pws._run_writer_tasks(prop, client, [], None, request, session=db_session)
    return tasks["pricing"]


def test_pricing_prompt_names_the_resolved_rate(db_session, monkeypatch):
    prompt = _captured_pricing_prompts(db_session, monkeypatch, None)
    assert "If absent, use 125. " in prompt and "125.0" not in prompt.split("If absent")[1][:20]
    assert "If absent, use 175. " in _captured_pricing_prompts(db_session, monkeypatch, 175)


def test_pricing_section_prompt_names_the_resolved_rate(db_session, monkeypatch):
    from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, seed, writer_draft

    prop = seed(db_session)
    client = db_session.get(Client, prop.client_id)
    client.billing_rate = None
    db_session.add(client)
    db_session.commit()
    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: FIXED_SETTINGS)
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws, "_prepare_hermes", lambda *a: None)
    seen = []

    def run(profile, specs, **kw):
        seen.extend(spec.description for spec in specs)
        raise RuntimeError("stop after the prompt")

    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    with pytest.raises(RuntimeError):
        pws._run_pricing_modeler(prop, client, [], None, writer_draft(), ProposalWriterRequest(), session=db_session)
    assert "If absent, use 125. " in seen[0]


def test_no_fallback_draft_is_saved_when_no_rate_resolves(db_session, monkeypatch):
    monkeypatch.setattr(pws, "_run_writer_tasks", lambda *a, **k: pytest.fail("the writer ran"))
    with_commercial(db_session, default_billing_rate=None)
    proposal = _rateless_proposal(db_session)
    with pytest.raises(BillingRateMissing):
        pws.run_proposal_writer(db_session, proposal.id, ProposalWriterRequest(force_llm=False))
    assert db_session.exec(select(AgentRun).where(AgentRun.model_used == "deterministic-fallback")).all() == []
    assert db_session.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all() == []
