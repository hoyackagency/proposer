from app.services.commercial import hourly_terms_sentence
from tests.settings_fixtures import HOYACK_SETTINGS

HOURLY_SENTENCE = hourly_terms_sentence(HOYACK_SETTINGS.commercial)
# backend/tests/test_export_check_checks.py
import pytest

from app.schemas.payment_terms import PaymentTerms
from app.services.export_check.checks import REGISTRY, check_visual_unapproved
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.runner import MAX_FINDINGS_PER_CHECK, run


def doc(*sections: tuple[str, str], fmt: str = "pdf", contract: list[tuple[str, str, bool]] = (), pages=None) -> ExportText:
    body = [Section(heading=h, top=h, text=t) for h, t in sections]
    body += [Section(heading=h, top=h, text=t, in_contract=True, in_sow=sow) for h, t, sow in contract]
    return ExportText(sections=body, pdf_pages=pages)


def ids(report) -> list[str]:
    return [f.id for f in report.findings]


def test_registry_ids_and_defaults() -> None:
    assert list(REGISTRY) == ["placeholder", "msa_missing", "msa_placeholder", "upwork_leak", "raw_markdown", "total_mismatch", "quote_total_mismatch",
                              "payment_conflict", "warranty_language", "stray_dollars", "internal_leak", "layout_overflow", "engine_stale", "delivery_block_too_large", "budget_unstated",
                              "hidden_price_stated", "hidden_price_wording", "typed_price_missing", "quantity_unsaid", "typed_amount_stated", "typed_hours_stated", "price_choice_proposal", "price_choice_default", "contract_without_price",
                              "internal_wording", "engine_run_changed", "chart_missing", "proposal_expired", "visual_unapproved"]
    warn = {k for k, c in REGISTRY.items() if c.default == "warn"}
    assert warn == {"budget_unstated", "hidden_price_wording", "typed_hours_stated", "quantity_unsaid", "price_choice_default", "contract_without_price", "internal_wording", "msa_placeholder", "warranty_language", "stray_dollars", "layout_overflow", "engine_run_changed", "chart_missing", "proposal_expired", "visual_unapproved"}


def test_delivery_block_cap_blocks_only_oversized_priced_blocks() -> None:
    blocks = [{"id": "BLOCK-A", "hours": "60"}, {"id": "BLOCK-B", "hours": "40"}]
    facts = ExportFacts(format="pdf", delivery_block_cap_hours=50, delivery_blocks=blocks)
    report = run(doc(("Pricing", "Block detail")), facts)
    assert ids(report) == ["delivery_block_too_large"]
    assert report.findings[0].severity == "block" and report.findings[0].excerpt == "BLOCK-A"
    assert "60 hours exceeds the proposal's 50-hour delivery-block cap" in report.findings[0].message

    assert ids(run(doc(("Pricing", "Block detail")), ExportFacts(format="pdf", delivery_blocks=blocks))) == []
    assert ids(run(doc(("Pricing", "Block detail")), ExportFacts(format="pdf", delivery_block_cap_hours=60,
                                                                  delivery_blocks=blocks))) == []
    warning = run(doc(("Pricing", "Block detail")), facts, {"delivery_block_too_large": "warn"})
    assert warning.findings[0].severity == "warn" and not warning.blocking
    assert ids(run(doc(("Pricing", "Block detail")), facts, {"delivery_block_too_large": "off"})) == []


@pytest.mark.parametrize("snippet", ["{{client_entity_type}}", "[[owner]]", "TBD", "TODO", "XXX", "<insert date>", "[input needed: CAGE code]"])
def test_placeholder_blocks(snippet) -> None:
    report = run(doc(("Overview & Objectives", f"Start {snippet} end")), ExportFacts(format="pdf"))
    assert ids(report) == ["placeholder"] and report.findings[0].severity == "block"


def test_msa_placeholder_warns_per_field_with_the_generic_word() -> None:
    report = run(doc(("Overview & Objectives", "fine")), ExportFacts(format="pdf", msa_placeholders=["client_notice_address", "client_entity_type"]))
    assert ids(report) == ["msa_placeholder", "msa_placeholder"]
    assert report.findings[0].severity == "warn" and "'Unknown address'" in report.findings[0].message
    assert not report.blocking


