"""An engine offer and the writer in a client workspace: the way out of an out-of-date offer works, and a rate sent with a
write that the offer would ignore is answered in plain words. No live model calls."""

import json

import pytest
from sqlmodel import Session

import app.services.proposal_writer_service as pws
from app.models import Client, Proposal
from app.schemas.proposal_writer import ProposalDraft, ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services.commercial import PRICES_NOT_SHOWN
from app.services.engine_runs import service
from app.services.export_check.model import ExportBlocked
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
