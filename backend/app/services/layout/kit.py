"""The layout kit (the layout editor's output, checked item by item before the export uses it). Task 7 adds the two models the registry reads;
Task 8 extends it in place.

Import rules (Global Constraints): the module-level imports stay pydantic, typing, hashlib, re, types.SimpleNamespace,
layout.report and layout.holes.LIMITS. Everything from export_check, adversarial, document_service and layout.registry is
imported inside the functions that need it (Task 8): export_check/checks.py imports export_check/model.py, which imports
layout/report.py, so a module-level import of either here would be a cycle that leaves ExportFacts undefined."""

from typing import Literal

from pydantic import BaseModel

from app.services.layout.report import Declined  # noqa: F401  (re-exported: kit.Declined is the one name every task uses)


class RiskRow(BaseModel):
    """One risk, as the heat map and the register table read it (the owner's Low / Medium / High scale)."""

    risk: str
    likelihood: Literal["Low", "Medium", "High"]
    impact: Literal["Low", "Medium", "High"]
    mitigation: str
    owner: str | None = None


class ChartCandidate(BaseModel):
    """A chart or table the layout editor nominates for a section; `rows` stay None for a numeric kind (registry code computes them)."""

    section: str
    kind: str
    rows: list[dict] | None = None
    source_quotes: list[str] = []
    replaces: list[str] = []
    title: str | None = None
    assumption: str | None = None

