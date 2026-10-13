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
