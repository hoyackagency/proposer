"""A proposal that does not show prices, as its documents, quote, contract and export checks read it."""
import json
import re
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from docx import Document

import app.services.document_service as docs
from app.models import AgentRun, Client, PricingModel, Proposal
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import Exhibit
from app.schemas.quote import QuoteTerms
from app.services import commercial, quote
from app.services.commercial import PRICES_NOT_SHOWN, SUPPORT_PRICE_NOT_SHOWN
from app.services.company_profile import get_profile
from app.services.exhibits import apply_exhibits, validate_exhibit
from app.services.export_check import checks, extract
from app.services.export_check.facts import standard_facts
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText, Section
from app.services.export_check.runner import run
from app.services.quote import ITEMS_ONLY
from app.services.quote_view import hide_source, read_quote, review_document
from tests.quote_fixtures import bind_schedule, draft_with, mixed_quote, pricing_model, quote_line
from tests.settings_fixtures import ACME, HOYACK_SETTINGS, make_proposal
from tests.test_engine_pricing_standard import fee, offered  # noqa: F401
from tests.test_msa_2026 import api, bound  # noqa: F401
from tests.test_quote_api import adhoc, quote_api, seed_draft  # noqa: F401

NEW_CHECKS = {"hidden_price_stated", "hidden_price_wording", "price_choice_proposal", "price_choice_default", "contract_without_price"}
VALID_UNTIL = date(2027, 1, 22)


def hidden_model(**fields):
    """The quote fixture's model at a rate of 0: hours and timeline kept, no money, and the owner's choice saved."""
    return pricing_model(**{**dict(
        billing_rate=0, weekly_burn=0, total_budget=0, prices_hidden=True, payment_terms=None,
        milestones=[dict(milestone="Discovery", scope="Map the estate", hours=10, estimate=0),
                    dict(milestone="Build", scope="Build the platform", hours=5.5, estimate=0)]), **fields})


def hidden_draft(**fields):
    table = "| Milestone | Scope | Hours |\n| --- | --- | ---: |\n| Discovery | Map the estate | 10 |\n| Build | Build the platform | 5.5 |"
    return draft_with(hidden_model(), **{**dict(pricing=f"{table}\n\n{PRICES_NOT_SHOWN}"), **fields})


def save_draft(s, proposal, draft):
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}", output_json=draft.model_dump_json()))
    s.commit()


def items(proposal, *, percent: int = 25):
    """A $500 monthly service, a free item and a $1,000 item, with a deposit on the one-time items."""
    proposal.payment_terms_json = PaymentTerms(type="deposit_monthly", advance_percent=percent).model_dump_json()
    proposal.quote_terms_json = QuoteTerms(term_months=12, deposit_basis="one_time_percent").model_dump_json()
    return [quote_line(0, "Monitoring", "recurring_service", "monthly", "1", "500.00", proposal_id=proposal.id),
            quote_line(1, "Kickoff workshop", "one_time_fee", "one_time", "1", "0.00", proposal_id=proposal.id),
            quote_line(2, "Firewall", "physical_good", "one_time", "1", "1000.00", proposal_id=proposal.id)]


def word_text(path: Path) -> str:
    document = Document(str(path))
    cells = [cell.text for table in document.tables for row in table.rows for cell in row.cells]
    return "\n".join([p.text for p in document.paragraphs] + cells)


def exported(session, proposal, out: Path) -> dict[str, str]:
    """The Markdown and the Word document of the proposal, as text."""
    texts = {}
    for kind, generate in (("md", docs.generate_markdown), ("docx", docs.generate_docx)):
        record = generate(session, proposal.id, force=True, output_dir=out)
        path = next(out.rglob(record.filename))
        texts[kind] = path.read_text(encoding="utf-8") if kind == "md" else word_text(path)
    return texts