def test_unknown_address_is_not_an_upwork_leak() -> None:
    text = doc(("Master Services Agreement", "with offices located at Unknown address"))
    assert ids(run(text, ExportFacts(format="pdf", upwork_safe=True, msa_placeholders=["client_notice_address"]))) == ["msa_placeholder"]


def test_msa_missing_lists_each_field() -> None:
    report = run(doc(("Overview & Objectives", "fine")), ExportFacts(format="docx", msa_missing=["client_entity_type", "client_signatory_title"]))
    assert ids(report) == ["msa_missing", "msa_missing"] and "client_entity_type" in report.findings[0].message


def test_upwork_leak_only_when_upwork_safe() -> None:
    text = doc(("Executive Summary", "Reach me at brandon@hoyack.com or 118 Broadway."))
    assert ids(run(text, ExportFacts(format="pdf"))) == []
    leaks = run(text, ExportFacts(format="pdf", upwork_safe=True))
    assert set(ids(leaks)) == {"upwork_leak"} and len(leaks.findings) == 2


def test_upwork_leak_flags_the_client_address() -> None:
    text = doc(("Cover", "Prepared for 42 Elm St, Dayton OH"))
    assert ids(run(text, ExportFacts(format="pdf", upwork_safe=True, client_address="42 Elm St, Dayton OH"))) == ["upwork_leak"]


@pytest.mark.parametrize("snippet", ["**bold**", "## Heading", "`code`", "| a | b |", "\\_\\_\\_"])
def test_raw_markdown_blocks_in_pdf_and_docx_not_md(snippet) -> None:
    text = doc(("Pricing", f"line one\n{snippet}\nline three"))
    assert set(ids(run(text, ExportFacts(format="pdf")))) == {"raw_markdown"}
    assert set(ids(run(text, ExportFacts(format="docx")))) == {"raw_markdown"}
    assert ids(run(text, ExportFacts(format="md"))) == []


def test_upwork_cover_without_contacts_raises_no_leak() -> None:
    assert ids(run(doc(("Cover", "Prepared by: Brandon Cross\nHoyack, LLC\nUpwork client 1020326286")), ExportFacts(format="pdf", upwork_safe=True))) == []
    assert ids(run(doc(("Cover", "Hoyack, LLC\n118 Broadway")), ExportFacts(format="pdf", upwork_safe=True))) == ["upwork_leak"]
    assert ids(run(doc(("Cover", "Office (512) 967-3270")), ExportFacts(format="pdf", upwork_safe=True))) == ["upwork_leak"]


def test_total_mismatch_blocks_when_total_differs() -> None:
    facts = ExportFacts(format="pdf", pricing_total=19200)
    assert ids(run(doc(("Pricing", "Total project price: $19,200")), facts)) == []
    assert ids(run(doc(("Pricing", "Total estimated budget | $19,200")), facts)) == []
    bad = run(doc(("Pricing", "The total investment is $21,000.")), facts)
    assert "total_mismatch" in ids(bad)
    assert ids(run(doc(("Pricing", "Total project price: $21,000")), ExportFacts(format="pdf"))) == []  # no facts, no check


def test_total_mismatch_ignores_support_and_milestone_lines() -> None:
    facts = ExportFacts(format="pdf", pricing_total=30000)
    text = doc(("Pricing",
                "Ongoing support (optional): 15% of the total project price per year: $4,500 per year, billed monthly.\n"
                "Milestone 1 total: $6,000\nSubtotal: $6,000\nTotal estimated hours | 180"))
    assert ids(run(text, facts)) == []


def test_payment_conflict_escrow_vs_net_and_wire() -> None:
    escrow = ExportFacts(format="pdf", upwork_safe=True, payment_terms=PaymentTerms(type="upwork_escrow", advance_percent=20))
    assert ids(run(doc(("Pricing", "Invoices are payable net 30 by wire transfer.")), escrow)) == ["payment_conflict", "payment_conflict"]


def test_payment_conflict_net_days_and_advance() -> None:
    facts = ExportFacts(format="pdf", payment_terms=PaymentTerms(type="net", advance_percent=20, net_days=15))
    assert ids(run(doc(("Pricing", "Payment due 15 days after invoice. Hoyack will invoice 20% of the approved project budget up front.")), facts)) == []
    found = ids(run(doc(("Pricing", "Payment due 30 days after invoice. A 50% deposit is due at signing. Funds are held in escrow.")), facts))
    assert found.count("payment_conflict") == 3


