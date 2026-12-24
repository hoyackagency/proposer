"""A rate of 0 from the write to the exported files, with canned model answers: every level that can hold the 0, every kind
of price, edits, regenerations, a contract, and the prices back on. No live model calls."""
import json
import os
import re
import shutil

import pytest
from pypdf import PdfReader

import app.services.document_service as docs
import app.services.proposal_writer_service as pws
from app.models import AgentRun, Client
from app.schemas.payment_terms import PaymentTerms
from app.schemas.pricing import TAndMPricingRequest
from app.schemas.proposal_writer import ProposalDraftUpdate
from app.services import document_storage, msa_template_service
from app.services.adversarial import revision
from app.services.adversarial.packet import PRICES_HIDDEN_NOTE, build_packet
from app.services.commercial import PRICES_NOT_SHOWN, draft_hides_prices
from app.services.export_check.model import ExportBlocked
from app.services.pricing_service import create_t_and_m_pricing
from app.services.quote import ITEMS_ONLY
from app.services.quote_view import read_quote
from tests.test_msa_2026 import TEMPLATE
from tests.test_prices_hidden_documents import exported, items
from tests.test_prices_hidden_writer import assert_hidden, regenerate, workspace, write, writer  # noqa: F401

FREE = re.compile(r"(?i)free of charge|no charge|at no cost|complimentary")


@pytest.fixture
def job(writer, tmp_path, monkeypatch):  # noqa: F811
    """The proposal of `writer`, exported to a temporary folder, with no contract."""
    session, proposal, _, _ = writer
    monkeypatch.setattr(docs.get_settings(), "storage_bucket", "")
    monkeypatch.setattr(docs.get_settings(), "generated_documents_dir", str(tmp_path / "files"))
    proposal.msa_template = "none"
    session.commit()
    return session, proposal, tmp_path / "files"


def pdf_text(session, proposal, out, monkeypatch) -> str:
    # The snap build of Chromium cannot write to the temporary folder, so use another browser.
    monkeypatch.setenv("PATH", os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if "/snap/" not in p))
    if not any(shutil.which(name) for name in ("chromium", "google-chrome", "chromium-browser")):
        pytest.skip("PDF export requires Chromium")
    record = docs.generate_pdf(session, proposal.id, force=True, output_dir=out)
    return " ".join(" ".join(page.extract_text() for page in PdfReader(document_storage.resolve(record.storage_key)).pages).split())


def every_text(session, proposal, out) -> dict[str, str]:
    texts = exported(session, proposal, out)
    html = re.sub(r"(?s)<style.*?</style>|<script.*?</script>", "", docs.render_preview_html(session, proposal.id))
    return {**texts, "html": " ".join(re.sub(r"<[^>]+>", " ", html).split())}


def set_zero(session, proposal, workspace, level) -> dict:  # noqa: F811
    """Put the 0 on one level, over a 150 on the workspace, and answer what the write itself sends."""
    workspace(0 if level == "workspace" else 150)
    if level == "client":
        session.get(Client, proposal.client_id).billing_rate = 0
    elif level == "proposal":
        proposal.billing_rate_override = 0
    session.commit()
    return {"billing_rate_override": 0} if level == "write" else {}


@pytest.mark.parametrize("level", ["workspace", "client", "proposal", "write"])
def test_a_zero_on_any_level_hides_and_a_rate_on_the_proposal_brings_the_prices_back(job, workspace, level):  # noqa: F811
    session, proposal, out = job
    assert_hidden(write(session, proposal, pricing_method="t_and_m", **set_zero(session, proposal, workspace, level)))
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited by the owner."))
    assert_hidden(regenerate(session, proposal, "executive_summary"))
    assert_hidden(regenerate(session, proposal, "pricing"))
    quote = read_quote(session, proposal)
    assert quote.prices_hidden and quote.hide_source == ("proposal" if level == "write" else level)
    for kind, text in every_text(session, proposal, out).items():
        assert text.count(PRICES_NOT_SHOWN) == 1 and "$" not in text and not FREE.search(text), kind
        assert "Edited by the owner." in text and "Total estimated hours" in text, kind

    proposal.billing_rate_override = 150
    session.commit()
    assert read_quote(session, proposal).hide_source is None
    assert_hidden(regenerate(session, proposal, "executive_summary"))  # only Pricing follows the new rate
    for _ in range(2):
        draft = regenerate(session, proposal, "pricing")
        assert not draft_hides_prices(draft) and draft.pricing_model.total_budget == 6000
    for kind, text in every_text(session, proposal, out).items():
        assert PRICES_NOT_SHOWN not in text and "$6,000" in text, kind


