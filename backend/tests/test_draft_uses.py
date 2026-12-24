"""What the written draft holds (GET /proposals/{id}, `draft_uses`), against the text the next export prints. No live model
calls."""
import json
from decimal import Decimal
from uuid import uuid4

import pytest

import app.services.document_service as docs
import app.services.proposal_writer_service as pws
from app.models import AgentRun, Client
from app.schemas.org_settings import PhoneLine, SignatureBlock
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal import DraftUse
from app.schemas.proposal_writer import ProposalDraft, ProposalDraftUpdate
from app.services import commercial, defaults_snapshot, draft_uses as service
from app.services.draft_uses import (BID_PRICES, ITEMS_SHOWN, ITEMS_TERMS, MARKETPLACE_TERMS, NO_BID_TERMS, NO_BLOCK, NO_SIGNER,
                                     NO_TERMS_SHOWN, NOT_SHOWN, draft_uses)
from app.services.engine_runs import service as engine_runs
from app.services.settings_store import get_org_settings, write_group
from tests.engine_run_fixtures import synthetic_input
from tests.settings_fixtures import _TEST_ACTOR
from tests.test_engine_pricing_gov import offer as gov_offer
from tests.test_engine_pricing_standard import bound, fee, offered, stamp  # noqa: F401
from tests.test_fixed_price_pricing import milestones
from tests.test_gov import generate, seed, session  # noqa: F401
from tests.test_msa_2026 import api  # noqa: F401
from tests.test_prices_hidden_documents import items
from tests.test_prices_hidden_end_to_end import job  # noqa: F401
from tests.test_prices_hidden_writer import priced_reply, regenerate, workspace, write, writer  # noqa: F401

HOURLY = "20% in advance (hourly)."


def exported(s, proposal, out) -> str:
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=out)
    return (out / record.storage_key).read_text(encoding="utf-8")


def reply_at(rate: float) -> str:
    """The model's answer, priced at this rate."""
    work = [{**milestone, "estimate": milestone["hours"] * rate} for milestone in milestones(24, 16)]
    return priced_reply(milestones=work, billing_rate=rate, total_budget=40 * rate, term_months=round(40 * rate / 500))


def same(value, new=None) -> DraftUse:
    return DraftUse(value=value, new_drafts_use=new)


def sign(s, name: str | None, organization_id=None) -> None:
    """The workspace's signer; the one before it stays in the history, as the settings page keeps it."""
    block = name and SignatureBlock(name=name, title="Owner", email=None, phones=[PhoneLine(number="(207) 555-0142", label="Office")],
                                    scheduling_url=None)
    current = get_org_settings(s, organization_id).identity
    history = [*current.signature_history, *([current.signature] if current.signature else [])]
    write_group(s, organization_id, "identity", current.model_copy(update={"signature": block or None, "signature_history": history}),
                expected_version=None, actor=_TEST_ACTOR)


# The prices and the payment

@pytest.mark.parametrize("method, words, row, later, again, terms", [
    ("t_and_m", "$150 an hour", "| Blended billing rate | $150/hr |", "$175 an hour", "$175 an hour", HOURLY),
    ("fixed_price", "A fixed price of $6,000, at $150 an hour", "| Fixed price | $6,000 |", "A fixed price at $175 an hour",
     "A fixed price of $7,000, at $175 an hour", "20% deposit, then 30 days (fixed price)."),
    ("subscription", "$500 a month for 12 months, at $150 an hour", "| Monthly fee | $500/month for 12 months |",
     "A monthly fee at $175 an hour", "$583 a month for 12 months, at $175 an hour", "$500 a month for 12 months. Due in 15 days."),
])
def test_a_draft_keeps_its_price_and_a_new_rate_says_so(job, workspace, writer, method, words, row, later, again, terms):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    proposal.pricing_method = method
    s.commit()
    write(s, proposal)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(words), same(terms))
    text = exported(s, proposal, out)
    assert row in text and "$150/hr" in text

    workspace(175)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(words, later), same(terms))
    assert row in exported(s, proposal, out)
    writer[3].append(reply_at(175))
    regenerate(s, proposal, "pricing")
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(again), same(terms.replace("$500", "$583.33")))  # the plan is kept: $7,000 over the same 12 months
    text = exported(s, proposal, out)
    assert "$175/hr" in text and "$150/hr" not in text and row not in text


