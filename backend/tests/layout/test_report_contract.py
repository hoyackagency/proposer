"""rc.3 Task 1: the layout report's additive contract (spec §3.1 P6/P7, §3.2 P1/P4, §3.6). A report stored before rc.3 loads."""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.services.layout import report

STORED = {"kit_state": "ready", "renders": 3, "pages": [{"page": 5, "fill": 0.64, "sections": ["Solutions That Define Success"]}],
          "repairs": [{"page": 5, "section": "Solutions That Define Success", "rung": "chart", "detail": "pricing_bar", "kind": "pricing_bar"}],
          "declined": [{"item": "p5", "reason": "no rung closed a small hole"}], "kinds_used": ["pricing_bar"],
          "left": [{"page": 2, "fill": 0.52, "reason": "front matter"}], "wording": [{"rung": "pull_line", "section": "Pricing", "text": "t"}]}


def test_rung_adds_labelled_figure_and_resize() -> None:
    assert get_args(report.Rung) == ("glance_fit", "move_up", "chart", "tightened", "filler", "pull_line", "labelled_figure", "resize")
    with pytest.raises(ValidationError):
        report.PlacedWording(rung="banner", section="Pricing", text="t")


def test_new_fields_are_optional() -> None:
    assert report.Declined(item="candidate x", reason="r").model_dump() == {
        "item": "candidate x", "reason": "r", "excerpt": None, "render": None, "planned_page": None}
    repair = report.RepairOut(page=3, section="Pricing", rung="labelled_figure", detail="risk figure (proposed approach)")
    assert (repair.kind, repair.planned_page, repair.render) == (None, None, None)
    assert report.LeftPage(page=2, fill=0.52, reason="x").scope == "body"
    assert report.LeftPage(page=24, fill=0.11, reason="x", scope="contract").scope == "contract"
    with pytest.raises(ValidationError):
        report.LeftPage(page=2, fill=0.5, reason="x", scope="appendix")


def test_pre_rc3_report_loads_with_defaults() -> None:
    loaded = report.LayoutReport.model_validate(STORED)
    assert (loaded.repaginated, loaded.note) == (False, None)
    assert loaded.left[0].scope == "body" and loaded.declined[0].excerpt is None and loaded.repairs[0].planned_page is None
    assert loaded.declined[0].planned_page is None