@pytest.mark.parametrize("method", ["t_and_m", "fixed_price", "subscription"])
def test_hourly_work_with_items_prints_only_the_items_amounts(job, method):
    session, proposal, out = job
    for line in items(proposal):
        session.add(line)
    session.commit()
    draft = write(session, proposal, pricing_method=method)
    assert_hidden(draft)
    session.refresh(proposal)
    assert {line.name for line in read_quote(session, proposal).lines} == {"Monitoring", "Kickoff workshop", "Firewall"}
    for kind, text in every_text(session, proposal, out).items():
        assert text.index(PRICES_NOT_SHOWN) < text.index(ITEMS_ONLY), kind
        assert set(re.findall(r"\$[\d,.]+\d", text)) == {"$500.00", "$0.00", "$1,000.00", "$6,000.00", "$7,000.00", "$250.00"}, kind


def test_stored_monthly_terms_hide_reach_the_review_and_return_with_the_price(job, workspace):  # noqa: F811
    session, proposal, out = job
    proposal.payment_terms_json = PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=500,
                                               term_months=12).model_dump_json()
    session.commit()
    assert_hidden(write(session, proposal, pricing_method="subscription"))
    for kind, text in every_text(session, proposal, out).items():
        assert "$" not in text and PRICES_NOT_SHOWN in text, kind
    raw = json.loads(pws._latest_writer_run(session, proposal.id).output_json)
    packet = json.dumps(build_packet(session, proposal, raw, "rev"), default=str)
    assert PRICES_HIDDEN_NOTE in packet and "$6,000" not in packet
    workspace(150)
    draft = regenerate(session, proposal, "pricing")
    assert not draft_hides_prices(draft) and "$500" in draft.pricing


def test_a_contract_states_the_sentence_and_warns(job, tmp_path, monkeypatch):
    session, proposal, out = job
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path)
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE, encoding="utf-8")
    proposal.msa_template = "MSA-2026.md"
    session.commit()
    write(session, proposal, pricing_method="fixed_price")
    for kind, text in every_text(session, proposal, out).items():
        assert text.count(PRICES_NOT_SHOWN) == 2 and "$" not in text, kind
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=out)
    assert "contract_without_price" in {f["id"] for f in json.loads(record.check_report_json)["findings"]}


@pytest.mark.parametrize("method", ["t_and_m", "fixed_price"])
def test_the_pdf_shows_no_price_and_then_the_price_again(job, workspace, monkeypatch, method):  # noqa: F811
    session, proposal, out = job
    if method == "t_and_m":
        for line in items(proposal):
            session.add(line)
        session.commit()
    write(session, proposal, pricing_method=method)
    session.refresh(proposal)
    text = pdf_text(session, proposal, out, monkeypatch)
    assert text.count(PRICES_NOT_SHOWN) == 1 and "$6,000 " not in text and "125" not in text
    assert ("$" in text) is (method == "t_and_m")
    workspace(150)
    regenerate(session, proposal, "pricing")
    assert PRICES_NOT_SHOWN not in (priced := pdf_text(session, proposal, out, monkeypatch)) and "$6,000" in priced


# The rate that decides when Pricing is regenerated

def test_a_rate_sent_with_the_write_gives_way_to_a_later_zero(job, workspace):  # noqa: F811
    session, proposal, out = job
    workspace(150)
    assert not draft_hides_prices(write(session, proposal, billing_rate_override=150))
    assert not draft_hides_prices(regenerate(session, proposal, "pricing"))
    write(session, proposal, billing_rate_override=150)
    proposal.billing_rate_override = 0
    session.commit()
    with pytest.raises(ExportBlocked) as err:
        docs.generate_markdown(session, proposal.id, output_dir=out)
    assert "price_choice_proposal" in {f.id for f in err.value.report.blocking}
    assert_hidden(regenerate(session, proposal, "pricing"))


