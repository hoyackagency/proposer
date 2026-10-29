"""The chart registry: the owner's chart catalog as code (design §5.4, §5.11, A10).

`REGISTRY` is built from the catalog page's registry JSON (`catalog_registry.json`, the page's REG array vendored verbatim, 34
entries) plus today's other kinds and the design's two extra tables. Each kind carries the page's own fields (tier, fp, min, tpl,
render, assume), its schema, density rule, footprint and drawn height. `choose` is §5.4's selection (section fit, schema and
density, the window on the computed height h, then smallest h, lowest tier, priority, the seed). Pure: no clock, no random source.

Import rules (plan, Global Constraints): this module imports `charts.data` and `layout.kit` at module level; `charts` imports nothing
from `layout`; `kit` reaches this module only inside its functions."""

import hashlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.services.charts import data, render
from app.services.layout.holes import Hole
from app.services.layout.kit import ChartCandidate, RiskRow

CATALOG_PATH = Path(__file__).with_name("catalog_registry.json")

Footprint = Literal["quarter", "half", "full"]
DataSource = Literal["proposal_content", "estimate", "client_data"]
# The class fraction of the page each footprint stands for: the h `choose` falls back to only when height_fraction answers None
# (design §9 call 26). The quarter / half / full class otherwise pre-filters; the computed height decides.
FOOTPRINT_FRACTION = {"quarter": 0.25, "half": 0.50, "full": 1.00}
FOOTPRINTS_FOR_CLASS = {"small": ("quarter",), "medium": ("quarter", "half"), "large": ("half", "full")}   # the §5.3 ladder (Task 9's planner)
TIER_MAP = {1: "proposal_content", 2: "estimate", 3: "client_data"}   # the page numbers its tiers; the design names the field data_source

# A figure that tall still prints as a quarter / half page with its caption (recon charts.md §4.2); 902 px is the 9.4 in body.
QUARTER_MAX_PX, HALF_MAX_PX = 182, 374
MAX_PX = {"quarter": QUARTER_MAX_PX, "half": HALF_MAX_PX, "full": 902}
PAGE_BODY_PX, CAPTION_PX = 902, 32   # the body; one figure's caption line and margins (recon charts.md §4.2: 0.32-0.33 in over the SVG)
TABLE_HEAD_PX, TABLE_ROW_PX = 48, 22
ROW_PX = data.ROW_PX   # head and per-row pixels of the row charts: the specs' own numbers (P26), so h cannot drift from the drawing
MAX_TABLE_ROWS = 12    # readability cap for the half and full tables

# The page's generic section names -> the template's headings (design §5.11). Options / Why Us / Technical Approach are registered,
# not placed this round.
SECTION_MAP = {
    "Project Plan": ("Pricing", "Overview & Objectives"), "Timeline": ("Pricing", "Overview & Objectives"),
    "Approach": ("Overview & Objectives",), "Scope": ("Scope Limitations (Phase 1)",), "Solution": ("Solutions That Define Success",),
    "Situation": ("Issues You Face",), "Investment": ("Pricing",), "Business Case": ("Pricing",),
    "Executive Summary": ("Executive Summary",), "Governance": ("How we run the engagement",), "Team": ("How we run the engagement",),
    "Risks": ("How we manage risk",), "Options": (), "Why Us": (), "Technical Approach": (),
}
SECTION_OVERRIDES = {
    "kpi_before_after": ("Issues You Face", "Solutions That Define Success", "Executive Summary"),   # §5.8 item 2
    "investment": ("Engagement at a Glance", "Pricing"),   # where the glance chart prints
}
ALIASES = {"gantt": "phases", "payment_schedule": "investment"}   # the two page entries that are today's kinds (§5.8: never duplicated)
HAND_ADDED = ("timeline", "hours", "cone", "heatmap", "commitments", "phase_gates")   # today's other kinds, §5.8 item 6 and the item-8 table
# House action-title templates where the page's tpl hard-codes its Ridgeline sample (the page's text stays in `tpl`, A10).
TITLE_OVERRIDES = {
    "risk_heatmap": data.RISKMAP_TITLE,   # the page's "both have named owners" names two risks
    "current_future": "{n} changes from the current state to the future state",   # the page's "manual handoffs" are its sample's
    "cadence": "{n} standing meetings keep the engagement on track",   # our rows carry no working-session / steering split
    "risk_register": "{n} risks, each with a mitigation",   # the page's template needs a status the rows do not carry
    "kpi_before_after": data.KPI_TITLE,   # the page's "falls" presumes a direction
}


