import re
from decimal import Decimal

from app.services import engine_pricing_render as render
from tests.engine_run_fixtures import offer_view

UNSAFE = ("utiliz", "margin", "floor", "gross", "engine unit", "isbsg", "cost rate", "**")


def money_values(text: str, column: int) -> list[Decimal]:
    rows = [line.split("|")[1:-1] for line in text.splitlines() if re.match(r"\| M\d", line)]
    return [Decimal(re.sub(r"[$,]", "", r[column].strip())) for r in rows]


def test_milestone_table_ties_to_the_fee() -> None:
    view = offer_view()
    table = render.milestone_table(view, {})
    assert sum(money_values(table, 3)) == Decimal(view.row["fee"])
    total = next(line for line in table.splitlines() if line.startswith("| Total |"))
    assert f"${Decimal(view.row['fee']):,.2f}" in total


def test_payment_schedule_sums_to_the_fee() -> None:
    view = offer_view()
    table = render.payment_schedule(view)
    assert sum(money_values(table, 1)) + sum(money_values(table, 2)) == Decimal(view.row["fee"])


def test_unknown_and_blank_scope_fall_back_to_titles() -> None:
    view = offer_view()
    first = view.milestones[0]
    table = render.milestone_table(view, {first["id"]: "  ", "M99": "ignored"})
    assert first["titles"][0] in table and "ignored" not in table
    assert "Builds the thing." in render.milestone_table(view, {first["id"]: "Builds the thing."})


def test_premium_rate_only_when_used_and_alternatives_optional() -> None:
    view = offer_view()
    assert "specialized items" not in render.pricing_summary(view, "Terms.")
    assert "specialized items" in render.pricing_summary(view.model_copy(update={"uses_premium": True}), "Terms.")
    lone = view.model_copy(update={"alternatives": []})
    assert render.alternatives(lone) == "" and "Other team sizes" not in render.standard_pricing(lone, {}, "Terms.")
    assert "Other team sizes" in render.standard_pricing(view, {}, "Terms.")


def test_contract_text_never_carries_alternatives() -> None:
    view = offer_view()
    assert "Other team sizes" not in render.contract_fees(view, {}, "Terms.")
    assert "Final completion" in render.contract_schedule(view)


def test_no_internal_words_anywhere() -> None:
    view = offer_view(row_id="R1@30")
    text = (render.standard_pricing(view, {}, "Terms.") + render.gov_content(view, "Terms.")).lower()
    assert not [w for w in UNSAFE if w in text]


def test_facts_block_lists_every_milestone_and_the_total() -> None:
    view = offer_view()
    facts = render.facts_block(view, "Payment terms: X.")
    assert f"${Decimal(view.row['fee']):,.2f}" in facts and all(f"- {m['id']} (" in facts for m in view.milestones)


def test_facts_block_overrides_the_general_pricing_rules() -> None:
    facts = render.facts_block(offer_view(), "")
    assert "target budget" in facts and "Pricing Model Expert" in facts