@pytest.mark.parametrize("stored", [0, -5])
def test_an_older_run_with_an_ignored_rate_keeps_its_prices(job, workspace, stored):  # noqa: F811
    session, proposal, _ = job
    workspace(150)
    write(session, proposal)
    run = pws._latest_writer_run(session, proposal.id)
    run.input_json = json.dumps({**json.loads(run.input_json), "billing_rate_override": stored})
    session.add(run)
    session.commit()
    edited = pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(overview_objectives="Edited."))
    assert "billing_rate_override" not in json.loads(edited.input_json)
    assert not draft_hides_prices(regenerate(session, proposal, "pricing"))


def test_the_review_of_a_draft_with_its_prices_back_uses_the_drafts_rate(job, workspace):  # noqa: F811
    session, proposal, _ = job
    workspace(150)
    write(session, proposal, billing_rate_override=0)
    proposal.billing_rate_override = 150
    session.commit()
    regenerate(session, proposal, "pricing")
    base = pws._latest_writer_run(session, proposal.id)
    world = revision._writer_world(session, proposal.id, base)
    assert world.request.billing_rate_override == 0  # what the first write sent
    text = revision.writer_context(session, world.proposal, world.client, world.qa, world.pricing, world.request,
                                   json.loads(base.output_json), world.origin).text
    assert "$150.00/hour" in text and "owner's choice" not in text


# What cannot be hidden, and what must not read as free

def test_an_estimate_saved_at_zero_never_prints_as_a_price_of_zero(job, workspace):  # noqa: F811
    session, proposal, out = job
    create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest())
    workspace(150)
    for kind, text in every_text(session, proposal, out).items():
        assert PRICES_NOT_SHOWN in text and "$" not in text, kind


def test_an_amount_in_a_milestone_name_stops_the_export(job):
    session, proposal, out = job
    draft = write(session, proposal)
    text = draft.pricing.replace(draft.pricing_model.milestones[0].milestone, "Pilot for $3,600", 1)
    pws.update_latest_proposal_draft(session, proposal.id, ProposalDraftUpdate(pricing=text))
    with pytest.raises(ExportBlocked) as err:
        docs.generate_markdown(session, proposal.id, output_dir=out)
    assert "hidden_price_stated" in {f.id for f in err.value.report.blocking}


def test_a_planning_fee_is_not_told_to_hide(job, workspace):  # noqa: F811
    session, proposal, out = job
    workspace(150)
    write(session, proposal)
    latest = pws._latest_writer_run(session, proposal.id)
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", output_json=latest.output_json,
                         input_json=json.dumps({"engagement_kind": "greenfield"})))
    proposal.billing_rate_override = 0
    session.commit()
    assert read_quote(session, proposal).hide_source is None
    with pytest.raises(ExportBlocked) as err:
        docs.generate_markdown(session, proposal.id, output_dir=out)
    found = {f.id: f.message for f in err.value.report.blocking}
    assert "cannot be hidden. Enter a rate on the proposal" in found["price_choice_proposal"]


def test_a_reviewers_price_claim_is_declined_in_words_that_fit_a_hidden_draft():
    claim = {"dimension": "financial", "reviewers": 2}
    assert revision.owner_policy_basis(claim) == revision.PRICE_POLICY_BASIS
    assert "chosen not to show prices" in revision.owner_policy_basis(claim, hidden=True)


@pytest.mark.parametrize("rate", [0, 150])
def test_the_glance_page_and_the_timeline_show_hours_and_weeks(job, workspace, rate):  # noqa: F811
    session, proposal, out = job
    workspace(rate)
    proposal.include_glance = proposal.include_charts = True
    proposal.payment_terms_json = PaymentTerms(type="deposit_monthly", advance_percent=20).model_dump_json()
    session.commit()
    draft = write(session, proposal)
    assert draft_hides_prices(draft) is (rate == 0)
    page, text = docs.render_preview_html(session, proposal.id), exported(session, proposal, out)["md"]
    glance = text.split("# Engagement at a Glance")[2 if text.count("# Engagement at a Glance") > 1 else 1].split("\n# ")[0]
    assert (">Total price<" in page) is (rate == 150)
    assert "<svg" in page and "Milestones over time" in text and "about 40 hours" in glance
    assert ("$" in glance) is (rate == 150) and ("Payment" in glance or "| Price |" in glance) is (rate == 150)
    if rate == 0:
        assert "$" not in text and PRICES_NOT_SHOWN in text
