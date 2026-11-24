import app.services.document_service as docs
from app.models import Client, Proposal
from app.schemas.proposal_writer import Exhibit, PricingCostModel, ProposalDraft
from app.services import msa_fields as mf

PRICING = "| Milestone | Hours | Estimate |\n| --- | ---: | ---: |\n| M1 | 10 | $1,600 |\n\nPayment terms: ... Each production release carries a 30-day warranty."


def proposal(**kw) -> Proposal:
    base = dict(client_id=Client().id, title="LMI Connected Operations", msa_template="MSA-2026.md")
    base.update(kw)
    return Proposal(**base)


def client(**kw) -> Client:
    base = dict(company_name="Lighting Maintenance Inc.", contact_name="Michael Yoder")
    base.update(kw)
    return Client(**base)


def draft(exhibits=None, **kw) -> ProposalDraft:
    base = dict(
        overview_objectives="o", issues_you_face="i", solutions_that_define_success="s",
        scope_limitations=["Hosting is excluded.", "R-047 is not priced."], pricing=PRICING, executive_summary="e",
        adversarial_estimate_notes=[],
        pricing_model=PricingCostModel(billing_rate=160, milestones=[dict(milestone="M1 — Planning", scope="Plan | specify", hours=1485.9, estimate=237744, tasks=[dict(task="Plan", hours=1485.9)])]),
        exhibits=exhibits or [],
    )
    base.update(kw)
    return ProposalDraft(**base)


def table(title, section=None, source="writer") -> Exhibit:
    return Exhibit(title=title, columns=["A", "B"], rows=[["1", "2"]], source=source, sow_section=section)


def test_defaults_client_and_project_values() -> None:
    values = mf.msa_field_values(proposal(), client(), None)
    assert values["governing_law_state"] == "Texas" and values["forum_location"] == "Bexar County, Texas"
    assert values["client_legal_name"] == "Lighting Maintenance Inc."
    assert values["client_signatory_name"] == values["client_project_manager"] == "Michael Yoder"
    assert values["project_name"] == "LMI Connected Operations"
    assert values["hoyack_project_manager"] == "Brandon Cross"
    assert values["client_notice_address"] == "Unknown address" and values["client_signatory_title"] == "Authorized representative"


def test_fill_replaces_plain_and_escaped_keys_and_reports_missing() -> None:
    text, missing = mf.fill_msa("A {{client_legal_name}} B {{client\\_entity\\_type}} C {{client_notice_address}} {{client_entity_type}}", {"client_legal_name": "LMI"})
    assert text == f"A LMI B {mf.BLANK} C {mf.BLANK} {mf.BLANK}"
    assert missing == ["client_entity_type", "client_notice_address"]


def test_commitment_package_off_by_default_and_on_when_set() -> None:
    off = mf.msa_field_values(proposal(), client(), None)
    assert off["commitment_package_applicability_clause"] == mf.COMMITMENT_OFF_CLAUSE
    assert off["minimum_monthly_commitment_amount"] == "0.00" and off["early_termination_fee_months"] == "zero (0)"
    on = mf.msa_field_values(proposal(msa_fields_json='{"commitment_package": true, "minimum_monthly_commitment_amount": "25,000.00"}'), client(), None)
    assert on["commitment_package_applicability_clause"] == mf.COMMITMENT_ON_CLAUSE
    assert on["minimum_monthly_commitment_amount"] == "25,000.00" and "early_termination_fee_months" not in on


def test_upwork_clause_only_in_upwork_safe_mode() -> None:
    plain = mf.msa_field_values(proposal(), client(), draft())
    safe = mf.msa_field_values(proposal(upwork_safe=True), client(), draft())
    assert mf.UPWORK_PAYMENT_CLAUSE not in plain["commitment_package_applicability_clause"] + plain["sow_fees_rates_and_payment_terms"]
    assert safe["commitment_package_applicability_clause"].endswith(mf.UPWORK_PAYMENT_CLAUSE)
    assert safe["sow_fees_rates_and_payment_terms"].endswith(mf.UPWORK_PAYMENT_CLAUSE)


def test_sow_sections_from_the_draft() -> None:
    values = mf.msa_field_values(proposal(), client(), draft())
    assert '"LMI Connected Operations"' in values["sow_scope_product_and_specifications"]
    schedule = values["sow_schedule_milestones_and_responsibilities"]
    assert "Fees and Payment" in schedule and "$" not in schedule
    assert values["sow_fees_rates_and_payment_terms"].startswith(PRICING)
    support = values["sow_support_and_maintenance"]
    assert "warrant" not in support.lower()
    assert "- Hosting is excluded." in values["sow_additional_project_details"]