@pytest.mark.parametrize("level", ["client", "proposal"])
def test_a_rate_of_the_client_or_the_proposal_follows_a_regenerated_pricing(job, workspace, writer, level):  # noqa: F811
    s, proposal, out = job
    workspace(150)

    def set_rate(rate):
        (s.get(Client, proposal.client_id) if level == "client" else proposal).__setattr__(
            "billing_rate" if level == "client" else "billing_rate_override", rate)
        s.commit()
        writer[3].append(reply_at(rate))

    set_rate(90)
    write(s, proposal, pricing_method="t_and_m")
    assert draft_uses(s, proposal).prices == same("$90 an hour")
    set_rate(162.5)
    assert draft_uses(s, proposal).prices == same("$90 an hour", "$162.50 an hour")
    assert "$90/hr" in exported(s, proposal, out)
    regenerate(s, proposal, "pricing")
    assert draft_uses(s, proposal).prices == same("$162.50 an hour")
    text = exported(s, proposal, out)
    assert "$162.50/hr" in text and "$90" not in text


def test_a_hidden_price_shows_no_figure_and_a_rate_brings_it_back(job, workspace):  # noqa: F811
    s, proposal, out = job
    write(s, proposal)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(NOT_SHOWN), same(NO_TERMS_SHOWN))
    assert "$" not in uses.model_dump_json() and "$" not in exported(s, proposal, out)
    workspace(150)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(NOT_SHOWN, "$150 an hour"), same(NO_TERMS_SHOWN, HOURLY))
    assert commercial.PRICES_NOT_SHOWN in exported(s, proposal, out)
    regenerate(s, proposal, "pricing")
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same("$150 an hour"), same(HOURLY))
    workspace(0)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same("$150 an hour", NOT_SHOWN), same(HOURLY, NO_TERMS_SHOWN))


def test_terms_of_the_proposal_and_a_new_method_are_told_beside_the_drafts(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    write(s, proposal)
    proposal.payment_terms_json = PaymentTerms(type="deposit_monthly", advance_percent=35, net_days=1).model_dump_json()
    s.commit()
    assert draft_uses(s, proposal).payment == same(HOURLY, "35% in advance (hourly). Due in 1 day.")
    regenerate(s, proposal, "pricing")
    assert draft_uses(s, proposal).payment == same("35% in advance (hourly). Due in 1 day.")
    assert "invoice 35% of the approved project budget" in exported(s, proposal, out)
    proposal.payment_terms_json, proposal.pricing_method = None, "subscription"
    s.commit()
    uses = draft_uses(s, proposal)
    assert uses.prices == same("$150 an hour", "A monthly fee at $150 an hour")
    assert uses.payment.new_drafts_use == "A monthly fee. Due in 15 days."
    proposal.payment_terms_json = PaymentTerms(type="monthly_fee", monthly_amount=700, term_months=1).model_dump_json()
    s.commit()
    assert draft_uses(s, proposal).payment.new_drafts_use == "$700 a month for 1 month."


def test_words_edited_by_hand_are_followed_or_left_out(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    pricing = write(s, proposal).pricing
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing=pricing.replace("$150/hr", "$140/hr")))
    assert draft_uses(s, proposal).prices == same("$140 an hour", "$150 an hour") and "$140/hr" in exported(s, proposal, out)
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(
        pricing="We agree the price by phone.\n\nPayment terms: on a handshake."))
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same(None), same(None))


@pytest.mark.parametrize("method, own, edited", [
    ("t_and_m", "Hoyack will invoice 20% of the approved project budget up front as a project deposit.",
     "Hoyack will invoice a 35% deposit before work starts."),
    ("t_and_m", "Hoyack will invoice 20% of the approved project budget up front as a project deposit.",
     "The first $2,000 is due when we begin."),
    ("fixed_price", "invoice 20% of the approved project budget", "invoice 35 percent of the approved project budget"),
])
def test_a_deposit_in_other_words_is_never_called_none(job, workspace, method, own, edited):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    pricing = write(s, proposal, pricing_method=method).pricing
    assert own in pricing
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing=pricing.replace(own, edited)))
    assert draft_uses(s, proposal).payment == same(None) and edited in exported(s, proposal, out)


