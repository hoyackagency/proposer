"""Quote preview, margin simulation and the discovery schema. Reads only: nothing here writes, flushes or commits."""
from datetime import date, datetime, timezone

from sqlmodel import Session

from app.offer_templates.contracts import QuoteRequest, Scenario, public_projection
from app.services.offer_templates import Refusal
from app.services.offer_templates.costs import margin_defaults_of, resolve_costs
from app.services.offer_templates.lifecycle import Loaded, load, require_enabled


def _quote(session: Session, key: str, request: QuoteRequest, version: int | None, today: date | None):
    loaded: Loaded = load(session, key, version)
    if loaded.commercial.status == "archived":
        raise Refusal(409, "An archived offering cannot be quoted.", "offering_archived")
    require_enabled(session, loaded.commercial.commercial_template)
    today = today or datetime.now(timezone.utc).date()
    if request.as_of is not None and request.as_of > today:
        raise Refusal(422, "as_of cannot be after today.", "as_of_in_future")
    request = request.model_copy(update={"as_of": request.as_of or today})
    stale_days = getattr(getattr(loaded.config, "policies", None), "stale_cost_days", None)
    defaults = margin_defaults_of(session, loaded.commercial.organization_id)  # this offering's organization only
    costs = resolve_costs(session, loaded.template.cost_keys(loaded.config), request.as_of, stale_days, defaults)
    result = loaded.template.calculate_quote(request, loaded.config, costs)
    return loaded, request, costs, result


def preview(session: Session, key: str, request: QuoteRequest, *, version: int | None, internal: bool,
            today: date | None = None) -> dict:
    _loaded, _request, _costs, result = _quote(session, key, request, version, today)
    return result.model_dump(mode="json") if internal else public_projection(result)


def simulate(session: Session, key: str, request: QuoteRequest, scenarios: list[Scenario], *, version: int | None,
             today: date | None = None) -> dict:
    loaded, request, costs, result = _quote(session, key, request, version, today)
    risk = loaded.template.evaluate_risk(result, request, loaded.config, costs, scenarios)
    return {"quote": result.model_dump(mode="json"), "risk": risk.model_dump(mode="json")}


def discovery(session: Session, key: str, *, version: int | None, selected: list[str]) -> dict:
    loaded = load(session, key, version)
    return loaded.template.discovery_schema(loaded.config, selected)