@pytest.fixture
def plain(db_session, tmp_path, monkeypatch):
    """A proposal with no contract, valid until a fixed day."""
    monkeypatch.setattr(docs.get_settings(), "storage_bucket", "")
    monkeypatch.setattr(docs.get_settings(), "generated_documents_dir", str(tmp_path))
    proposal = make_proposal(db_session, ACME)
    proposal.msa_template = "none"
    proposal.valid_until = VALID_UNTIL
    db_session.commit()
    return db_session, proposal, tmp_path


# --- documents ---------------------------------------------------------------------------------------------------

def test_a_hidden_draft_prints_the_sentence_and_no_amount(plain):
    s, proposal, out = plain
    save_draft(s, proposal, hidden_draft())
    for text in exported(s, proposal, out).values():
        assert text.count(PRICES_NOT_SHOWN) == 1 and "$" not in text
        assert commercial.validity_sentence(proposal) in text and "Map the estate" in text


@pytest.mark.parametrize("model_type", [None, "t_and_m", "labor_value"])
def test_with_no_draft_the_rate_of_0_replaces_every_figure_of_the_estimate(plain, model_type):
    s, proposal, out = plain
    proposal.billing_rate_override = 0
    if model_type:
        s.add(PricingModel(proposal_id=proposal.id, model_type=model_type, hourly_rate=150, deposit_amount=9000, weekly_burn=3000,
                           timeline_weeks=12, total_project_budget=36000, pricing_rationale="Priced from $90,000 of yearly savings."))
    s.commit()
    for text in exported(s, proposal, out).values():
        assert text.count(PRICES_NOT_SHOWN) == 1 and "$" not in text and "36,000" not in text and "savings" not in text
        assert commercial.validity_sentence(proposal) in text
        assert ("Timeline: 12 weeks." in text) is bool(model_type)


def test_with_no_draft_an_estimate_prints_as_before_at_any_other_rate(plain):
    s, proposal, out = plain
    proposal.billing_rate_override = 150
    s.add(PricingModel(proposal_id=proposal.id, model_type="t_and_m", hourly_rate=150, total_project_budget=36000, timeline_weeks=12))
    s.commit()
    for text in exported(s, proposal, out).values():
        assert PRICES_NOT_SHOWN not in text and "36,000" in text


def test_a_document_of_a_proposal_held_by_no_session_shows_its_estimate(tmp_path):
    proposal = Proposal(title="Loose", billing_rate_override=0)
    text = docs._render_markdown(proposal, Client(company_name="C"), [], PricingModel(model_type="t_and_m", total_project_budget=36000), None, tmp_path)
    assert "36,000" in text


def test_only_the_items_amounts_are_printed(plain):
    s, proposal, out = plain
    for line in items(proposal):
        s.add(line)
    save_draft(s, proposal, hidden_draft())
    s.refresh(proposal)
    texts = exported(s, proposal, out)
    for text in texts.values():
        assert text.count(PRICES_NOT_SHOWN) == 1 and text.count(ITEMS_ONLY) == 1
        assert text.index(PRICES_NOT_SHOWN) < text.index(ITEMS_ONLY)
        assert "Services (hours-based, above)" not in text and "the project deposit" not in text
        assert "Due at signing covers 25% of products and one-time fees." in text
    assert "| Kickoff workshop | 1 | $0.00 | $0.00 |" in texts["md"]
    amounts = set(re.findall(r"\$[\d,.]+\d", texts["md"]))
    # 500 a month, a year and a term of it; the free item; the firewall; 25% of it. First year: 1,000 + 6,000.
    assert amounts == {"$500.00", "$0.00", "$1,000.00", "$6,000.00", "$7,000.00", "$250.00"}
    assert "| Due at signing | $250.00 |" in texts["md"]


def test_the_deposit_adds_the_recurring_part_the_terms_ask_for():
    proposal, _ = mixed_quote()
    proposal.quote_lines = items(proposal)
    proposal.quote_terms_json = QuoteTerms(term_months=12, deposit_basis="recurring_periods", deposit_period="month").model_dump_json()
    totals = quote.totals(proposal, hidden_draft())
    assert totals.labor_total == 0 and totals.labor_deposit == 0 and totals.due_at_signing == Decimal("750.00")