# --- data schemas: `rows` (and `assumption` for the KPI bars) as the kit nominates them; title_fields() fills the action title -----

def rows_for(fp: Footprint, head: int = TABLE_HEAD_PX, per: int = TABLE_ROW_PX) -> int:
    """A table's row cap, so the kind never exceeds its footprint ceiling (§5.4): 6 for a quarter, 12 for a half or a full."""
    return min((MAX_PX[fp] - head) // per, MAX_TABLE_ROWS)


class RowsData(BaseModel):
    """data_schema of every numeric and every unrendered kind (the rows are the spec's bars, parts or points)."""

    rows: list[dict]

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class KpiPair(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str
    current: float
    target: float
    unit: str

    @field_validator("metric", "unit")
    @classmethod
    def _no_money(cls, value: str) -> str:
        if data.KPI_FORBIDDEN.search(value):
            raise ValueError("KPI bars never show money saved or ROI")
        return value


class KpiData(BaseModel):
    rows: list[KpiPair] = Field(min_length=2, max_length=data.MAX_KPI_PAIRS)
    assumption: str = Field(min_length=1)

    def title_fields(self) -> dict:
        first = self.rows[0]
        return {"metric": first.metric, "current": data._num(first.current), "target": data._num(first.target), "unit": first.unit}


class RiskMapData(BaseModel):
    rows: list[RiskRow] = Field(max_length=data.MAX_RISKS)

    def title_fields(self) -> dict:
        return {"n": len(self.rows), "hot": sum(1 for r in self.rows if r.likelihood == "High" and r.impact == "High")}


class PhaseGateRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: str
    exit_criteria: list[str] = Field(min_length=1)
    weeks: int | None = None
    gate: str | None = None


class PhaseGateData(BaseModel):
    rows: list[PhaseGateRow] = Field(min_length=1, max_length=6)   # the page's "3-6 phases"

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class CapabilityRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str
    milestones: list[str]


class CapabilityData(BaseModel):
    rows: list[CapabilityRow] = Field(max_length=rows_for("half"))

    def title_fields(self) -> dict:
        first = next((m for r in self.rows for m in r.milestones), None)
        return {"p1": sum(1 for r in self.rows if first in r.milestones), "total": len(self.rows)}


SCOPE_ROW_ERROR = "a scope row needs in_scope or out_of_scope"


class ScopeRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    in_scope: str | None = None
    out_of_scope: str | None = None

    @model_validator(mode="after")
    def _needs_cell(self):
        if not (self.in_scope or self.out_of_scope):
            raise ValueError(SCOPE_ROW_ERROR)
        return self


class ScopeData(BaseModel):
    rows: list[ScopeRow] = Field(max_length=rows_for("half"))

    def title_fields(self) -> dict:
        items = [r.in_scope for r in self.rows if r.in_scope]
        out = [r.out_of_scope for r in self.rows if r.out_of_scope]
        summary = " and ".join(items) if len(items) <= 2 else f"{', '.join(items[:2])} and {len(items) - 2} more"
        return {"in_summary": summary, "key_exclusion": out[0] if out else "nothing else"}


class CommitmentRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: str
    by_when: str
    milestone: str


class CommitmentsData(BaseModel):
    rows: list[CommitmentRow] = Field(max_length=rows_for("quarter"))

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class StateRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current: str
    future: str


class StateData(BaseModel):
    rows: list[StateRow] = Field(max_length=rows_for("full"))

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class GateRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phase: str
    exit_criteria: list[str] | str
    decision: str


class GatesData(BaseModel):
    rows: list[GateRow] = Field(max_length=rows_for("quarter"))

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class CadenceRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting: str
    frequency: str
    attendees: str


class CadenceData(BaseModel):
    rows: list[CadenceRow] = Field(max_length=rows_for("quarter"))

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


class RegisterData(BaseModel):
    rows: list[RiskRow] = Field(max_length=rows_for("full"))

    def title_fields(self) -> dict:
        return {"n": len(self.rows)}


# --- the kind -------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class ChartKind:
    """One chart or table kind. tier, fp, tpl, min_text, reference and assumption are the page's fields verbatim (A10); footprint never
    exceeds fp (the schema's row cap); numeric = registry code computes the data and the title from the bound schedule or pricing
    fields (the kit only nominates the kind); height_px = the spec's drawn height before render (a fixed height, or the row or table
    formula over the validated data), None when it cannot be computed (unrendered kinds, `investment`, and the controlled registries
    of the layout editor and the planner, which omit the defaulted fields)."""

    key: str
    label: str
    tier: int
    data_source: DataSource
    fits_sections: tuple[str, ...]
    renderer: Literal["d3", "table"] | None
    data_schema: type[BaseModel] | None
    min_density: Callable[[BaseModel], bool] | None
    footprint: Callable[[BaseModel], Footprint] | Footprint
    action_title_template: str
    claim: str
    priority: int
    fp: Footprint = "half"
    tpl: str = ""
    min_text: str = ""
    reference: str | None = None
    assumption: str | None = None
    numeric: bool = False
    height_px: Callable[[BaseModel], int] | int | None = None
    # Requested row minimum; min_density remains the acceptance rule.
    min_rows: int = 0
    stretch_px: tuple[int, int] | None = None


def footprint_for_height(px: float) -> Footprint:
    return "quarter" if px <= QUARTER_MAX_PX else "half" if px <= HALF_MAX_PX else "full"


def _row_chart(kind: str) -> dict:
    """Footprint and drawn height of a row chart, from the specs' own head and per-row pixels."""
    return {"footprint": lambda d: footprint_for_height(data.row_height(kind, len(d.rows))),
            "height_px": lambda d: data.row_height(kind, len(d.rows))}


def _table() -> dict:
    return {"footprint": lambda d: footprint_for_height(TABLE_HEAD_PX + TABLE_ROW_PX * len(d.rows)),
            "height_px": lambda d: TABLE_HEAD_PX + TABLE_ROW_PX * len(d.rows)}


def _at_least(n: int) -> Callable[[BaseModel], bool]:
    return lambda d: len(d.rows) >= n


def _gate_density(d: PhaseGateData) -> bool:
    return 3 <= len(d.rows) <= 6 and all(len(r.exit_criteria) >= 2 for r in d.rows)


def _scope_density(d: ScopeData) -> bool:
    return sum(1 for r in d.rows if r.in_scope) >= 3 and sum(1 for r in d.rows if r.out_of_scope) >= 3


def _capability_density(d: CapabilityData) -> bool:
    """The page's "3 domains or more, 8 capabilities or more": our rows are capabilities, the domains are the milestones (P24)."""
    return (len(d.rows) >= 8 and all(r.milestones for r in d.rows)
            and len({m for r in d.rows for m in r.milestones}) >= 3)


def _spec(renderer, schema, density, priority, *, footprint=None, height_px=None, numeric=False, **shape) -> dict:
    return {"renderer": renderer, "data_schema": schema, "min_density": density, "priority": priority, "numeric": numeric,
            "footprint": footprint, "height_px": height_px, **shape}


# Per kind: renderer, schema, density, priority and footprint / drawn height. Every round-one kind is priority 1, so kinds the
# design lists together for a section are separated by the seed alone when their computed heights tie (A5, §5.7); the register
# is 2 behind the heat map, the engine-path kinds 2, unrendered kinds 9. Densities are the page's `min` made exact (A4, §9 call 22).
KIND_SPECS = {
    "phases": _spec("d3", RowsData, _at_least(3), 1, numeric=True, **_row_chart("phases")),
    "investment": _spec("d3", RowsData, _at_least(3), 1, footprint="half", numeric=True),   # drawn height is its caller's
    "pricing_bar": _spec("d3", RowsData, _at_least(3), 1, footprint="quarter", height_px=data.STACKED_HEIGHT, stretch_px=(data.STACKED_HEIGHT, 420), numeric=True),
    "milestone": _spec("d3", RowsData, _at_least(3), 1, footprint="quarter", height_px=data.MILESTONE_HEIGHT, numeric=True),
    "kpi_before_after": _spec("d3", KpiData, _at_least(2), 1, min_rows=2, **_row_chart("kpi_before_after")),
    "risk_heatmap": _spec("d3", RiskMapData, _at_least(data.MIN_RISKS), 1, footprint="half", height_px=data.RISKMAP_HEIGHT, min_rows=5),
    "phase_gate": _spec("d3", PhaseGateData, _gate_density, 1, footprint="half", height_px=data.PHASE_GATE_HEIGHT, min_rows=3),
    "capability_map": _spec("table", CapabilityData, _capability_density, 1, min_rows=8, **_table()),
    "scope_table": _spec("table", ScopeData, _scope_density, 1, min_rows=3, **_table()),
    "current_future": _spec("table", StateData, _at_least(4), 1, min_rows=4, **_table()),
    "cadence": _spec("table", CadenceData, _at_least(3), 1, min_rows=3, **_table()),
    "risk_register": _spec("table", RegisterData, _at_least(5), 2, min_rows=5, **_table()),
    # today's other kinds, not on the page: the engine-path kinds print only with an adopted offer (§5.8)
    "timeline": _spec("d3", RowsData, _at_least(2), 2, numeric=True, **_row_chart("timeline")),
    "hours": _spec("d3", RowsData, _at_least(2), 1, numeric=True, **_row_chart("hours")),
    "cone": _spec("d3", RowsData, _at_least(3), 2, footprint="half", height_px=data.CONE_HEIGHT, numeric=True),
    "heatmap": _spec("d3", RowsData, _at_least(2), 2, numeric=True, **_row_chart("heatmap")),
    "commitments": _spec("table", CommitmentsData, _at_least(2), 1, min_rows=2, **_table()),
    "phase_gates": _spec("table", GatesData, _at_least(2), 1, min_rows=2, **_table()),
}
# The kinds with no page entry: label, tier, sections, fp, tpl, min_text (the design's wording).
HAND = {
    "timeline": ("Delivery timeline", 1, ("Pricing",), "half", "{title}", "≥ 2 points"),
    "hours": ("Hours by milestone", 1, ("Pricing",), "half", "{title}", "≥ 2 milestones"),
    "cone": ("Estimated effort range", 2, ("Pricing",), "half", "{title}", "≥ 3 percentiles"),
    "heatmap": ("Chance of finishing by month", 2, ("Pricing",), "half", "{title}", "≥ 2 team sizes"),
    "commitments": ("Commitments table", 1, ("Executive Summary",), "quarter", "{n} commitments, each tied to a milestone",
                    "≥ 2 commitments"),
    "phase_gates": ("Phase-gate table", 1, ("Overview & Objectives", "Phase gates"), "quarter",
                    "{n} phase gates, each with an exit decision", "≥ 2 phase gates"),
}
# The question each kind answers, in one sentence (the layout editor's prompt and the report read it).
CLAIMS = {
    "phases": "When does each milestone start and finish?", "milestone": "Which checkpoints take the work from start to handoff?",
    "swimlane_roadmap": "Which workstream runs when, and how do the workstreams overlap?",
    "phase_gate": "What must be true before each phase closes, and who signs it off?",
    "scope_table": "What is in scope and what is out?", "wbs": "How do the deliverables break down into components?",
    "capability_map": "Which capabilities land in which milestone?", "current_future": "How does the work change from today to the future state?",
    "architecture": "How do the systems connect?", "raci": "Who is responsible, accountable, consulted and informed for each task?",
    "team_structure": "Who on our side works with whom on the client's side?", "cadence": "How often do we meet, and who attends?",
    "risk_heatmap": "Where do the risks sit by likelihood and impact?", "risk_register": "What are the risks and how is each managed?",
    "pricing_bar": "How is the investment split across the milestones?", "investment": "When is each invoice issued, and how does the total build up?",
    "good_better_best": "What does each option include at what price?", "roi_payback": "When does the cumulative value pass the cost?",
    "waterfall": "Which levers move the baseline to the future figure?", "kpi_before_after": "How far does each measure move?",
    "effort_impact": "Which initiatives are quick wins and which are big bets?", "weighted_matrix": "Which option wins once the criteria are weighted?",
    "value_driver_tree": "Which drivers produce the annual value?", "process_map": "Where do the handoffs and the waiting happen?",
    "maturity_model": "Where is the client today and where should it be?", "tornado": "Which assumption moves the result most?",
    "market_sizing": "How large is the market the client can realistically reach?", "competitive_2x2": "How do the alternatives compare on two axes?",
    "benchmark_bar": "How does the client compare with its peers?", "marimekko": "How is the market split by segment and category?",
    "funnel": "Where do prospects drop out between stages?", "trend_line": "How has the measure moved over time?",
    "pareto": "Which few causes produce most of the problem?", "harvey_balls": "How does each option rate on each criterion?",
    "timeline": "Which milestones finish when, from the start date to completion?", "hours": "How many hours go into each milestone?",
    "cone": "How wide is the range of effort and finish date?", "heatmap": "How likely is each team size to finish by each month?",
    "commitments": "What do we commit to deliver, and by when?", "phase_gates": "What decision closes each phase?",
}


def _first_int(text: str) -> int:
    match = re.search(r"\d+", text)
    return int(match.group()) if match else 1


def _load() -> dict[str, ChartKind]:
    entries = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))["entries"]
    kinds: dict[str, ChartKind] = {}
    for entry in entries:
        key = ALIASES.get(entry["id"], entry["id"])
        mapped = tuple(dict.fromkeys(s for page_section in entry["sections"] for s in SECTION_MAP[page_section]))
        floor = _first_int(entry["min"])
        spec = KIND_SPECS.get(key) or _spec(None, RowsData, _at_least(floor), 9, footprint=entry["fp"])
        kinds[key] = ChartKind(
            key=key, label=entry["name"], tier=entry["tier"], data_source=TIER_MAP[entry["tier"]],
            fits_sections=SECTION_OVERRIDES.get(key, mapped), action_title_template=TITLE_OVERRIDES.get(key, entry["tpl"]),
            claim=CLAIMS[key], fp=entry["fp"], tpl=entry["tpl"], min_text=entry["min"], reference=entry["render"],
            assumption=entry.get("assume"), **spec)
    for key in HAND_ADDED:
        label, tier, sections, fp, tpl, min_text = HAND[key]
        kinds[key] = ChartKind(key=key, label=label, tier=tier, data_source=TIER_MAP[tier], fits_sections=sections,
                               action_title_template=tpl, claim=CLAIMS[key], fp=fp, tpl=tpl, min_text=min_text, **KIND_SPECS[key])
    return kinds