@pytest.mark.parametrize("terms", [
    PaymentTerms(type="upwork_escrow", advance_percent=20),
    PaymentTerms(type="deposit_monthly", advance_percent=20, net_days=30),
    PaymentTerms(type="substantial_completion", advance_percent=0),
    PaymentTerms(type="net", advance_percent=10, net_days=45, review_days=5),
])
def test_writer_payment_text_never_conflicts_with_its_own_terms(terms) -> None:
    from app.services.proposal_writer_service import _structured_payment_terms

    facts = ExportFacts(format="pdf", upwork_safe=terms.type == "upwork_escrow", payment_terms=terms)
    assert ids(run(doc(("Pricing", _structured_payment_terms(terms))), facts)) == []


def test_meaning_checks_skip_contract_boilerplate() -> None:
    facts = ExportFacts(format="pdf", upwork_safe=True, pricing_total=1000,
                        payment_terms=PaymentTerms(type="upwork_escrow", advance_percent=20))
    boiler = "Client shall pay all invoices within thirty (30) days, net 30. HOYACK DISCLAIMS ALL WARRANTIES. lost capacity utilization. Total fees $9,999."
    text = doc(contract=[("3.2 Fees", boiler, False), ("Fees and Payment", "Payment through Upwork escrow.", True)])
    assert ids(run(text, facts)) == []
    sow_bad = doc(contract=[("Fees and Payment", "Each release carries a 30-day warranty.", True)])
    assert ids(run(sow_bad, facts)) == ["warranty_language"]


def test_warranty_language_warns_but_skips_negations() -> None:
    assert ids(run(doc(("Solutions That Define Success", "We guarantee 99.9% uptime.")), ExportFacts(format="pdf"))) == ["warranty_language"]
    assert run(doc(("Pricing", "x warranty")), ExportFacts(format="pdf")).findings[0].severity == "warn"
    assert ids(run(doc(("Pricing", "Hoyack provides no warranty.")), ExportFacts(format="pdf"))) == []


@pytest.mark.parametrize("text", ["That timing warrants investigation.", "Neither is a guaranteed result.", "The result isn't guaranteed.",
                                  "Targets are aspirations, not promises, commitments or guarantees."])
def test_warranty_language_skips_hedges_and_the_bare_verb(text) -> None:
    assert ids(run(doc(("Solutions That Define Success", text)), ExportFacts(format="pdf"))) == []


@pytest.mark.parametrize("text", ["Current measures and non-guaranteed business goals",
                                  "NON-GUARANTEED goals are planning assumptions."])
def test_warranty_language_skips_non_guaranteed_compound(text) -> None:
    assert ids(run(doc(("Issues You Face", text)), ExportFacts(format="pdf"))) == []


@pytest.mark.parametrize("text", [
    "These are non-guaranteed goals and we guarantee delivery.",
    "These are non-guaranteed goals; we guarantee uptime.",
    "These are non-guaranteed goals. Each release carries a warranty.",
    "Non-guaranteed goals accompany guaranteed delivery.",
])
def test_non_guaranteed_compound_does_not_license_a_separate_promise(text) -> None:
    assert ids(run(doc(("Issues You Face", text)), ExportFacts(format="pdf"))) == ["warranty_language"]


@pytest.mark.parametrize("text", ["These goals are not non-guaranteed.",
                                  "We offer no non-guaranteed outcomes.",
                                  "These are non-non-guaranteed results.",
                                  "These are not-non-guaranteed results."])
def test_non_guaranteed_double_negations_remain_flagged(text) -> None:
    assert ids(run(doc(("Issues You Face", text)), ExportFacts(format="pdf"))) == ["warranty_language"]


@pytest.mark.parametrize("text", ["We guarantee 99.9% uptime.", "Hoyack warrants that the code is defect-free.",
                                  "Each release carries a 30-day warranty.", "There is no SOW change; we guarantee uptime.",
                                  "We warrant the deliverables for 90 days.", "We cannot promise dates but we guarantee quality."])
def test_warranty_language_still_hits_offers(text) -> None:
    assert ids(run(doc(("Solutions That Define Success", text)), ExportFacts(format="pdf"))) == ["warranty_language"]