def test_the_items_sentence_is_only_for_hidden_prices():
    proposal, draft = mixed_quote()
    assert ITEMS_ONLY not in quote.quote_markdown(proposal, draft)
    assert quote.quote_markdown(proposal, hidden_draft()).startswith(ITEMS_ONLY)
    proposal.quote_lines = []
    assert quote.quote_markdown(proposal, hidden_draft()) == ""


# --- contract and support ----------------------------------------------------------------------------------------

def test_the_contract_and_the_support_offer_state_no_price(bound, monkeypatch):
    _, s, proposal, _, tmp_path = bound
    assert proposal.support_annual_percent == 15
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *_: hidden_draft())
    texts = exported(s, proposal, tmp_path / "out")
    for text in texts.values():
        assert text.count(PRICES_NOT_SHOWN) == 2 and "$" not in text and "15%" not in text
        assert text.count(SUPPORT_PRICE_NOT_SHOWN) == 2  # Pricing, and the contract's support section
        assert "Milestones and their scope are set out in Fees and Payment below." in text and "their prices" not in text
    contract = texts["md"].split("## **Fees and Payment**")[1]
    assert PRICES_NOT_SHOWN in contract.split("## **Support and Maintenance**")[0]


def test_a_contract_with_no_support_rate_keeps_its_sentence(bound, monkeypatch):
    _, s, proposal, _, tmp_path = bound
    proposal.support_annual_percent = None
    s.commit()
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *_: hidden_draft())
    text = exported(s, proposal, tmp_path / "out")["md"]
    assert SUPPORT_PRICE_NOT_SHOWN not in text and "Support and maintenance are not included" in text


def test_a_priced_contract_reads_as_before(bound):
    _, s, proposal, draft, tmp_path = bound
    draft.pricing_model.total_budget = 1600
    text = exported(s, proposal, tmp_path / "out")["md"]
    assert "Milestones, their scope and their prices are set out in Fees and Payment below." in text
    assert "Ongoing support (optional):" in text and PRICES_NOT_SHOWN not in text and SUPPORT_PRICE_NOT_SHOWN not in text


# --- the quote ---------------------------------------------------------------------------------------------------

def test_the_quote_has_no_labor_lines_and_says_where_the_choice_is(quote_api, monkeypatch):
    http, s, proposal, url = quote_api
    assert (http.get(url).json()["prices_hidden"], http.get(url).json()["hide_source"]) == (False, None)
    seed_draft(s, proposal)
    client = s.get(Client, proposal.client_id)
    client.billing_rate = 0
    s.commit()
    body = http.get(url).json()  # the draft was written with prices: it keeps them until Pricing is regenerated
    assert body["prices_hidden"] is False and body["hide_source"] == "client"
    assert [line["name"] for line in body["lines"]] == ["Discovery", "Build"]
    save_draft(s, proposal, hidden_draft())
    http.post(f"{url}/lines", json=adhoc())
    proposal.billing_rate_override = 0
    s.commit()
    body = http.get(url).json()
    assert body["prices_hidden"] is True and body["hide_source"] == "proposal"
    assert [line["name"] for line in body["lines"]] == ["Firewall"] and body["totals"]["labor_total"] == 0
    proposal.billing_rate_override = 175
    s.commit()
    body = http.get(url).json()
    assert body["prices_hidden"] is True and body["hide_source"] is None


def test_the_workspace_rate_is_a_source(quote_api, monkeypatch):
    http, s, proposal, url = quote_api
    # model_copy does not validate: the settings page accepts 0 only in a later release step.
    settings = HOYACK_SETTINGS.model_copy(
        update={"commercial": HOYACK_SETTINGS.commercial.model_copy(update={"default_billing_rate": 0})})
    monkeypatch.setattr(commercial, "get_org_settings", lambda *_: settings)
    assert http.get(url).json()["hide_source"] == "workspace"


