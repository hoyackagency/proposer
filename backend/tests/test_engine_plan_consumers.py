"""Milestone plans and target facts reach the timeline, the review evidence and the offer status (WS6 spec A2, A4)."""

from datetime import date

from app.services.adversarial.packet import engine_offer_evidence
from app.services.charts import data
from tests.engine_run_fixtures import SYNTHETIC_PLAN, offer_view
from tests.test_engine_run_routes import api, body  # noqa: F401


def test_timeline_bars_use_the_milestone_label() -> None:
    spec = data.timeline_spec(offer_view(row_id="R1@30", milestone_plan=SYNTHETIC_PLAN))
    assert [b["label"] for b in spec["bars"]] == ["M1 Discovery and design", "M2 Accounts", "M3 Administration"]


def test_review_evidence_carries_plan_and_target_facts() -> None:
    evidence = engine_offer_evidence(offer_view(row_id="R1@30", milestone_plan=SYNTHETIC_PLAN, target_date=date(2027, 3, 1)))
    first = evidence["milestones"][0]
    assert first["label"] == "Discovery and design" and first["note"] == "Paid before the build starts."
    assert first["parts"] == [{"activities": "plan+specify+design", "requirements": ["R-001", "R-002", "R-003", "R-004", "R-005"]}]
    assert "label" not in evidence["milestones"][1]
    assert (evidence["target_verdict"], evidence["dependency_chain_ends"], evidence["done_by_target_percent"]) == (
        "not_achievable", "2027-05-17", 35)
    plain = engine_offer_evidence(offer_view(row_id="R1@30"))
    assert set(plain["milestones"][0]) == {"milestone", "titles", "hours", "amount"}
    assert not {"target_verdict", "dependency_chain_ends", "done_by_target_percent"} & set(plain)


def test_offer_status_passes_label_and_note(api) -> None:
    http, proposal = api
    base = f"/api/v1/proposals/{proposal.id}"
    payload = body()
    payload["estimate"]["milestone_plan"] = SYNTHETIC_PLAN
    run = http.post(f"{base}/engine-runs", json=payload).json()
    assert run["status"] == "complete", run["reason"]
    http.post(f"{base}/engine-runs/{run['id']}/adopt")
    http.put(f"{base}/engine-offer", json={"run_id": run["id"], "row_id": "R1@30"})
    milestones = http.get(f"{base}/engine-offer").json()["milestones"]
    assert milestones[0]["label"] == "Discovery and design" and milestones[0]["note"] == "Paid before the build starts."
    assert set(milestones[1]) == {"id", "titles"}