# Walk 2026-12-23 (B4): the export said nothing about these promises, which nobody gave.
@pytest.mark.parametrize("text", [
    "The new setup is designed for 99.9% uptime.", "We keep availability at 99.95 percent.", "Email is available 99.9% of the time.",
    "You get an uptime of 100%.", "The move has zero impact on your patient schedule.", "We migrate with zero downtime.",
    "There will be no downtime.", "The switch happens without any disruption.", "Expect a zero-downtime migration.",
    "The work has no impact on your patients.", "Our plan: no lost mail, no downtime and one contact.",
    "Your site will be up 99.9% of the time.", "Your clinic will never be offline.", "The move brings zero data loss.",
    "Nothing will be lost in the move.", "We migrate without interrupting your patients.", "Plan a downtime-free migration.",
    "There is no loss of service.", "You get 99,9% uptime.",
    # What the client asked for does not excuse our own promise in the same sentence.
    "You asked for 99.9% uptime, and we deliver it.", "Your goal is zero downtime, which our plan gives you.",
    "Your current site moves with zero downtime.",
])
def test_uptime_figures_and_zero_impact_are_promises(text) -> None:
    report = run(doc(("Solutions That Define Success", text)), ExportFacts(format="pdf"))
    assert ids(report) == ["warranty_language"] and report.findings[0].severity == "warn"
    assert report.findings[0].message.endswith("Keep it only if your scope or your rules say so.")


@pytest.mark.parametrize("text", [
    "We do not promise zero downtime.", "This is no promise of zero downtime.", "There is no 99.9% uptime commitment here.", "I can't promise 99.9% uptime.", "No uptime figure is agreed.", "Plan for some downtime.",
    "About 95% of your orders are typed twice.", "The team is available 3 days a week and 95% of orders are in scope.",
    "This has no impact on the price.", "The impact on your schedule is small.", "Downtime costs you half a day.",
    "Your goal is zero downtime.", "You asked for 99.9% uptime.", "You reported no outages last year.",
    "Your current provider promised 99.9% uptime and missed it.", "The uptime was 99.9% last year.",
    "Hosting uptime of 99.9% is excluded.", "We answer 95% of the time by email.", "Lost data is not in scope.",
    "Each failed row waits for a person to handle, so nothing is lost.",
])
def test_other_words_about_impact_and_uptime_pass(text) -> None:
    assert ids(run(doc(("Solutions That Define Success", text)), ExportFacts(format="pdf"))) == []


def test_a_past_project_may_state_its_uptime() -> None:
    facts = ExportFacts(format="pdf")
    assert ids(run(doc(("Relevant Experience", "Moved a clinic with zero downtime and 99.9% uptime since.")), facts)) == []
    assert ids(run(doc(("Relevant Experience", "We guarantee the same for you.")), facts)) == ["warranty_language"]


def test_each_promise_is_named_once_and_a_guarantee_names_its_whole_sentence() -> None:
    text = "We guarantee 99.9% uptime with no downtime. It is built for 99.9% uptime and has zero impact on your day."
    report = run(doc(("Solutions That Define Success", text)), ExportFacts(format="pdf"))
    assert [f.message.split(".")[0] for f in report.findings] == [
        "This promises a guarantee or a warranty", "This promises an uptime figure", "This promises no impact or no downtime"]


def test_the_promise_message_is_true_for_a_firm_without_a_policy() -> None:
    messages = [f.message for f in run(doc(("Pricing", "Each release carries a 30-day warranty. We run at 99.9% uptime.")),
                                       ExportFacts(format="pdf")).findings]
    assert len(messages) == 2 and not any("policy" in m or "conflict" in m for m in messages)


def test_stray_dollars_warns_outside_pricing_sections() -> None:
    facts = ExportFacts(format="pdf")
    assert ids(run(doc(("Executive Summary", "for $48,000 you get")), facts)) == ["stray_dollars"]
    allowed = doc(("Pricing", "$48,000"), ("Relevant Experience", "raised $50 million"), ("Appendix A — Range", "$1,200"))
    assert ids(run(allowed, facts)) == []
    nested = ExportText(sections=[Section(heading="Milestones", top="Pricing", text="M1 $1,600")])
    assert ids(run(nested, facts)) == []


@pytest.mark.parametrize("snippet", ["our margin", "a margin of 35%", "blended cost rate", "the 10% gross-up", "Upwork fee", "rate floor", "our bench utilization"])
def test_internal_leak_blocks(snippet) -> None:
    report = run(doc(("Pricing", f"Note: {snippet} applies.")), ExportFacts(format="pdf"))
    assert ids(report) == ["internal_leak"] and report.findings[0].severity == "block"


