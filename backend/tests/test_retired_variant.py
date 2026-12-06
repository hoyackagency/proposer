import json

import pytest
from uuid import uuid4

from northstar_auth.testing import make_plan
from sqlmodel import Session, SQLModel, select

import app.core.db as db
import app.services.proposal_writer_service as pws
from app.models import AgentRun, Campaign, WriteJob
from app.models.llm_call import LlmCall
from app.schemas.proposal_writer import ProposalDraft, ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import engine_pricing, generation_usage, write_jobs
from app.services.adversarial import revision
from app.services.document_profiles import parse_draft
from app.services.variants import registry
from app.services.variants.registry import RETIRED_VARIANT_KEYS, RetiredVariantError
from tests.settings_fixtures import http, make_proposal, seed_hoyack_settings  # noqa: F401

RETIRED = "thunderstaff_subscription"
STORED = {"overview_objectives": "o", "issues_you_face": "i", "solutions_that_define_success": "s",
          "scope_limitations": ["x"], "pricing": "### Monthly subscription\n\n$1,953.73 per month",
          "executive_summary": "e", "adversarial_estimate_notes": [], "research_plan": [],
          "subscription_pricing": {"monthly_shown": 1953.73, "term_months": 24, "setup_fee": 750.0}, "roi": None}


def attached(session, variant=RETIRED, organization_id=None, **fields):
    campaign = Campaign(name="ThunderStaff Subscription", variant=variant, organization_id=organization_id)
    session.add(campaign)
    session.commit()
    proposal = make_proposal(session, organization_id)
    proposal.campaign_ids_json = json.dumps([str(campaign.id)])
    for name, value in fields.items():
        setattr(proposal, name, value)
    session.add(proposal)
    session.commit()
    return proposal, campaign


def stored_draft(session, proposal):
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}",
                         output_json=json.dumps(STORED), model_used="m", status="completed"))
    session.commit()


@pytest.fixture
def file_engine(tmp_path, monkeypatch):
    """A file database, as tests/test_write_jobs.py builds: a job settles through sessions of its own."""
    item = db.make_engine(f"sqlite:///{tmp_path / 'retired.db'}")
    SQLModel.metadata.create_all(item)
    seed_hoyack_settings(item)
    monkeypatch.setattr(db, "engine", item)
    yield item
    item.dispose()


def test_the_registry_reports_a_retired_campaign():
    assert RETIRED_VARIANT_KEYS == frozenset({"thunderstaff_subscription"})
    retired = Campaign(name="T", variant=" thunderstaff_subscription ")
    assert registry.retired_variant_campaign([Campaign(name="A"), retired]) is retired
    assert registry.retired_variant_campaign([Campaign(name="A")]) is None
    assert registry.is_retired(RETIRED) and not registry.is_retired("hoyack_consultative") and not registry.is_retired(None)
    registry.refuse_retired_variant([])
    with pytest.raises(RetiredVariantError, match="'T' uses the retired variant 'thunderstaff_subscription'"):
        registry.refuse_retired_variant([retired])


@pytest.mark.parametrize("template", ["default", "gov"])
def test_a_write_is_refused_before_any_run_or_model_call(db_session, template):
    proposal, _ = attached(db_session, proposal_template=template)
    with pytest.raises(RetiredVariantError, match="ThunderStaff Subscription"):
        pws.run_proposal_writer(db_session, proposal.id, ProposalWriterRequest(force_llm=True))
    assert db_session.exec(select(AgentRun)).all() == [] and db_session.exec(select(LlmCall)).all() == []


def test_section_regeneration_is_refused_for_pricing_too(db_session):
    proposal, _ = attached(db_session)
    stored_draft(db_session, proposal)
    for section in ("pricing", "overview_objectives"):
        with pytest.raises(RetiredVariantError):
            pws.regenerate_proposal_section(db_session, proposal.id, ProposalSectionRegenerateRequest(section_key=section))
    assert len(db_session.exec(select(AgentRun)).all()) == 1


def test_the_three_write_routes_answer_422_with_the_refusal(http, db_session):
    proposal, campaign = attached(db_session)
    stored_draft(db_session, proposal)
    refusal = registry.RETIRED_VARIANT_REFUSAL.format(name=campaign.name, key=RETIRED)
    for path, body in (("write-proposal", {}), ("write-from-input", {"input_text": "Call notes."}),
                       ("draft/regenerate-section", {"section_key": "pricing"})):
        response = http.post(f"/api/v1/proposals/{proposal.id}/agents/{path}", json=body)
        assert (response.status_code, response.json()["detail"]) == (422, refusal), path
    assert len(db_session.exec(select(AgentRun)).all()) == 1