def test_an_adopted_offer_keeps_its_price_at_a_rate_of_0(offered):
    s, proposal, run_, tmp_path = offered
    proposal.billing_rate_override = 0
    s.commit()
    assert commercial.hides_prices_now(s, proposal) == "proposal" and hide_source(s, proposal) is None
    assert read_quote(s, proposal).hide_source is None
    record = docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out")
    text = (tmp_path / "out" / record.storage_key).read_text(encoding="utf-8")
    assert fee(run_) in text and PRICES_NOT_SHOWN not in text
    assert not NEW_CHECKS & {f["id"] for f in json.loads(record.check_report_json)["findings"]}


def test_a_frozen_quote_says_hidden_only_when_it_is():
    proposal, draft = mixed_quote()
    text, digest = quote.frozen_content(proposal, draft, None)
    # The hash this content had before the marker existed.
    assert digest == "7b91c05b0a6df93491c6fecdaf3095a98585fa50aaff35a6729e2470495cf038" and "prices_hidden" not in text
    content = json.loads(quote.frozen_content(proposal, hidden_draft(), None)[0])
    assert content["prices_hidden"] is True
    assert "Discovery" not in [line["name"] for line in content["lines"]] and content["totals"]["labor_total"] == "0.00"


# --- export checks -----------------------------------------------------------------------------------------------

HIDDEN, SHOWN = ExportFacts(format="md", prices_hidden=True), ExportFacts(format="md")
QUOTE_TABLE = "| Item | Qty | Unit price | Amount |\n| --- | ---: | ---: | ---: |\n| Firewall, no charge for freight | 1 | $1,000.00 | $1,000.00 |"


def doc(*sections: tuple[str, str], contract: tuple[str, str] | None = None) -> ExportText:
    found = [Section(heading=h, top=h, text=t) for h, t in sections]
    if contract:
        found.append(Section(heading=contract[0], top="Master Services Agreement", text=contract[1], in_contract=True))
    return ExportText(sections=found)


def severities(text: ExportText, facts: ExportFacts) -> dict[str, str]:
    return {f.id: f.severity for f in run(text, facts).findings}


@pytest.mark.parametrize("amount", ["The work costs $5,000.", "The work costs 5,000 dollars.", "| Total | USD 5,000 |",
                                    "The work costs six thousand dollars.", "Discovery is €3,600.", "Billed at 150/hour.", "Fixed fee: 3,600"])
def test_an_amount_in_pricing_blocks_only_when_hidden(amount):
    text = doc(("Pricing", f"{PRICES_NOT_SHOWN}\n\n{amount}\n\n{QUOTE_TABLE}"))
    report = run(text, HIDDEN)
    assert [(f.id, f.severity, f.message) for f in report.findings] == [
        ("hidden_price_stated", "block",
         "Prices are hidden on this proposal, but Pricing states one. Remove it, add it as a quote item, or set a rate.")]
    assert "hidden_price_stated" not in severities(text, SHOWN)
    assert severities(doc(("Pricing", f"{PRICES_NOT_SHOWN}\n\n{ITEMS_ONLY}\n\n{QUOTE_TABLE}\n\n120 hours over 12 weeks.")), HIDDEN) == {}


@pytest.mark.parametrize("words", ["free of charge", "at no charge", "at no cost", "at no additional cost", "Complimentary", "free",
                                   "pro bono", "at zero cost", "without charge"])
def test_free_wording_warns_only_when_hidden(words):
    text = doc(("Overview & Objectives", f"The workshop is {words}."), ("Pricing", QUOTE_TABLE))
    report = run(text, HIDDEN)
    assert [(f.id, f.severity, f.section) for f in report.findings] == [("hidden_price_wording", "warn", "Overview & Objectives")]
    assert severities(text, SHOWN) == {}


@pytest.mark.parametrize(("level", "found"), [
    ("proposal", {"price_choice_proposal": "block"}), ("client", {"price_choice_default": "warn"}),
    ("workspace", {"price_choice_default": "warn"}), (None, {})])