def test_support_section_never_mentions_a_warranty() -> None:
    for fields in ('{"sow_warranty_days": 45}', "{}"):
        support = mf.msa_field_values(proposal(msa_fields_json=fields), client(), draft())["sow_support_and_maintenance"]
        assert "warrant" not in support.lower() and "Section 2.3" in support

def test_schedules_are_numbered_in_sow_order_and_placed_by_section() -> None:
    items = [table("Range", None), table("Tasks", None, "computed"), table("Workflows", "scope")]
    grouped = mf.sow_schedules(items)
    assert [(label, ex.title) for label, ex in grouped["scope"]] == [("Schedule A-1", "Workflows")]
    assert [(label, ex.title) for label, ex in grouped["schedule"]] == [("Schedule A-2", "Tasks")]
    assert [(label, ex.title) for label, ex in grouped["additional"]] == [("Schedule A-3", "Range")]
    values = mf.msa_field_values(proposal(), client(), draft(items))
    assert "### Schedule A-2 — Tasks" in values["sow_schedule_milestones_and_responsibilities"]
    assert "### Schedule A-1 — Workflows" in values["sow_scope_product_and_specifications"]
    assert "### Schedule A-3 — Range" in values["sow_additional_project_details"]


def test_scalar_values_and_overrides_are_single_line() -> None:
    values = mf.msa_field_values(proposal(msa_fields_json='{"client_entity_type": "corporation\\n# Injected"}'), client(company_name="LMI  \n Inc."), None)
    assert values["client_entity_type"] == "corporation # Injected"
    assert values["client_legal_name"] == "LMI Inc."


def test_binds_schedules_detects_the_sow_placeholder() -> None:
    assert mf.binds_schedules("x {{sow_schedule_milestones_and_responsibilities}} y")
    assert mf.binds_schedules("x {{sow\\_schedule\\_milestones\\_and\\_responsibilities}} y")
    assert not mf.binds_schedules("# Master Services Agreement\n\nno placeholders")


def test_schedule_section_refers_to_fees_instead_of_duplicating_the_table() -> None:
    schedule = mf.msa_field_values(proposal(), client(), draft())["sow_schedule_milestones_and_responsibilities"]
    assert "| Milestone |" not in schedule and "Fees and Payment" in schedule


def test_commitment_package_is_strictly_boolean() -> None:
    values = mf.msa_field_values(proposal(msa_fields_json='{"commitment_package": "false"}'), client(), None)
    assert values["commitment_package_applicability_clause"] == mf.COMMITMENT_OFF_CLAUSE


def test_upwork_clause_covers_notices() -> None:
    assert "Section 14" in mf.UPWORK_PAYMENT_CLAUSE and "Upwork" in mf.UPWORK_PAYMENT_CLAUSE


def test_client_legal_details_fill_the_msa() -> None:
    values = mf.msa_field_values(proposal(), client(legal_name="Lighting Maintenance, Inc.", entity_type="corporation", formation_jurisdiction="Ohio"), None)
    assert values["client_legal_name"] == "Lighting Maintenance, Inc."
    assert values["client_entity_type"] == "corporation" and values["client_formation_jurisdiction"] == "Ohio"
    assert mf.msa_field_values(proposal(), client(), None)["client_legal_name"] == "Lighting Maintenance Inc."


def test_generic_words_fill_missing_client_fields() -> None:
    values, gaps = mf.msa_values_and_gaps(proposal(), client(address="   ", contact_title="CEO"), None)
    assert values["client_formation_jurisdiction"] == "privately held"
    assert values["client_entity_type"] == "company"
    assert values["client_notice_address"] == "Unknown address"
    assert values["client_legal_name"] == "Lighting Maintenance Inc."
    assert gaps == ["client_entity_type", "client_formation_jurisdiction", "client_notice_address"]


def test_generic_words_for_signatory_when_no_contact() -> None:
    values, gaps = mf.msa_values_and_gaps(proposal(), client(contact_name=None, contact_title=None), None)
    assert values["client_signatory_name"] == "Authorized signatory"
    assert values["client_signatory_title"] == "Authorized representative"
    assert values["client_project_manager"] == "Client's designated project manager"
    assert set(gaps) >= {"client_signatory_name", "client_signatory_title", "client_project_manager"}