@pytest.mark.parametrize("kind, payload", [("write_proposal", {}), ("write_from_input", {"input_text": "Call notes."})])
def test_a_background_write_ends_as_a_failed_job_with_the_refusal(file_engine, kind, payload):
    with Session(file_engine, expire_on_commit=False) as session:
        proposal, campaign = attached(session)
        job = write_jobs.enqueue(session, proposal.id, kind, payload)
    assert write_jobs.claim_next(file_engine, 1) == job.id
    write_jobs.execute(file_engine, job.id)
    with Session(file_engine) as session:
        settled = session.get(WriteJob, job.id)
        assert settled.status == "failed" and settled.finished_at is not None and settled.agent_run_id is None
        assert settled.error == registry.RETIRED_VARIANT_REFUSAL.format(name=campaign.name, key=RETIRED)
        assert session.exec(select(AgentRun)).all() == [] and session.exec(select(LlmCall)).all() == []  # no draft
        assert write_jobs.job_active(session, proposal.id) is False  # the next write is not blocked


def test_the_standard_predicates_keep_excluding_it(db_session):
    draft = ProposalDraft.model_validate(STORED)
    proposal, _ = attached(db_session)
    assert pws._is_standard_writer_path(proposal, ProposalWriterRequest()) is False
    assert engine_pricing.standard_template(db_session, proposal, draft) is False
    assert engine_pricing.offer_applies(db_session, proposal, draft) is False
    control, _ = attached(db_session, variant="hoyack_consultative")
    assert pws._is_standard_writer_path(control, ProposalWriterRequest()) is True
    assert engine_pricing.standard_template(db_session, control, draft) is True


def test_a_stored_thunderstaff_draft_still_loads_and_is_recognised():
    draft = parse_draft(STORED)
    assert type(draft) is ProposalDraft and draft.pricing == STORED["pricing"]
    assert revision.template_of(STORED) == "thunderstaff"
    assert "thunderstaff_subscription" in engine_pricing.NON_ENGINE_GOV_VARIANTS


def test_campaign_and_offering_writes_refuse_the_retired_variant(http):
    assert http.post("/api/v1/campaigns", json={"name": "Sub", "variant": RETIRED}).status_code == 422
    plain = http.post("/api/v1/campaigns", json={"name": "Plain"}).json()
    refused = http.patch(f"/api/v1/campaigns/{plain['id']}", json={"variant": RETIRED})
    assert refused.status_code == 422 and "is retired" in refused.text
    offering = {"name": "Sub", "profile": {"key": "sub_offering"}}
    created = http.post("/api/v1/offerings", json={**offering, "variant": RETIRED})
    assert created.status_code == 422
    assert created.json()["detail"] == registry.RETIRED_VARIANT_WRITE_REFUSAL.format(key=RETIRED)
    assert http.post("/api/v1/offerings", json=offering).status_code == 201
    assert http.patch("/api/v1/offerings/sub_offering", json={"variant": RETIRED}).status_code == 422


def test_stored_retired_rows_still_read_and_edit(http, db_session):
    row = Campaign(name="ThunderStaff Subscription", variant=RETIRED, thunderstaff_defaults_json='{"setup_fee": 750}')
    legacy = Campaign(name="Legacy", variant=RETIRED, kind="offering", offering_key="legacy_sub")
    db_session.add_all([row, legacy])
    db_session.commit()
    listed = {c["name"]: c for c in http.get("/api/v1/campaigns").json()}
    assert listed["ThunderStaff Subscription"]["variant"] == RETIRED
    assert listed["ThunderStaff Subscription"]["thunderstaff_defaults_json"] == '{"setup_fee": 750}'  # inert, still served
    assert http.get("/api/v1/offerings/legacy_sub").json()["variant"] == RETIRED
    assert http.patch(f"/api/v1/campaigns/{row.id}", json={"is_active": False}).status_code == 200
    assert http.patch(f"/api/v1/campaigns/{row.id}", json={"variant": "hoyack_consultative"}).json()["variant"] == "hoyack_consultative"


