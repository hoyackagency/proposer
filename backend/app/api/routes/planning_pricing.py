"""Stateless planning-engagement pricing: the catalog and a dry-run quote.

No proposal is needed, so Updraft (and a human in the UI) can price a scope
without generating a document.
"""

from fastapi import APIRouter, HTTPException

from app.schemas.planning import PlanningCatalogRead, PlanningPricingTable, PlanningQuoteRequest
from app.services.pricing.planning import PlanningPricingError, PlanningSettingsError, catalog_payload, price_planning_scope

router = APIRouter(prefix="/pricing/planning", tags=["planning-pricing"])


@router.get("/catalog", response_model=PlanningCatalogRead)
def planning_catalog() -> PlanningCatalogRead:
    try:
        return catalog_payload()
    except PlanningSettingsError as exc:
        # The PLANNING_* settings are server configuration, so this is a server error, not a client one.
        raise HTTPException(status_code=500, detail=f"planning settings are invalid: {exc}") from exc


@router.post("/quote", response_model=PlanningPricingTable)
def planning_quote(payload: PlanningQuoteRequest) -> PlanningPricingTable:
    try:
        return price_planning_scope(payload.scope, payload.billing_rate)
    except PlanningSettingsError as exc:
        raise HTTPException(status_code=500, detail=f"planning settings are invalid: {exc}") from exc
    except PlanningPricingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
