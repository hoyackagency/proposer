"""The layout report: what the layout pass measured, repaired and left, as an optional block on the export's CheckReport.

Imports pydantic and typing only. export_check/model.py imports this module (CheckReport.layout) and export_check/checks.py
imports model.py, so anything heavier here is an import cycle: nothing this module imports may reach export_check, the
renderer, the models or the adversarial package."""

from typing import Literal

from pydantic import BaseModel

KitState = Literal["ready", "stale", "failed", "absent", "running"]
Rung = Literal["glance_fit", "move_up", "chart", "tightened", "filler", "pull_line", "labelled_figure", "resize"]


class Declined(BaseModel):
    item: str
    reason: str
    excerpt: str | None = None  # offending sentence, cut to 80 characters by its writer
    render: int | None = None
    planned_page: int | None = None  # original measuring-render page; item uses the kept page when it can be mapped


class PageOut(BaseModel):
    page: int
    fill: float
    sections: list[str]


class RepairOut(BaseModel):
    page: int
    section: str
    rung: Rung
    detail: str
    kind: str | None = None
    planned_page: int | None = None
    render: int | None = None


class LeftPage(BaseModel):
    page: int
    fill: float
    reason: str
    scope: Literal["body", "front_matter", "contract"] = "body"


class PlacedWording(BaseModel):
    rung: Rung
    section: str
    text: str


class LayoutReport(BaseModel):
    kit_state: KitState
    renders: int
    pages: list[PageOut]
    repairs: list[RepairOut]
    declined: list[Declined]
    kinds_used: list[str]
    left: list[LeftPage]
    wording: list[PlacedWording]
    repaginated: bool = False
    note: str | None = None
    # The cover title's rung when it printed below the display size (document_service.COVER_TITLE_LADDER), and whether the
    # cover spilled onto page 2 even at the smallest rung.
    cover_title: str | None = None
    cover_overflow: bool = False