def test_override_removes_the_gap() -> None:
    values, gaps = mf.msa_values_and_gaps(proposal(msa_fields_json='{"client_entity_type": "corporation"}'), client(), None)
    assert values["client_entity_type"] == "corporation" and "client_entity_type" not in gaps


def test_no_client_at_all_prints_private_company() -> None:
    values, gaps = mf.msa_values_and_gaps(proposal(), None, None)
    assert values["client_legal_name"] == "Private company" and "client_legal_name" in gaps


def test_fill_msa_reports_no_client_key_missing() -> None:
    text = "{{client_legal_name}}, a {{client_formation_jurisdiction}} {{client_entity_type}} at {{client_notice_address}}"
    filled, missing = mf.fill_msa(text, mf.msa_field_values(proposal(), client(), None))
    assert missing == [] and filled == "Lighting Maintenance Inc., a privately held company at Unknown address"


def test_whitespace_only_override_still_prints_the_generic_word() -> None:
    values, gaps = mf.msa_values_and_gaps(proposal(msa_fields_json='{"client_entity_type": "   "}'), None, None)
    assert values["client_entity_type"] == "company" and "client_entity_type" in gaps


def test_unknown_address_clause_is_dropped_when_the_address_is_a_gap():
    text = ("and {{client_legal_name}}, a {{client_formation_jurisdiction}} {{client_entity_type}} with offices located at "
            "{{client_notice_address}} (“Client”).")
    values, gaps = mf.msa_values_and_gaps(proposal(), client(), None)
    assert mf.fill_msa(mf.drop_unknown_address(text, gaps), values)[0] == "and Lighting Maintenance Inc., a privately held company (“Client”)."
    assert mf.drop_unknown_address(text, []) == text
    assert "offices" not in mf.drop_unknown_address(text.replace("client_notice_address", "client\\_notice\\_address"), gaps)
    assert "Unknown address" not in docs._fill_msa_template(text, proposal(), client(), None)
    assert values["client_notice_address"] == "Unknown address"


from app.schemas.proposal_writer import EngagementTerm

TERM_SENTENCE = ("Term: notwithstanding Section 5.1.1, this Statement of Work runs for an initial six months and then month to month; "
                 "either Party may end it on thirty (30) days' notice.")


def _with_term(term) -> ProposalDraft:
    d = draft()
    return d.model_copy(update={"pricing_model": d.pricing_model.model_copy(update={"engagement_term": term})})


def test_month_to_month_term_prints_the_sow_sentence_and_keeps_5_1_1_standard() -> None:
    values = mf.msa_field_values(proposal(), client(), _with_term(EngagementTerm(initial_months=6, then="month_to_month")))
    assert values["sow_additional_project_details"].startswith(TERM_SENTENCE + "\n\nExclusions and conditions:")
    assert values["initial_term_months"] == values["renewal_term_months"] == "twelve (12)"


def test_term_sentence_variants() -> None:
    assert mf.sow_term_sentence(EngagementTerm(initial_months=None, then="month_to_month")) == (
        "Term: notwithstanding Section 5.1.1, this Statement of Work runs month to month; either Party may end it on thirty (30) days' notice.")
    assert "an initial 18 months" in mf.sow_term_sentence(EngagementTerm(initial_months=18))
    assert mf.sow_term_sentence(EngagementTerm(initial_months=6, then="renew")) is None   # rc.3 prints only the month-to-month ask
    assert mf.sow_term_sentence(None) is None


def test_subscription_without_a_term_ask_gives_no_sentence_and_an_override_wins() -> None:
    plain = mf.msa_field_values(proposal(pricing_method="subscription"), client(), draft())
    assert "Term: notwithstanding" not in plain["sow_additional_project_details"] and plain["initial_term_months"] == "twelve (12)"
    owned = mf.msa_field_values(proposal(msa_fields_json='{"sow_additional_project_details": "Owner text."}'), client(),
                                _with_term(EngagementTerm(initial_months=6)))
    assert owned["sow_additional_project_details"] == "Owner text."


def test_msa_fields_imports_first_in_a_fresh_interpreter():
    """msa_fields and defaults_snapshot read each other; neither may need the other to import first."""
    import subprocess
    import sys

    for module in ("app.services.msa_fields", "app.services.defaults_snapshot"):
        result = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path[:0] = {sys.path!r}; import {module}"],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