def test_schedule_is_a_subheading_in_standard_and_gov_text() -> None:
    view = offer_view()
    for text in (render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms.")):
        lines = text.splitlines()
        assert "### Schedule and key dates" in lines
        assert "Schedule and key dates" not in [line for line in lines if not line.startswith("#")]


def test_subheading_renders_as_heading_in_docx_without_a_toc_entry(tmp_path) -> None:
    from docx import Document
    from app.services.document_service import _add_multiline_text, _markdown_text_to_print_html

    doc = Document()
    _add_multiline_text(doc, "Intro.\n\n### Schedule and key dates\n\nBody.")
    headings = [p for p in doc.paragraphs if p.style.name.startswith("Heading")]
    assert [(p.text, p.style.name) for p in headings] == [("Schedule and key dates", "Heading 3")]
    html = _markdown_text_to_print_html("# Table of Contents\n\n- [Pricing](#pricing)\n\n# Pricing\n\n### Schedule and key dates\n\nBody.", tmp_path, "x")
    assert "<h3>Schedule and key dates</h3>" in html
    assert html.count("Schedule and key dates") == 1


def test_mixed_run_with_economics_discloses_no_cost_figures() -> None:
    """A mixed run carries labor cost, delivery cost, margin and markup under outputs.internal; neither the offer
    view nor any rendered pricing text may carry them (NFR-01, ECO-01)."""
    import json
    from decimal import Decimal as D

    from app.estimation.methods.packages import CostInputs, LaborCostBasis
    from app.services.engine_runs.pipeline import run_engines
    from tests.engine_run_fixtures import view_from
    from tests.test_mixed_pipeline import mixed_input

    costs = CostInputs.model_validate({"external": [{"label": "Hosting", "amount": "1200",
                                                     "basis": {"status": "published", "note": "plan price"}}]})
    rates = {"project_management": D(60), "senior": D(80), "engineer_qa": D(50), "devops": D(70)}
    inputs = mixed_input().model_copy(update={"labor_cost": LaborCostBasis(rates=rates), "costs": costs})
    internal = run_engines(inputs).outputs["internal"]
    assert internal["economics"] and all(e["status"] == "calculated" for e in internal["economics"])
    for row_id in ("R1@30", "R2@30"):
        view = view_from(inputs, row_id)
        text = "\n".join([view.model_dump_json(), render.standard_pricing(view, {}, "Terms."),
                          render.gov_content(view, "Terms."), render.facts_block(view, "Terms."),
                          render.contract_fees(view, {}, "Terms."), render.contract_schedule(view)]).lower()
        found = [w for w in ("cost", "margin", "markup", "labor", "delivery_cost", "economics", *UNSAFE) if w in text]
        assert not found, f"{row_id}: {found}"
        assert json.dumps(internal["economics"][0]["delivery_cost"]) not in view.model_dump_json()


# --- at an approved rate ---------------------------------------------------------------------------------------------
def approved_view(rate="150", *, premium=False, row_id="R2@30", **commercial):
    from app.services.engine_runs.schemas import Commercial
    from tests.engine_run_fixtures import SYNTHETIC_PLAN, synthetic_input, view_from

    data = synthetic_input(milestone_plan=SYNTHETIC_PLAN, resources_max=3)
    if premium:
        requirements = list(data.requirements)
        requirements[4] = requirements[4].model_copy(update={"requirement": requirements[4].requirement.model_copy(update={"premium": True})})
        data = data.model_copy(update={"requirements": requirements})
    stamped = Commercial(approved_rate=Decimal(rate), **commercial) if rate else Commercial(**commercial)
    return view_from(data.model_copy(update={"commercial": stamped}), row_id)


def larger_team_sooner(view):
    """The view with each larger team ending before its own row. In the run itself three specialists end on the same day as two."""
    return view.model_copy(update={"alternatives": [
        {**r, "end_date": "2027-04-01"} if r["resources"] > view.row["resources"] else r for r in view.alternatives]})


def test_a_larger_team_that_ends_on_the_same_day_is_not_called_faster() -> None:
    assert "sooner" not in render.alternatives(approved_view())
    assert "Other team sizes. A larger team costs more because of the coordination it needs.\n" in render.alternatives(approved_view(rate=None))


def test_the_alternatives_note_promises_no_higher_price_at_an_approved_rate() -> None:
    view = larger_team_sooner(approved_view())
    assert view.alternatives
    for text in (render.alternatives(view), render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms.")):
        assert "A larger team finishes sooner at the same price." in text
        assert "higher price" not in text and "coordination" not in text
    assert len({r["fee"] for r in view.alternatives} | {view.row["fee"]}) == 1  # the note is true: every row costs the same


def test_the_alternatives_note_is_unchanged_without_an_approved_rate() -> None:
    view = larger_team_sooner(approved_view(rate=None))
    for text in (render.alternatives(view), render.standard_pricing(view, {}, "Terms."), render.gov_content(view, "Terms.")):
        assert "A larger team finishes sooner at a higher price because of the coordination it needs." in text
        assert "at the same price" not in text


def test_a_premium_requirement_at_an_approved_rate_prints_no_other_rate() -> None:
    view = approved_view(premium=True, upwork_safe=True, upwork_fee_percent=Decimal("10"))
    assert view.approved_rate is not None and not view.uses_premium
    terms = "Payment terms apply."
    texts = {"pricing": render.standard_pricing(view, {}, terms), "facts": render.facts_block(view, terms),
             "contract_fees": render.contract_fees(view, {}, terms), "gov": render.gov_content(view, terms)}
    for name, text in texts.items():
        assert "specialized" not in text.lower() and "premium" not in text.lower(), name
        assert set(re.findall(r"\$[\d,]+\.\d\d/hour", text)) <= {"$150.00/hour"}, name
    assert "| Rate | $150.00/hour |" in texts["pricing"] and "| Rate | $150.00/hour |" in texts["contract_fees"]
    hours_by_id = {m["id"]: Decimal(str(m["hours"])) for m in view.milestones}
    for milestone, amount in view.row["milestone_amounts"].items():  # every milestone, premium line included, is hours x 150
        assert Decimal(amount) == (hours_by_id[milestone] * 150).quantize(Decimal("0.01"))


def test_the_same_premium_requirement_without_a_rate_still_prints_its_specialized_rate() -> None:
    view = approved_view(rate=None, premium=True)
    assert view.uses_premium and "Rate for specialized items" in render.pricing_summary(view, "Terms.")
