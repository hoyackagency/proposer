"""WS6 acceptance on LMI v1's real inputs (local only: the mechanics files under docs/ are gitignored)."""

from decimal import Decimal

import pytest

from app.services import engine_pricing_render as render
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import Commercial, EstimateSettings
from tests.engine_run_fixtures import LMI_PLAN, lmi_available, lmi_input, view_from

pytestmark = pytest.mark.skipif(not lmi_available(), reason="LMI mechanics files are not available locally")


def lmi_with_plan(**commercial):
    return lmi_input().model_copy(update={"estimate": EstimateSettings(milestone_plan=LMI_PLAN),
                                          "commercial": Commercial(upwork_safe=True, **commercial)})


def client_of(data) -> dict:
    result = run_engines(data)
    assert result.status == "complete", result.reason
    return result.outputs["client"]


def offered(client: dict, row_id: str = "R6@34") -> dict:
    return next(r for r in client["menu"] if r["row_id"] == row_id)


def test_the_plan_reproduces_v1_milestone_hours() -> None:
    client = client_of(lmi_with_plan())
    assert [m["hours"] for m in client["milestones"]] == ["1185.3", "754.7", "760.2", "511.2", "457.1"]
    assert [m["label"] for m in client["milestones"]] == ["Program planning and A2 feasibility", None, None, None, "A2 production"]
    assert client["milestones"][0]["parts"][0] == {"activities": "all", "r_ids": ["R-015"]}
    assert client["milestones"][0]["parts"][1]["activities"] == "plan+specify+design"
    assert len(client["milestones"][0]["parts"][1]["r_ids"]) == 29


def test_without_the_floor_the_plan_reproduces_v1_prices_to_the_cent() -> None:
    row = offered(client_of(lmi_with_plan(rate_floor=Decimal("0"))))
    assert (row["unit"], row["fee"]) == ("160.00", "735725.98")
    assert row["milestone_amounts"] == {"M1": "237744.72", "M2": "150940.00", "M3": "152040.00", "M4": "103581.26", "M5": "91420.00"}


def test_under_todays_floor_v2_prices_at_r6_34() -> None:
    row = offered(client_of(lmi_with_plan()))
    assert (row["unit"], row["fee"], row["end_date"]) == ("194.44", "894094.47", "2027-04-07")
    assert row["milestone_amounts"] == {"M1": "288920.14", "M2": "183434.03", "M3": "184770.83", "M4": "125868.76",
                                        "M5": "111100.71"}


def test_target_facts_state_the_year_end_position() -> None:
    client = client_of(lmi_with_plan())
    assert client["target"] == {"date": "2026-12-31", "verdict": "not_achievable", "chain_end": "2027-03-11"}
    assert offered(client)["done_by_target_pct"] == 40
    view = view_from(lmi_with_plan(), "R6@34")
    dates = render.key_dates(view)
    assert "| Target date | December 31, 2026 (not achievable at any team size) |" in dates
    assert "| Longest dependency chain ends | about March 11, 2027 |" in dates
    assert "| Done by the target date | about 40% of the priced scope |" in dates
    assert "not achievable at any team size" in render.facts_block(view, "")