@pytest.mark.parametrize("terms, words", [
    (dict(type="deposit_monthly", net_days=15, monthly_ceiling=5000, review_days=5), "Nothing in advance (hourly). Due in 15 days."),
    (dict(type="substantial_completion", net_days=20), "When the work is substantially complete. Due in 20 days."),
    (dict(type="net", net_days=45, review_days=5), "No deposit, 45 days (fixed price)."),
    (dict(type="upwork_escrow"), "Each milestone is paid through escrow."),
    (dict(type="monthly_fee", monthly_amount=500, term_months=12), "$500 a month for 12 months."),
])
def test_our_own_sentences_without_a_deposit_are_read(terms, words):
    sentence = pws._structured_payment_terms(PaymentTerms(**{"advance_percent": 0, **terms})).replace("Upwork escrow", "escrow")
    assert service._printed_terms(sentence) == words


def test_our_sentence_that_refuses_a_deposit_is_read():
    sentence, _ = pws._constraint_terms("No deposit. Payment due 30 days after substantial completion.")
    assert "not invoice a project deposit" in sentence
    assert service._printed_terms(sentence) == "When the work is substantially complete. Due in 30 days."


@pytest.mark.parametrize("method, own, edited", [
    ("fixed_price", "| Fixed price | $6,000 |", "| Fixed price | $5,500 plus travel |"),
    ("subscription", "| Monthly fee | $500/month for 12 months |", "| Monthly fee | $500 or less |"),
])
def test_a_price_row_put_into_words_is_not_read_past(job, workspace, method, own, edited):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    pricing = write(s, proposal, pricing_method=method).pricing
    assert own in pricing
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(pricing=pricing.replace(own, edited)))
    assert draft_uses(s, proposal).prices == same(None) and edited in exported(s, proposal, out)


def test_hidden_prices_beside_quote_items_say_what_the_file_does_show(job, workspace):  # noqa: F811
    s, proposal, out = job
    s.add_all(items(proposal))
    s.commit()
    write(s, proposal)
    s.refresh(proposal)
    uses, text = draft_uses(s, proposal), exported(s, proposal, out)
    assert (uses.prices, uses.payment) == (same(ITEMS_SHOWN), same(ITEMS_TERMS))
    assert "$1,000.00" in text and "| Due at signing | $250.00 |" in text
    workspace(150)
    regenerate(s, proposal, "pricing")
    workspace(0)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment.new_drafts_use) == (same("$150 an hour", ITEMS_SHOWN), ITEMS_TERMS)