def test_a_draft_that_still_shows_prices(level, found):
    report = run(doc(("Pricing", "p")), ExportFacts(format="md", price_choice=level))
    assert {f.id: f.severity for f in report.findings} == found
    assert all(f.message == "This draft still shows prices. Regenerate Pricing to hide them." for f in report.findings)


def test_a_contract_without_a_price_warns_once():
    attached = doc(("Pricing", "p"), contract=("Fees and Payment", PRICES_NOT_SHOWN))
    attached.sections.append(Section(heading="Support", top="Master Services Agreement", text="t", in_contract=True))
    report = run(attached, HIDDEN)
    assert [(f.id, f.severity) for f in report.findings] == [("contract_without_price", "warn")]
    assert severities(attached, SHOWN) == {} and severities(doc(("Pricing", "p")), HIDDEN) == {}


def test_hidden_prices_make_an_estimate_a_stray_amount():
    text = doc(("Executive Summary", "We estimate about $90,000 for this work."))
    assert severities(text, HIDDEN) == {"stray_dollars": "warn"} and severities(text, SHOWN) == {}


def test_a_budget_a_past_project_and_a_third_party_estimate_do_not_block():
    facts = ExportFacts(format="md", prices_hidden=True, client_budget=55000)
    text = doc(("Executive Summary", "Your budget of $55,000 is noted."), ("Relevant Experience", "We delivered a $2M migration."),
               ("Hosting estimate (third-party, provisional)", "| Hosting | $400 a month |"), ("Pricing", PRICES_NOT_SHOWN))
    assert severities(text, facts) == {}


def _facts(s, proposal, draft, pricing=None) -> ExportFacts:
    return standard_facts(proposal, s.get(Client, proposal.client_id), pricing, draft, "md", get_profile(s, proposal.organization_id))


def test_the_facts_read_the_draft_first_and_the_settings_second(plain):
    s, proposal, _ = plain
    priced, free = bind_schedule(draft_with(pricing_model())), draft_with(hidden_model(prices_hidden=False))
    estimate = PricingModel(proposal_id=proposal.id, model_type="t_and_m", total_project_budget=36000)

    def read(draft, pricing=None):
        facts = _facts(s, proposal, draft, pricing)
        return facts.prices_hidden, facts.price_choice

    assert read(priced) == (False, None) and read(None, estimate) == (False, None)
    assert read(hidden_draft()) == (True, None)  # a saved choice holds after the rate changes
    proposal.billing_rate_override = 0
    s.commit()
    assert read(priced) == (False, "proposal") and read(hidden_draft()) == (True, None)
    assert read(None, estimate) == (True, None)
    assert read(free) == (False, None)  # no total: free or unpriced work is not a hidden price
    assert read(priced.model_copy(update={"engine_run_id": "run"})) == (False, None)
    proposal.billing_rate_override = None
    s.get(Client, proposal.client_id).billing_rate = 0
    s.commit()
    assert read(priced) == (False, "client")


def test_a_hidden_draft_exports_without_being_forced(plain):
    s, proposal, out = plain
    for line in items(proposal):
        s.add(line)
    save_draft(s, proposal, hidden_draft())
    s.refresh(proposal)
    record = docs.generate_markdown(s, proposal.id, output_dir=out)
    assert not NEW_CHECKS & {f["id"] for f in json.loads(record.check_report_json)["findings"]}


def test_the_hidden_checks_read_the_exported_text(plain):
    s, proposal, out = plain
    save_draft(s, proposal, hidden_draft(pricing=f"{PRICES_NOT_SHOWN}\n\nThe work costs $5,000."))
    for generate in (docs.generate_markdown, docs.generate_docx):
        with pytest.raises(ExportBlocked) as err:
            generate(s, proposal.id, output_dir=out)
        assert [f.id for f in err.value.report.blocking] == ["hidden_price_stated"]


def test_extracted_markdown_keeps_pricing_as_the_top_section():
    text = extract.from_markdown("# Pricing\n\n## Detail\n\nThe work costs $5,000.\n")
    assert severities(text, HIDDEN) == {"hidden_price_stated": "block"}