REGISTRY: dict[str, ChartKind] = _load()


def kinds_for_section(section: str) -> list[ChartKind]:
    """The kinds with a renderer that list the section, by priority then registry order."""
    return sorted((k for k in REGISTRY.values() if k.renderer and section in k.fits_sections), key=lambda k: k.priority)


def computes_own_data(kind: ChartKind) -> bool:
    return kind.numeric


def row_fields(kind: ChartKind) -> dict[str, dict]:
    """The row model's field names, types, enums and required flags for the editor."""
    if kind.data_schema is None:
        return {}
    args = get_args(kind.data_schema.model_fields["rows"].annotation)
    row_model = args[0] if args else None
    if not isinstance(row_model, type) or not issubclass(row_model, BaseModel):
        return {}
    schema = row_model.model_json_schema()

    def type_name(spec: dict) -> str:
        if "anyOf" in spec:
            return " or ".join(type_name(member) for member in spec["anyOf"] if member.get("type") != "null")
        if spec.get("type") == "array":
            return "list of " + {"string": "strings", "number": "numbers", "integer": "integers"}.get(
                spec["items"].get("type"), spec["items"].get("type", "values"))
        return spec.get("type", "string")

    return {name: {"type": type_name(spec), "required": name in schema.get("required", []),
                   **({"enum": spec["enum"]} if "enum" in spec else {})}
            for name, spec in schema["properties"].items()}


