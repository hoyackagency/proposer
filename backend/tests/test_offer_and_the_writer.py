"""An engine offer and the writer in a client workspace: the way out of an out-of-date offer works, and a rate sent with a
write that the offer would ignore is answered in plain words. No live model calls."""

import json
from types import SimpleNamespace

import pytest
from sqlmodel import Session, select

import app.services.proposal_writer_service as pws
from app.models import AgentRun, PricingModel, Proposal, QARecord, WriteJob
from app.schemas.proposal_writer import ProposalDraft, ProposalDraftUpdate, ProposalSectionRegenerateRequest
from app.services import engine_pricing, write_jobs
from app.services.commercial import PRICES_NOT_SHOWN
from app.services.engine_runs import service
from app.services.export_check.model import ExportBlocked
from tests.settings_fixtures import ACME, CLIENT_ORG, http, make_proposal, person, seed_hoyack_settings, signed_in  # noqa: F401
from tests.test_engine_firm_rate import (  # noqa: F401
    chain, drafted, engine, export, firm, offered, old_offer, plan_replies, scripted, set_rates, sign_in_on, stale_ids,
)
from tests.test_exhibits_writer import FAKE_LLM, FIXED_SETTINGS, writer_draft
from tests.test_firm_rate_wins import reply_at_125


@pytest.fixture
def ai(monkeypatch):
    """The writer's model steps, answered at the AI's own $125 an hour; ai["fails"] = True takes the model away."""
    state = {"fails": False}

    def run(profile, specs, **_options):
        if state["fails"]:
            raise RuntimeError("the model is away")
        answers = {"estimate": "Facts.", "pricing": reply_at_125(), "writer": writer_draft().model_dump_json()}
        return {spec.name: answers[spec.name] for spec in specs}

    monkeypatch.setattr(pws, "_active_agent_settings", lambda *a: dict(FIXED_SETTINGS))
    monkeypatch.setattr(pws, "_resolve_llm_config", lambda *a, **k: dict(FAKE_LLM))
    monkeypatch.setattr(pws.llm_tasks, "run_sequence", run)
    return state


def regenerate(engine, proposal_id, section="pricing") -> ProposalDraft:  # noqa: F811
    with Session(engine) as session:
        run = pws.regenerate_proposal_section(session, proposal_id, ProposalSectionRegenerateRequest(section_key=section))
        return ProposalDraft.model_validate_json(run.output_json)


def clear(engine, proposal_id) -> None:  # noqa: F811
    with Session(engine) as session:
        service.clear_offer(session, proposal_id)


# Clearing an out-of-date offer and regenerating Pricing

@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("typed", [0, 130])
@pytest.mark.parametrize("kind", ["new", "old"])
def test_clearing_the_offer_and_regenerating_pricing_exports_again(engine, firm, old_offer, drafted, ai, kind, typed, fails):  # noqa: F811
    proposal = firm(client=100) if kind == "new" else old_offer()
    if kind == "new":
        chain(engine, proposal)
    drafted(proposal)
    set_rates(engine, proposal.id, proposal=typed)
    clear(engine, proposal.id)
    with pytest.raises(ExportBlocked) as caught:
        export(engine, proposal.id)
    assert stale_ids(caught), "the draft still holds the offer's price"
    ai["fails"] = fails
    assert regenerate(engine, proposal.id).engine_run_id is None
    text = export(engine, proposal.id)
    if typed:
        assert "$130/hr" in text and (fails or "$15,600" in text)
    else:
        assert PRICES_NOT_SHOWN in text and "$" not in text


def test_an_out_of_date_offer_that_is_still_set_keeps_stopping_the_export(engine, firm, drafted, ai):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    drafted(proposal)
    set_rates(engine, proposal.id, proposal=0)
    regenerate(engine, proposal.id)
    with pytest.raises(ExportBlocked) as caught:
        export(engine, proposal.id)
    assert "is now 0" in stale_ids(caught)[0]


def in_the_meantime(monkeypatch, happens):
    """`happens` in a second request while the model works out the new Pricing."""
    real = pws._run_pricing_modeler

    def slow(*args, **kwargs):
        happens()
        return real(*args, **kwargs)

    monkeypatch.setattr(pws, "_run_pricing_modeler", slow)


@pytest.mark.parametrize("fails", [False, True])
def test_an_edit_saved_while_pricing_is_written_stays(engine, firm, drafted, ai, monkeypatch, fails):  # noqa: F811
    """17-18: Pricing takes about a minute, and the page stays open for edits. The edit was lost without a word."""
    proposal = firm(client=100)
    chain(engine, proposal)
    drafted(proposal)
    clear(engine, proposal_id := proposal.id)
    ai["fails"], saved = fails, []

    def edit():
        with Session(engine) as other:
            saved.append(pws.update_latest_proposal_draft(other, proposal_id, ProposalDraftUpdate(
                executive_summary="Dear Acme, this was typed meanwhile.")).id)

    in_the_meantime(monkeypatch, edit)
    draft = regenerate(engine, proposal_id)
    assert draft.executive_summary.startswith("Dear Acme, this was typed meanwhile.")
    with Session(engine) as session:
        latest = pws._latest_writer_run(session, proposal_id)
        assert ProposalDraft.model_validate_json(latest.output_json) == draft and latest.status == "section-regenerated"
        assert json.loads(latest.input_json)["regenerated_from_run_id"] == str(saved[0])
        assert draft.pricing_model is not None and draft.pricing