def test_internal_leak_ignores_client_business_terms() -> None:
    text = doc(("Issues You Face", "Rising costs squeeze your margins and technician utilization; fleet utilization is unknown."))
    assert ids(run(text, ExportFacts(format="pdf"))) == []


def test_layout_overflow_warns_from_pdf_pages() -> None:
    pages = ["cover", "toc", "history", "Issues You Face ...", "more", "Solutions That Define Success"]
    report = run(doc(("Issues You Face", "x"), pages=pages), ExportFacts(format="pdf"))
    assert ids(report) == ["layout_overflow"] and report.findings[0].severity == "warn"
    assert ids(run(doc(("Issues You Face", "x"), pages=pages), ExportFacts(format="pdf", is_gov=True))) == []


def test_layout_overflow_ignores_the_glance_pointer_to_scope_limitations() -> None:
    pages = ["cover", "toc", "history", "- page 4 - See Scope Limitations (Phase 1).", "overview", "Scope Limitations (Phase 1) ...", "Pricing ..."]
    assert ids(run(doc(("Overview & Objectives", "x"), pages=pages), ExportFacts(format="pdf"))) == []


def test_severity_overrides_and_off() -> None:
    text = doc(("Overview & Objectives", "TBD and $5"))
    assert {f.severity for f in run(text, ExportFacts(format="pdf"), {"placeholder": "warn"}).findings} == {"warn"}
    assert ids(run(text, ExportFacts(format="pdf"), {"placeholder": "off", "stray_dollars": "off"})) == []


def test_findings_are_capped_per_check() -> None:
    text = doc(("Overview & Objectives", " ".join(["TBD"] * 60)))
    report = run(text, ExportFacts(format="pdf"))
    assert len(report.findings) == MAX_FINDINGS_PER_CHECK + 1 and "more" in report.findings[-1].message


def test_gov_facts_skip_payment_and_totals() -> None:
    text = doc(("Volume II Price", "Total price $5,000, net 30, escrow"))
    assert ids(run(text, ExportFacts(format="pdf", is_gov=True))) == []


def test_visual_unapproved_names_the_ready_count() -> None:
    """§3.12 OI-ALT: the warn names how many pictures wait; with none ready the cover is still being made."""
    text = doc(("Pricing", "x"))
    (hit,) = check_visual_unapproved(text, ExportFacts(format="pdf", visual_pending=["cover"], visual_ready={"cover": 2}))
    assert hit.message == ("No cover is picked: 2 pictures are ready. Pick one or choose no cover under Advanced options, Cover artwork, or turn "
                           "covers off.")
    (hit,) = check_visual_unapproved(text, ExportFacts(format="pdf", visual_pending=["cover"], visual_ready={"cover": 1}))
    assert hit.message.startswith("No cover is picked: 1 picture is ready.")
    (hit,) = check_visual_unapproved(text, ExportFacts(format="pdf", visual_pending=["cover"]))
    assert hit.message == "The cover picture is still being made, so this file has none."


def test_budget_unstated_fires_and_stays_silent() -> None:
    from app.services.export_check.checks import check_budget_unstated
    facts = ExportFacts(format="pdf", client_budget=55000)
    named = doc(("Pricing", "| Your stated budget | $55,000 |"), ("Executive Summary", "Your $55,000 budget covers it."))
    assert check_budget_unstated(named, facts) == []
    assert [h.section for h in check_budget_unstated(doc(("Pricing", "| Your stated budget | $55,000 |"), ("Executive Summary", "Thanks.")), facts)] == ["Executive Summary"]
    over = ExportFacts(format="pdf", client_budget=55000, budget_over=True)
    assert [h.section for h in check_budget_unstated(named, over)] == ["Pricing", "Executive Summary"]
    stated = doc(("Pricing", "This price is $11,500 (21%) above your stated budget of $55,000."),
                 ("Executive Summary", "This price is $11,500 (21%) above your\nstated budget of $55,000."))
    assert check_budget_unstated(stated, over) == []
    assert check_budget_unstated(doc(("Pricing", "x")), ExportFacts(format="pdf")) == []
    monthly = ExportFacts(format="pdf", client_monthly_budget=25000)
    assert [h.section for h in check_budget_unstated(doc(("Pricing", "up to $25,000/month"), ("Executive Summary", "x")), monthly)] == ["Executive Summary"]