def test_a_marketplace_proposal_keeps_the_marketplaces_terms(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    proposal.upwork_safe = True
    s.commit()
    write(s, proposal)
    uses = draft_uses(s, proposal)
    assert (uses.prices, uses.payment) == (same("$150 an hour"), same(MARKETPLACE_TERMS))
    assert "Upwork hourly contract" in exported(s, proposal, out)
    regenerate(s, proposal, "pricing")
    assert draft_uses(s, proposal).payment == same(MARKETPLACE_TERMS)
    proposal.upwork_safe = False
    s.commit()
    assert draft_uses(s, proposal).payment == same(MARKETPLACE_TERMS, HOURLY)


def test_an_escrow_agreed_outside_a_marketplace_is_not_called_one(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    write(s, proposal, adversarial_constraints="30% advance per milestone, the rest in escrow.")
    assert draft_uses(s, proposal).payment == same("30% of each milestone in advance, the rest in escrow.", HOURLY)
    assert "30% of each milestone price as an advance" in exported(s, proposal, out)


# An automatic price

def test_an_automatic_price_is_the_one_the_file_prints(offered, monkeypatch):  # noqa: F811
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(pws, "latest_proposal_draft", docs.latest_proposal_draft)  # the fixture's draft
    uses, text = draft_uses(s, proposal), exported(s, proposal, tmp_path / "out")
    total = fee(run).removesuffix(".00")
    assert uses.prices == same(f"An automatic price of {total}") and fee(run) in text
    assert uses.payment.value and uses.payment.new_drafts_use is None
    # Its terms are read at each export, a fixed price's in words of their own.
    proposal.pricing_method = "fixed_price"
    proposal.payment_terms_json = PaymentTerms(type="net", advance_percent=25, net_days=45).model_dump_json()
    s.commit()
    again = engine_runs.create_run(s, proposal.id, synthetic_input(resources_max=3))
    engine_runs.adopt(s, proposal.id, again.id)
    engine_runs.set_offer(s, proposal.id, again.id, "R2@30")
    s.refresh(proposal)
    assert draft_uses(s, proposal).payment == same("25% of each milestone in advance. Due in 45 days.")
    assert "25% of each milestone at its start" in exported(s, proposal, tmp_path / "out")


def test_an_automatic_price_tells_new_terms_of_the_workspace(offered, monkeypatch):  # noqa: F811
    s, proposal, run, tmp_path = offered
    monkeypatch.setattr(pws, "latest_proposal_draft", docs.latest_proposal_draft)
    snapshot = defaults_snapshot.current_defaults(s, None).model_dump(mode="json")
    snapshot["payment_terms"] = PaymentTerms(type="deposit_monthly", advance_percent=20, net_days=10).model_dump(mode="json")
    proposal.defaults_snapshot = snapshot
    s.commit()
    assert draft_uses(s, proposal).payment == same("20% in advance (hourly). Due in 10 days.", HOURLY)
    assert "Invoices are due within 10 days." in exported(s, proposal, tmp_path / "out")


def test_an_automatic_price_that_is_out_of_date_is_compared_with_nothing(offered, monkeypatch):  # noqa: F811
    s, proposal, run, tmp_path = offered
    stamp(monkeypatch, run)
    monkeypatch.setattr(pws, "latest_proposal_draft", docs.latest_proposal_draft)
    proposal.engine_offer_json = None
    s.commit()
    uses = draft_uses(s, proposal)
    assert uses.prices.new_drafts_use is None and uses.payment.new_drafts_use is None
    assert "automatic" not in (uses.prices.value or "") and fee(run) not in exported(s, proposal, tmp_path / "out")


# A planning fee

def test_a_planning_fee_is_read_as_one(job, workspace):  # noqa: F811
    s, proposal, _ = job
    workspace(150)
    write(s, proposal)
    raw = json.loads(pws._latest_writer_run(s, proposal.id).output_json)
    raw["pricing"] = "| Item | Value |\n| --- | --- |\n| Billing rate | $150/hr |\n| Fixed planning fee | $9,000 |\n\nPaid as agreed."
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", output_json=json.dumps(raw),
                   input_json=json.dumps({"engagement_kind": "greenfield"})))
    s.commit()
    words = "A fixed planning fee of $9,000, at $150 an hour"
    assert draft_uses(s, proposal).prices == same(words) and draft_uses(s, proposal).payment == same(None)
    workspace(175)
    assert draft_uses(s, proposal).prices == same(words, "$175 an hour")
    workspace(0)  # a planning fee cannot be hidden
    assert draft_uses(s, proposal).prices == same(words)


# A formal bid

def test_a_bid_keeps_the_payment_terms_it_was_written_with(session, tmp_path):  # noqa: F811
    proposal = seed(session)
    generate(session, proposal)
    uses = draft_uses(session, proposal)
    assert (uses.signed_by, uses.prices, uses.payment) == (same(None), same(BID_PRICES), same(NO_BID_TERMS))

    context = {**proposal.bid_context, "payment_terms": "Net 45 after each accepted delivery."}
    proposal.bid_context_json = json.dumps(context)
    session.commit()
    assert draft_uses(session, proposal).payment == same(NO_BID_TERMS, context["payment_terms"])
    assert context["payment_terms"] not in exported(session, proposal, tmp_path / "out")
    generate(session, proposal)
    assert draft_uses(session, proposal).payment == same(context["payment_terms"])
    assert context["payment_terms"] in exported(session, proposal, tmp_path / "out")


def test_a_bid_with_an_automatic_price(session, tmp_path):  # noqa: F811
    proposal = seed(session, context=False)
    generate(session, proposal)
    _, total = gov_offer(session, proposal)
    uses = draft_uses(session, proposal)
    assert uses.prices == same(f"An automatic price of {total.removesuffix('.00')}")
    assert total in exported(session, proposal, tmp_path / "out")
    assert uses.payment.value and uses.payment.new_drafts_use is None


# The signer