def test_a_new_pricing_is_not_saved_over_a_proposal_that_is_being_written_again(engine, firm, drafted, ai, monkeypatch):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    drafted(proposal)
    clear(engine, proposal_id := proposal.id)

    def write():
        with Session(engine) as other:
            other.add(AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", input_json="{}", output_json="{}",
                               model_used="pending", status="running"))
            other.commit()

    in_the_meantime(monkeypatch, write)
    with pytest.raises(engine_pricing.ConflictError, match="is being written again"):
        regenerate(engine, proposal_id)
    with Session(engine) as session:
        assert pws._latest_writer_run(session, proposal_id).status == "running"
        assert not [row for row in session.exec(select(PricingModel)) if row.model_type == "ai_cost_model"]


@pytest.mark.parametrize("bid, way_out", [
    (False, "clear the offer and regenerate Pricing, or enter an hourly rate, run the estimate again and choose its new price"),
    (True, "enter an hourly rate, run the estimate again and choose its new price, or clear the offer and give each price item an amount"),
])
def test_a_typed_zero_names_a_way_out_that_works(engine, firm, bid, way_out):  # noqa: F811
    """A bid needs its price schedule: without a rate its Pricing cannot be regenerated."""
    proposal = firm(client=100)
    chain(engine, proposal)
    set_rates(engine, proposal.id, proposal=0)
    with Session(engine) as session:
        if bid:
            session.get(Proposal, proposal.id).proposal_template = "gov"
            session.commit()
        assert offered(session, proposal.id)[1].endswith(way_out)


# A rate sent with a write that the offer would ignore

def job(engine, proposal_id, **payload) -> tuple:  # noqa: F811
    with Session(engine) as session:
        job_id = write_jobs.enqueue(session, proposal_id, "write_from_input", {"input_text": "Portal notes.", **payload}).id
    assert write_jobs.claim_next(engine, 1) == job_id
    write_jobs.execute(engine, job_id)
    with Session(engine) as session:
        done = session.get(WriteJob, job_id)
        return done.status, done.error


@pytest.mark.parametrize("kind, was", [("new", "at $100 an hour"), ("old", "without your hourly rate")])
def test_a_rate_sent_against_an_offer_is_answered_in_plain_words(engine, firm, old_offer, ai, kind, was):  # noqa: F811
    proposal = firm(client=100) if kind == "new" else old_offer()
    if kind == "new":
        chain(engine, proposal)
    status, error = job(engine, proposal.id, billing_rate_override=130)
    assert status == "failed" and error == (
        f"This proposal takes its price from its offer, which was worked out {was}, so the $130 an hour sent with this "
        "write would change nothing. Leave the rate out to keep the offer's price, or clear the offer to use $130.")
    clear(engine, proposal.id)
    assert job(engine, proposal.id, billing_rate_override=130) == ("completed", None)
    with Session(engine) as session:
        draft = ProposalDraft.model_validate_json(pws._latest_writer_run(session, proposal.id).output_json)
    assert (draft.pricing_model.billing_rate, draft.pricing_model.total_budget) == (130, 15600)


@pytest.mark.parametrize("sent", [None, 100, 0])
def test_a_write_that_agrees_with_the_offer_goes_on(engine, firm, ai, sent):  # noqa: F811
    """At 0 too: the price of a chosen offer is never hidden (17-10)."""
    proposal = firm(client=100)
    chain(engine, proposal)
    assert job(engine, proposal.id, **({} if sent is None else {"billing_rate_override": sent}))[0] == "completed"
    with Session(engine) as session:
        assert ProposalDraft.model_validate_json(pws._latest_writer_run(session, proposal.id).output_json).engine_run_id


def test_the_internal_workspace_writes_on_as_before(engine, firm, ai):  # noqa: F811
    proposal = firm(proposal=100, org=ACME)
    chain(engine, proposal)
    assert job(engine, proposal.id, billing_rate_override=130)[0] == "completed"


@pytest.mark.parametrize("path, body", [("write-proposal", {}), ("write-from-input", {"input_text": "Portal notes."})])
@pytest.mark.parametrize("background", ["true", "false"])
def test_the_routes_refuse_it_before_anything_is_saved(signed_in, db_session, monkeypatch, path, body, background):  # noqa: F811
    seed_hoyack_settings(db_session, CLIENT_ORG)
    proposal = make_proposal(db_session, CLIENT_ORG)
    monkeypatch.setattr(engine_pricing, "offer_status", lambda *a: (SimpleNamespace(approved_rate="100", delivery_blocks=None), None))
    http_client = signed_in(person("owner", CLIENT_ORG))
    answer = http_client.post(f"/api/v1/proposals/{proposal.id}/agents/{path}?background={background}",
                              json={**body, "billing_rate_override": 130})
    assert answer.status_code == 409 and "the $130 an hour sent with this write would change nothing" in answer.json()["detail"]
    assert db_session.exec(select(WriteJob)).all() == [] and db_session.exec(select(QARecord)).all() == []