def action_title(kind: ChartKind, data: BaseModel) -> str:
    return kind.action_title_template.format(**data.title_fields())


def _validated(kind: ChartKind, candidate: ChartCandidate) -> BaseModel | None:
    """The candidate's rows (and assumption) through the kind's schema; None when the kind has no schema or the rows fail it."""
    if kind.data_schema is None:
        return None
    payload = {"rows": candidate.rows or [], **({"assumption": candidate.assumption} if candidate.assumption is not None else {})}
    try:
        return kind.data_schema.model_validate(payload)
    except ValidationError:
        return None


def footprint_for(kind: ChartKind, candidate: ChartCandidate) -> Footprint | None:
    """The literal footprint, or the callable's answer over the validated rows; None when the rows fail the schema."""
    if isinstance(kind.footprint, str):
        return kind.footprint
    validated = _validated(kind, candidate)
    return None if validated is None else kind.footprint(validated)


def height_fraction(kind: ChartKind, candidate: ChartCandidate | None, title: str | None = None, *, px: int | None = None) -> float | None:
    """The chart's drawn height plus its caption allowance, as a fraction of the page body (design §5.4, §9 call 26), plus the extra
    line the renderer adds when the title wraps (render.TITLE_LINE_PX). Only a caller that knows the title it will print passes it
    (the numeric kinds compute theirs in the spec, so `choose` cannot); without one no extra line is counted. None when the height
    cannot be computed: no height_px, a row formula without a candidate, or rows that fail the schema."""
    px = kind.height_px if px is None else px
    if px is None:
        return None
    validated = None if candidate is None else _validated(kind, candidate)
    if callable(px):
        if validated is None:
            return None
        px = px(validated)
    wrapped = (len(render._title_lines(title)) - 1) * render.TITLE_LINE_PX if title is not None else 0
    return (px + wrapped + CAPTION_PX) / PAGE_BODY_PX