def test_a_retired_write_from_input_is_refused_before_the_planning_chain(file_engine, monkeypatch):
    """The refusal comes before the offering's planning chain: no documents, engine run or model call is spent."""
    import app.services.offering_planning_chain as chain_module

    def chain_must_not_run(*args, **kwargs):
        raise AssertionError("the planning chain ran for a retired-variant write")

    monkeypatch.setattr(chain_module, "run_planning_chain", chain_must_not_run)
    with Session(file_engine, expire_on_commit=False) as session:
        proposal, campaign = attached(session)
        planning = {"enabled": True, "document_profile": "software_development", "kinds": ["scope_of_work"],
                    "methodology": "story_points", "max_block_hours": 100, "generate": "before_write"}
        offering = Campaign(name="Greenfield", kind="offering", offering_key="greenfield",
                            planning_json=json.dumps(planning))
        session.add(offering)
        session.commit()
        proposal.offering_id = offering.id
        session.add(proposal)
        session.commit()
        job = write_jobs.enqueue(session, proposal.id, "write_from_input", {"input_text": "Call notes."})
    assert write_jobs.claim_next(file_engine, 1) == job.id
    write_jobs.execute(file_engine, job.id)
    with Session(file_engine) as session:
        settled = session.get(WriteJob, job.id)
        assert settled.status == "failed"
        assert settled.error == registry.RETIRED_VARIANT_REFUSAL.format(name=campaign.name, key=RETIRED)
        assert session.exec(select(AgentRun)).all() == [] and session.exec(select(LlmCall)).all() == []


# --- a refusal holds and consumes no generation (NRST-121): the plan's count is the same after it ------------------

ACME = uuid4()


@pytest.fixture
def one_generation_plan(monkeypatch):
    """The organization's plan allows one proposal and one revision: a slot a refusal held or counted would show."""
    plan = make_plan(**{generation_usage.PROPOSALS: 1, generation_usage.REVISIONS: 1})
    monkeypatch.setattr(generation_usage, "_plan", lambda organization_id: plan)


def _meter(session):
    usage = generation_usage.usage_for(session, ACME)
    held = session.exec(select(WriteJob).where(WriteJob.status == "reserved")).all()
    return usage.used, usage.in_progress, usage.proposals.used, usage.proposals.in_progress, len(held)


def test_a_refused_synchronous_write_neither_holds_nor_counts_a_generation(http, db_session, one_generation_plan):
    seed_hoyack_settings(db_session, ACME)
    proposal, campaign = attached(db_session, organization_id=ACME, billing_rate_override=125)
    stored_draft(db_session, proposal)
    proposal_id, refusal = proposal.id, registry.RETIRED_VARIANT_REFUSAL.format(name=campaign.name, key=RETIRED)
    before = _meter(db_session)
    for path, body in (("write-proposal", {}), ("write-from-input", {"input_text": "Call notes."}),
                       ("draft/regenerate-section", {"section_key": "pricing"}),
                       ("write-proposal", {}), ("write-from-input", {"input_text": "Call notes."})):
        response = http.post(f"/api/v1/proposals/{proposal_id}/agents/{path}", json=body)
        # 422, never 402: the one place the plan has was not held by the earlier refusals.
        assert (response.status_code, response.json()["detail"]) == (422, refusal), path
        assert _meter(db_session) == before, path
    assert db_session.exec(select(generation_usage.GenerationUsage)).all() == []


@pytest.mark.parametrize("kind, payload", [("write_proposal", {}), ("write_from_input", {"input_text": "Call notes."})])
def test_a_refused_background_write_neither_holds_nor_counts_a_generation(file_engine, one_generation_plan, kind, payload):
    with Session(file_engine, expire_on_commit=False) as session:
        seed_hoyack_settings(session, ACME)
        proposal, campaign = attached(session, organization_id=ACME, billing_rate_override=125)
        proposal_id = proposal.id
        before = _meter(session)
        job = write_jobs.enqueue(session, proposal_id, kind, payload)
        job_id = job.id
        assert _meter(session)[1] == 1  # queued: in progress, as for any write
    assert write_jobs.claim_next(file_engine, 1) == job_id
    write_jobs.execute(file_engine, job_id)
    with Session(file_engine) as session:
        assert session.get(WriteJob, job_id).status == "failed"
        assert _meter(session) == before  # the failed job's place is given back, and nothing was recorded
        write_jobs.enqueue(session, proposal_id, kind, payload)  # the plan's one place is free: not a 402
