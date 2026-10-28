# backend/tests/test_exhibits.py
import json

import pytest

from app.schemas.proposal_writer import Exhibit, PricingCostModel, ProposalDraft
from app.services import exhibits as ex


def table(**overrides) -> Exhibit:
    base = dict(title="Capacity options", intro="Two staffing options.", columns=["Team", "Finish"], rows=[["6 people", "Mar 31, 2027"]], source="writer")
    base.update(overrides)
    return Exhibit(**base)


def draft(**overrides) -> ProposalDraft:
    base = dict(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s", scope_limitations=[], pricing="p", executive_summary="e", adversarial_estimate_notes=[])
    base.update(overrides)
    return ProposalDraft(**base)


def cost_model(tasks_per_milestone: int = 2, note: str | None = "Mapping work") -> PricingCostModel:
    return PricingCostModel(
        billing_rate=160,
        milestones=[
            dict(milestone=f"M{m}", scope="s", hours=10, estimate=1600, tasks=[dict(task=f"Task {m}.{t}", hours=2.5, notes=note) for t in range(tasks_per_milestone)])
            for m in (1, 2)
        ],
    )


def test_a_valid_exhibit_has_no_problems() -> None:
    assert ex.validate_exhibit(table(rows=[["6 people", "20% of scope by Dec 31"], ["4 people", "120.5 hours"]])) == []


@pytest.mark.parametrize("cell", ["$5", "$ 5,000", "5,000 USD", "12 dollars", "USD 300", "1 Dollar"])
def test_currency_is_rejected_in_cells(cell: str) -> None:
    assert any("currency" in p for p in ex.validate_exhibit(table(rows=[["6 people", cell]])))


def test_currency_is_rejected_in_title_intro_and_columns() -> None:
    assert ex.validate_exhibit(table(title="Costs $5"))
    assert ex.validate_exhibit(table(intro="Total 10 USD."))
    assert ex.validate_exhibit(table(columns=["Team", "Rate $160/h"]))


def test_shape_and_size_limits() -> None:
    assert any("row 1" in p for p in ex.validate_exhibit(table(rows=[["only one cell"]])))
    assert ex.validate_exhibit(table(columns=["Only"], rows=[["x"]]))
    assert ex.validate_exhibit(table(columns=[f"c{i}" for i in range(9)], rows=[["x"] * 9]))
    assert ex.validate_exhibit(table(rows=[]))
    assert ex.validate_exhibit(table(rows=[["a", "b"]] * 61))
    assert ex.validate_exhibit(table(title=""))
    assert ex.validate_exhibit(table(title="t" * 121))
    assert ex.validate_exhibit(table(intro="i" * 601))
    assert ex.validate_exhibit(table(rows=[["a", "b" * 301]]))


@pytest.mark.parametrize("cell", ["a | b", "<b>x</b>", "line\nbreak"])
def test_markup_and_newlines_are_rejected(cell: str) -> None:
    assert ex.validate_exhibit(table(rows=[["6 people", cell]]))


def test_task_breakdown_lists_every_task_in_order_without_dollars() -> None:
    built = ex.build_task_breakdown_exhibit(cost_model())
    assert built.source == "computed" and built.title == "Milestone task breakdown"
    assert built.columns == ["Milestone", "Task", "Hours", "Notes"]
    assert built.rows[0] == ["M1", "Task 1.0", "2.5", "Mapping work"]
    assert [r[1] for r in built.rows] == ["Task 1.0", "Task 1.1", "Task 2.0", "Task 2.1"]
    assert ex.validate_exhibit(built) == []


def test_task_breakdown_blanks_a_note_with_dollars_and_cleans_markup() -> None:
    built = ex.build_task_breakdown_exhibit(cost_model(note="Costs $4,000 | extra\nline"))
    assert {row[3] for row in built.rows} == {""}
    model = cost_model()
    model.milestones[0].tasks[0].task = "Plan | specify"
    assert ex.build_task_breakdown_exhibit(model).rows[0][1] == "Plan / specify"


def test_task_breakdown_is_none_without_tasks() -> None:
    assert ex.build_task_breakdown_exhibit(None) is None
    assert ex.build_task_breakdown_exhibit(cost_model(tasks_per_milestone=0)) is None


def test_task_breakdown_over_sixty_rows_fails_validation() -> None:
    built = ex.build_task_breakdown_exhibit(cost_model(tasks_per_milestone=31))
    assert len(built.rows) == 62 and ex.validate_exhibit(built)


def test_empty_exhibits_are_left_out_of_serialized_drafts() -> None:
    assert "exhibits" not in draft().model_dump()
    assert "exhibits" not in json.loads(draft().model_dump_json())
    assert draft(exhibits=[table()]).model_dump()["exhibits"][0]["title"] == "Capacity options"
    assert draft().exhibits == []


def test_writer_shaped_exhibits_are_coerced_and_junk_is_dropped() -> None:
    parsed = ProposalDraft.model_validate({**draft().model_dump(), "exhibits": ["junk", {"title": "T", "columns": ["A", 2], "rows": [[1, None]]}]})
    assert len(parsed.exhibits) == 2
    assert parsed.exhibits[0].title == "junk" and ex.validate_exhibit(parsed.exhibits[0])
    assert parsed.exhibits[1].columns == ["A", "2"] and parsed.exhibits[1].rows == [["1", ""]]
    missing = ProposalDraft.model_validate({**draft().model_dump(), "exhibits": [{"title": "No columns"}]})
    assert missing.exhibits[0].columns == [] and ex.validate_exhibit(missing.exhibits[0])


def test_intro_line_breaks_are_rejected() -> None:
    assert any("line breaks" in p for p in ex.validate_exhibit(table(intro="Intro line\n# Executive Summary")))
    assert any("line breaks" in p for p in ex.validate_exhibit(table(intro="a\rb")))


@pytest.mark.parametrize("note, kept", [("Plan founder-led delivery; Brandon's attendance is not assumed.", ""),
                                        ("Not Brandon-only execution.", ""), ("CEO-only review.", ""), ("Mapping work", "Mapping work")])
def test_task_breakdown_blanks_internal_staffing_notes(note, kept) -> None:
    assert {row[3] for row in ex.build_task_breakdown_exhibit(cost_model(note=note)).rows} == {kept}


def test_a_third_party_estimate_exhibit_may_carry_currency_and_no_other_may() -> None:
    from app.schemas.proposal_writer import Exhibit
    from app.services import exhibits as ex

    table = dict(columns=["Item", "Range"], rows=[["Barcode scanners", "$2,400-$3,100, assuming 4 stations"]], source="writer")
    assert ex.validate_exhibit(Exhibit(title="Hardware estimate (third-party, provisional)", **table)) == []
    assert any("currency" in p for p in ex.validate_exhibit(Exhibit(title="Hardware estimate", **table)))
    assert any("currency" in p for p in ex.validate_exhibit(Exhibit(title="Our fee estimate (third-party, provisional) notes", **table)))