STRETCH_MARGIN = 0.03


def stretch_target(kind: ChartKind, free: float, title: str | None) -> int | None:
    """The drawn pixels that leave a small margin in this hole, bounded by the kind's stretch range."""
    if kind.stretch_px is None:
        return None
    lo, hi = kind.stretch_px
    wrap = (len(render._title_lines(title)) - 1) * render.TITLE_LINE_PX if title is not None else 0
    raw = (free - STRETCH_MARGIN) * PAGE_BODY_PX - CAPTION_PX - wrap
    return min(hi, max(lo, math.floor(raw + 1e-6)))


def table_measure_key(candidate: ChartCandidate) -> str:
    """Content identity for one export's measured table; filler candidates are recreated between passes."""
    return json.dumps([candidate.kind, candidate.rows, candidate.title], sort_keys=True, separators=(",", ":"))


def choose(section: str, hole: Hole, candidates: list[ChartCandidate], used_kinds: set[str], seed: int,
           table_heights: dict[str, float] | None = None) -> ChartCandidate | None:
    """§5.4 / §9 call 26: the candidate for this hole, or None. A candidate stays when its kind is registered with a renderer, lists the
    section and is unused, its rows pass the kind's schema and density, and its computed height h fits the hole's window
    free - 0.25 <= h <= free (it fits the free space and lifts the page above 75 %). h falls back to the class fraction only when
    no height can be computed. The smallest h wins, then the lowest tier, then priority; the seed rotates inside the final group of
    equals, in candidate order (§5.7 variety, A5). The footprint class is a coarse pre-filter the planner applies, never the fit test."""
    scored: list[tuple[float, int, int, ChartCandidate]] = []
    for candidate in candidates:
        kind = REGISTRY.get(candidate.kind)
        if (candidate.section != section or kind is None or kind.renderer is None or section not in kind.fits_sections
                or candidate.kind in used_kinds):
            continue
        validated = None
        if kind.data_schema is not None:
            validated = _validated(kind, candidate)
            if validated is None:
                continue
        if kind.min_density is not None and validated is not None and not kind.min_density(validated):
            continue
        footprint = footprint_for(kind, candidate)
        if footprint is None:
            continue
        height = height_fraction(kind, candidate, px=stretch_target(kind, hole.free, None))
        if kind.renderer == "table" and table_heights is not None:
            height = table_heights.get(table_measure_key(candidate), math.inf)
        if height is None:
            height = FOOTPRINT_FRACTION[footprint]
        if hole.free - 0.25 <= height <= hole.free:
            scored.append((height, kind.tier, kind.priority, candidate))
    if not scored:
        return None
    best = min(entry[:3] for entry in scored)
    group = [entry[3] for entry in scored if entry[:3] == best]
    return group[seed % len(group)]


def variety_seed(proposal_id: UUID) -> int:
    """The per-proposal rotation seed: stable across processes (never hash(), which is salted)."""
    return int.from_bytes(hashlib.sha256(str(proposal_id).encode()).digest()[:4], "big")