@pytest.mark.parametrize("snippet", ["must be resolved before submission", "the bid team will confirm", "deferred to intake",
                                     "see QA:ef0e1d35", "covered in qualifications_past_performance"])
def test_internal_wording_warns(snippet) -> None:
    report = run(doc(("Overview & Objectives", f"Note: {snippet}.")), ExportFacts(format="pdf"))
    assert ids(report) == ["internal_wording"] and report.findings[0].severity == "warn"


def test_internal_wording_silent_on_ordinary_prose() -> None:
    assert ids(run(doc(("Overview & Objectives", "Administrative appendices follow the submission of each deliverable.")), ExportFacts(format="pdf"))) == []


def test_stray_dollars_skips_the_budget_figures_and_sentences() -> None:
    from app.services.export_check.checks import check_stray_dollars
    facts = ExportFacts(format="pdf", client_budget=55000, client_monthly_budget=25000)
    text = doc(("Executive Summary", "This price is $11,500 (21%) above your stated budget of $55,000. "
                                     "Your $25,000 monthly band holds. Also $4,000 elsewhere."))
    assert [h.message for h in check_stray_dollars(text, facts)] == ["Dollar amount $4,000 outside Pricing and the contract"]


@pytest.mark.parametrize("terms, sentence", [
    (PaymentTerms(type="net", advance_percent=0, net_days=30),
     "Payment terms: Hoyack will invoice on acceptance of each milestone, with payment due 30 days after invoice."),
    (PaymentTerms(type="net", advance_percent=20, net_days=30),
     "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit, credited against the "
     "milestone acceptance invoices. Hoyack will invoice on acceptance of each milestone, with payment due 30 days after invoice."),
    (PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=22750, term_months=6),
     "Payment terms: Hoyack will invoice a flat monthly fee of $22,750 at the start of each month for 6 months; invoices are due within 15 days."),
    (PaymentTerms(type="deposit_monthly", advance_percent=20, monthly_ceiling=11400),
     HOURLY_SENTENCE + " Monthly invoices will not exceed $11,400."),
])
def test_payment_conflict_silent_on_the_method_sentences(terms, sentence) -> None:
    table = "| Fixed price | $66,500 |\n| Monthly fee | $22,750/month for 6 months |\n| Pace | 15 hrs/week |"
    assert "payment_conflict" not in ids(run(doc(("Pricing", f"{table}\n\n{sentence}")), ExportFacts(format="pdf", payment_terms=terms)))


def test_internal_wording_ignores_gov_markdown_anchor_metadata_but_checks_visible_labels():
    from app.services.export_check.extract import from_markdown
    from app.services.export_check.checks import check_internal_wording

    clean = from_markdown('# Table of Contents\n\n- [1. Executive Summary](#executive_summary)\n\n<a id="executive_summary"></a>\n\n## 1. Executive Summary\n\nSupported client prose.')
    assert check_internal_wording(clean, ExportFacts(format="md")) == []
    visible = from_markdown('# Technical Approach\n\n[qualifications_past_performance](#qualifications_past_performance) and bare schedule_deliverables.')
    hits = check_internal_wording(visible, ExportFacts(format="md"))
    assert len(hits) == 2
    assert {hit.message for hit in hits} == {
        "Internal wording in client text: 'qualifications_past_performance'",
        "Internal wording in client text: 'schedule_deliverables'",
    }


def test_stray_dollars_skips_provisional_estimates_but_still_hits_a_bare_figure() -> None:
    facts = ExportFacts(format="pdf")
    provisional = doc(("Solutions That Define Success", "Running costs are about $1,800 a month, assuming 40,000 calls. "
                                                        "The scanners are estimated at $2,400-$3,100."))
    assert ids(run(provisional, facts)) == []
    exhibit = ExportText(sections=[Section(heading="Hardware estimate (third-party, provisional)", top="Solutions That Define Success",
                                           text="| Scanner | $600 |")])
    assert ids(run(exhibit, ExportFacts(format="md"))) == []
    bare = doc(("Solutions That Define Success", "Running costs are about $1,800 a month, assuming 40,000 calls. The build is $40,000."))
    report = run(bare, facts)
    assert ids(report) == ["stray_dollars"] and "$40,000" in report.findings[0].message
