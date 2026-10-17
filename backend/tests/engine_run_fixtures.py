# backend/tests/engine_run_fixtures.py
"""Engine-run inputs for tests: the synthetic Appendix B example, and LMI v1 when its (gitignored) mechanics exist."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.estimation.engine.schemas import FunctionList, ItemClassification, Requirement, UncertaintyFlags
from app.services.engine_runs.schemas import AdoptRun, CapacitySettings, EngineRunInput, EstimateSettings, Maturity, RequirementInput
from tests.estimation_fixtures import appendix_b

LMI_DIR = Path(__file__).resolve().parents[2] / "docs" / "lmi-2026-10" / "mech"
TITLES = {"R-001": "Accounts", "R-002": "Ordering", "R-003": "Catalog", "R-004": "Administration", "R-005": "Payments"}

SYNTHETIC_PLAN = [
    {"label": "Discovery and design", "note": "Paid before the build starts.",
     "lines": [{"r_ids": "rest", "activities": ["plan", "specify", "design"]}]},
    {"rule": True, "activities": ["build", "test", "implement"]},
]
# LMI v1's priced structure (WS6 spec A1): planning for every workflow plus A2 feasibility, the build by the rule, A2 production last.
LMI_PLAN = [
    {"label": "Program planning and A2 feasibility",
     "note": "Minimum initial commitment; a negative A2 result is an accepted, payable outcome.",
     "lines": [{"r_ids": ["R-015"], "activities": "all"}, {"r_ids": "rest", "activities": ["plan", "specify", "design"]}]},
    {"rule": True, "activities": ["build", "test", "implement"]},
    {"label": "A2 production", "note": "Purchased only after a positive A2 go decision.",
     "lines": [{"r_ids": ["R-016", "R-017"], "activities": "all"}]},
]
# LMI's shape on the synthetic requirements (R-001..R-005): a labelled first milestone with a note that mixes a whole named
# requirement ("all") with a partial "rest" line, the size rule in the middle, and a labelled last milestone with a note.
LMI_SHAPED_PLAN = [
    {"label": "Planning and feasibility", "note": "Minimum initial commitment; payable whatever the outcome.",
     "lines": [{"r_ids": ["R-005"], "activities": "all"}, {"r_ids": "rest", "activities": ["plan", "specify", "design"]}]},
    {"rule": True, "activities": ["build", "test", "implement"]},
    {"label": "Production", "note": "Purchased only after a go decision.",
     "lines": [{"r_ids": ["R-004"], "activities": "all"}]},
]


def synthetic_input(*, milestone_plan=None, **capacity) -> EngineRunInput:
    requirements, function_list, classes = appendix_b()
    depends = {"R-002": ["R-001"], "R-003": ["R-001"], "R-005": ["R-002"]}
    settings = {"start_date": date(2026, 11, 2), "paces": [Decimal("30")], "resources_min": 1, "resources_max": 3, **capacity}
    return EngineRunInput(
        requirements=[RequirementInput(requirement=r, title=TITLES[r.r_id], depends_on=depends.get(r.r_id, [])) for r in requirements],
        runs=[function_list] * 3,
        classifications=[classes] * 3,
        maturity=Maturity(state="apd", evidence="Synthetic client-written scope.", sources=["appendix-b"]),
        estimate=EstimateSettings(milestone_plan=milestone_plan),
        capacity=CapacitySettings(**settings),
    )


def lmi_available() -> bool:
    return (LMI_DIR / "requirements.json").exists()


def lmi_input() -> EngineRunInput:
    raw = json.loads((LMI_DIR / "requirements.json").read_text())
    requirements = [
        RequirementInput(
            requirement=Requirement(r_id=r["r_id"], provenance=r["provenance"], withdrawn=r["withdrawn"],
                                    flags=UncertaintyFlags(**r["flags"]), premium=r["premium"]),
            title=r["title"],
            depends_on=list(r.get("depends_on") or []),
        )
        for r in raw["requirements"]
    ]

    def run(i: int) -> FunctionList:
        data = json.loads((LMI_DIR / f"ident-run-{i}.json").read_text())
        return FunctionList.model_validate(data.get("function_list", data))

    def classes(i: int) -> list[ItemClassification]:
        return [ItemClassification.model_validate(c) for c in json.loads((LMI_DIR / "compute" / f"classification_run{i}.json").read_text())]

    return EngineRunInput(
        requirements=requirements,
        runs=[run(1), run(2), run(3)],
        classifications=[classes(1), classes(2), classes(3)],
        adopt=AdoptRun(run=3, reason="LMI v1: the majority list was unusable; run 3 adopted"),
        maturity=Maturity(state="apd", evidence="Client-written RFP and Upwork post (LMI v1 maturity record).", sources=["snapshot/02", "snapshot/01"]),
        capacity=CapacitySettings(
            start_date=date(2026, 10, 26), paces=[Decimal("30"), Decimal("34")], resources_min=1, resources_max=6,
            target_date=date(2026, 12, 31),
            holidays=[date(2026, 11, 26), date(2026, 11, 27), date(2026, 12, 24), date(2026, 12, 25), date(2027, 1, 1)],
        ),
    )


def view_from(data: EngineRunInput, row_id: str):
    """An OfferView for one row of a pure pipeline run, without a database."""
    from uuid import uuid4

    from app.models.engine_run import EngineRun
    from app.services.engine_pricing import _view
    from app.services.engine_runs.pipeline import run_engines

    result = run_engines(data)
    assert result.status == "complete", result.reason
    run = EngineRun(proposal_id=uuid4(), status=result.status, inputs_json=data.model_dump_json(),
                    outputs_json=json.dumps(result.outputs), versions_json="{}", adopted=True)
    client = result.outputs["client"]
    return _view(run, next(r for r in client["menu"] if r["row_id"] == row_id), client)


def offer_view(row_id: str = "R2@30", *, milestone_plan=None, **capacity):
    """An OfferView built from a synthetic run without a database."""
    return view_from(synthetic_input(milestone_plan=milestone_plan, **capacity), row_id)