def test_the_signer_is_the_one_in_the_draft(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    own = get_org_settings(s, None).identity.signature.name
    write(s, proposal)
    assert draft_uses(s, proposal).signed_by == same(own) and f"-{own}" in exported(s, proposal, out)
    sign(s, "Dana Sample")
    assert draft_uses(s, proposal).signed_by == same(own, "Dana Sample")
    text = exported(s, proposal, out)
    assert f"-{own}" in text and "Dana Sample" not in text
    regenerate(s, proposal, "executive_summary")
    assert draft_uses(s, proposal).signed_by == same("Dana Sample") and "-Dana Sample" in exported(s, proposal, out)
    sign(s, None)  # no signer now: an export leaves the block out
    assert draft_uses(s, proposal).signed_by == same(NO_SIGNER) and "-Dana Sample" not in exported(s, proposal, out)


def test_a_draft_that_closes_in_its_own_words_is_not_guessed(job, workspace):  # noqa: F811
    s, proposal, _ = job
    workspace(150)
    write(s, proposal)
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(
        executive_summary="Pat, we can start Monday.\n\nAvery Walker, Owner"))
    sign(s, None)
    assert draft_uses(s, proposal).signed_by == same(None)
    sign(s, "Dana Sample")
    assert draft_uses(s, proposal).signed_by == same(None, "Dana Sample")
    sign(s, "Avery Walker")
    assert draft_uses(s, proposal).signed_by == same(None)
    pws.update_latest_proposal_draft(s, proposal.id, ProposalDraftUpdate(  # a block the workspace does not know
        executive_summary="Pat, we can start Monday.\n\n-Robin Example\nOwner, Harbor Works Inc."))
    assert draft_uses(s, proposal).signed_by == same(None, "Avery Walker")


def test_a_draft_nobody_signed_says_so(job, workspace):  # noqa: F811
    s, proposal, out = job
    workspace(150)
    sign(s, None)
    write(s, proposal)
    assert draft_uses(s, proposal).signed_by == same(NO_BLOCK) and "\n-" not in pws.latest_proposal_draft(s, proposal.id).executive_summary
    sign(s, "Dana Sample")
    assert draft_uses(s, proposal).signed_by == same(NO_BLOCK, "Dana Sample") and "Dana Sample" not in exported(s, proposal, out)


def test_a_short_marketplace_bid_has_no_signature_block(job, workspace):  # noqa: F811
    s, proposal, _ = job
    workspace(150)
    proposal.upwork_safe = True
    s.commit()
    write(s, proposal, short_bid=True)
    assert draft_uses(s, proposal).signed_by == same(NO_BLOCK)
    sign(s, None)
    assert draft_uses(s, proposal).signed_by == same(NO_BLOCK)


def test_a_private_draft_is_signed_by_its_applicant(job, workspace):  # noqa: F811
    s, proposal, _ = job
    workspace(150)
    write(s, proposal)
    proposal.membership_id = uuid4()
    uses = draft_uses(s, proposal)
    assert (uses.signed_by, uses.payment) == (same("The applicant"), same(MARKETPLACE_TERMS))


# No draft, and the page

@pytest.mark.parametrize("status", ["running", "failed"])
def test_without_a_draft_there_is_nothing_to_tell(job, workspace, status):  # noqa: F811
    s, proposal, out = job
    assert draft_uses(s, proposal) is None
    workspace(150)
    write(s, proposal)
    for template in ("default", "gov"):
        proposal.proposal_template = template
        s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status=status, input_json="{}", output_json="{}"))
        s.commit()
        assert draft_uses(s, proposal) is None
        with pytest.raises(ValueError):
            exported(s, proposal, out)


def test_the_page_reads_it_and_never_fails_over_it(api, monkeypatch):  # noqa: F811
    client, s, proposal = api
    url = f"/api/v1/proposals/{proposal.id}"
    read = client.get(url).json()
    assert read["draft_uses"] is None and read["title"] == "LMI" and read["client"]["contact_name"] == "Michael Yoder"
    old = {"overview_objectives": "a", "issues_you_face": "b", "solutions_that_define_success": "c", "scope_limitations": [],
           "pricing": "Ask us.", "executive_summary": "d", "adversarial_estimate_notes": []}
    unknown = {"value": None, "new_drafts_use": None}
    signer = {"value": None, "new_drafts_use": get_org_settings(s, None).identity.signature.name}
    # The last three are rows no writer of ours stores.
    for output, expected in ((old, {"signed_by": signer, "prices": unknown, "payment": unknown}), ({"template_key": "gov"}, None),
                             ([], None), (None, None), ("x", None)):
        s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}", output_json=json.dumps(output)))
        s.commit()
        answer = client.get(url)
        assert answer.status_code == 200 and answer.json()["draft_uses"] == expected
    monkeypatch.setattr(pws, "latest_proposal_draft", lambda *_: ProposalDraft.model_validate(old))
    monkeypatch.setattr(service, "_of_draft", lambda *_, **__: Decimal("no number"))
    answer = client.get(url)
    assert answer.status_code == 200 and answer.json()["draft_uses"] == {part: unknown for part in ("signed_by", "prices", "payment")}
