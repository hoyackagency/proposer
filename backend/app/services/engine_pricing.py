"""The adopted engine run and offer as the single source of a proposal's client-facing prices (WS3c)."""

import json
from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel

from app.models.engine_run import EngineRun
from app.services.engine_runs.calendar import end_date
from app.services.engine_runs.service import current_commercial


class OfferView(BaseModel):
    run_id: str
    row: dict
    milestones: list[dict]
    hours: dict[str, str]
    start_date: str
    target_date: str | None = None
    uses_premium: bool = False
    alternatives: list[dict] = []
    milestone_dates: list[dict] = []


def offer_status(session, proposal) -> tuple[OfferView | None, str | None]:
    """(view, None) for a usable offer; (None, reason) for a stale one; (None, None) when there is no offer."""
    offer = proposal.engine_offer
    if not offer:
        return None, None
    try:
        run = session.get(EngineRun, UUID(str(offer.get("run_id"))))
    except ValueError:
        run = None
    if run is None or run.proposal_id != proposal.id:
        return None, "the offered engine run no longer exists"
    if not run.adopted:
        return None, "the offered engine run is no longer the adopted run"
    client = run.outputs.get("client") or {}
    row = next((r for r in client.get("menu", []) if r.get("row_id") == offer.get("row_id")), None)
    if row is None or not row.get("priced"):
        return None, f"offer row {offer.get('row_id')} is not a priced row of the run"
    if not client.get("milestones"):
        return None, "the engine run has no milestones"
    stamped = run.inputs.get("commercial") or {}
    current = json.loads(current_commercial(session, proposal).model_dump_json())
    changed = sorted(key for key, value in current.items() if str(value) != str(stamped.get(key)))
    if changed:
        return None, "the engine run was priced with outdated " + ", ".join(changed) + "; re-run the engines"
    return _view(run, row, client), None


def engine_offer_view(session, proposal) -> OfferView | None:
    return offer_status(session, proposal)[0]


def _alternatives(menu: list[dict], row: dict) -> list[dict]:
    same = [r for r in menu if r.get("priced") and r.get("selectable") and r["pace"] == row["pace"] and r["row_id"] != row["row_id"]]
    smaller = sorted((r for r in same if r["resources"] < row["resources"]), key=lambda r: r["resources"])[-1:]
    larger = sorted((r for r in same if r["resources"] > row["resources"]), key=lambda r: r["resources"])[:2]
    return [{k: r[k] for k in ("row_id", "resources", "pace", "fee", "end_date", "weeks")} for r in smaller + larger]


def _milestone_dates(start: date, weeks: Decimal, milestones: list[dict], holidays: frozenset, final: date) -> list[dict]:
    total = sum((Decimal(m["hours"]) for m in milestones), Decimal(0))
    days, done = [], Decimal(0)
    for m in milestones:
        done += Decimal(m["hours"])
        days.append(end_date(start, weeks * done / total, holidays) if total > 0 else final)
    days[-1] = final
    for i in range(len(days) - 2, -1, -1):
        days[i] = min(days[i], days[i + 1])
    return [{"id": m["id"], "end_date": d.isoformat()} for m, d in zip(milestones, days)]


def _view(run: EngineRun, row: dict, client: dict) -> OfferView:
    inputs = run.inputs
    premium = {item["requirement"]["r_id"] for item in inputs.get("requirements", []) if item["requirement"].get("premium")}
    milestones = client["milestones"]
    holidays = frozenset(date.fromisoformat(d) for d in inputs.get("capacity", {}).get("holidays", []))
    return OfferView(
        run_id=str(run.id), row=row, milestones=milestones, hours=client["hours"],
        start_date=client["start_date"], target_date=client.get("target_date"),
        uses_premium=any(r in premium for m in milestones for r in m["r_ids"]),
        alternatives=_alternatives(client["menu"], row),
        milestone_dates=_milestone_dates(date.fromisoformat(client["start_date"]), Decimal(row["weeks"]), milestones,
                                         holidays, date.fromisoformat(row["end_date"])),
    )