@pytest.mark.parametrize("price", ["USD 6,000", "6,000 dollars", "six thousand dollars", "€6,000", "150 per hour", "$6,000"])
@pytest.mark.parametrize("heading", ["Executive Summary", "Investment", "Schedule", "Fees"])
def test_a_price_beside_hidden_prices_warns_in_any_wording_and_under_any_heading(price, heading):
    text = doc((heading, f"Our price is {price}."), ("Pricing", PRICES_NOT_SHOWN))
    assert severities(text, HIDDEN) == {"stray_dollars": "warn"}


def test_only_words_that_name_the_budget_excuse_its_amount():
    facts = ExportFacts(format="md", prices_hidden=True, client_budget=55000)
    assert severities(doc(("Executive Summary", "Our price is $55,000."), ("Pricing", "p")), facts) == {"stray_dollars": "warn"}
    assert severities(doc(("Investment", "We planned around the $55,000 budget."), ("Pricing", "p")), facts) == {}


def test_the_summary_leaves_out_totals_of_zero_beside_hidden_prices():
    proposal, draft = mixed_quote()
    free = [line for line in items(proposal) if not line.unit_price]
    proposal.quote_lines = free
    text = quote.quote_markdown(proposal, hidden_draft())
    assert "| Kickoff workshop | 1 | $0.00 | $0.00 |" in text and "Quote Summary" not in text
    assert "Quote Summary" in quote.quote_markdown(proposal, draft)


def table(**over) -> Exhibit:
    return Exhibit(**{"title": "Staffing plan", "intro": "Who works on what.", "placement": "solutions_that_define_success",
                      "columns": ["Role", "Hours"], "rows": [["Engineer", "40"]], "source": "writer", **over})


@pytest.mark.parametrize("over", [
    {"columns": ["Role", "Rate per hour", "Total"], "rows": [["Engineer", "150", "6,000"]]}, {"intro": "All-in price: 6k"},
    {"columns": ["Role", "Fee (EUR)"], "rows": [["Engineer", "6,000"]]}, {"rows": [["Engineer", "€6,000"]]}])
def test_a_table_with_prices_is_dropped_only_when_prices_are_hidden(over):
    priced = table(**over)
    assert validate_exhibit(priced) == [] and validate_exhibit(priced, hidden=True)
    draft = hidden_draft().model_copy(update={"exhibits": [priced, table(title="Team")]})
    kept = apply_exhibits(draft, True)
    assert "Staffing plan" not in [e.title for e in kept.exhibits] and "Team" in [e.title for e in kept.exhibits]
    assert any('"Staffing plan" was dropped' in note for note in kept.adversarial_estimate_notes)


@pytest.mark.parametrize("over", [
    {}, {"columns": ["Phase", "Hours", "Total"], "rows": [["Build", "40", "40"]]}, {"columns": ["Service", "Error rate"], "rows": [["API", "2"]]},
    {"title": "Hosting estimate (third-party, provisional)", "columns": ["Item", "Cost"], "rows": [["Database", "$40 a month"]]}])
def test_a_table_of_hours_or_third_party_costs_stays(over):
    assert validate_exhibit(table(**over), hidden=True) == []


def test_the_review_packet_leaves_out_the_labor_totals_of_a_hidden_draft():
    proposal, draft = mixed_quote()
    hidden, shown = (review_document(proposal, d)["totals"] for d in (hidden_draft(), draft))
    assert set(shown) - set(hidden) == {"labor_total", "labor_deposit"} and "due_at_signing" in hidden


def test_an_old_price_left_in_another_section_stops_the_export():
    text = doc(("Executive Summary", "The total cost ($3,000) is within your monthly budget of $5,000."), ("Pricing", "p"))
    facts = replace(HIDDEN, known_amounts=frozenset({5000.0}))  # the budget is the client's own number
    hits = checks.check_hidden_price_stated(text, facts)
    assert [hit.amount for hit in hits] == ["$3,000"] and "the text says $3,000" in hits[0].message
    assert severities(text, facts) == {"hidden_price_stated": "block", "stray_dollars": "warn"}
