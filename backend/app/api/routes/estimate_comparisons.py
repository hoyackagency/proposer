"""Immutable sensitivity comparisons and their materialized scenario runs."""

from uuid import UUID

from fastapi import APIRouter, HTTPException

from app.api.channel import ChannelDep
from app.api.deps import SessionDep
from app.estimation.ai.catalog_loader import load_ai_catalog
from app.estimation.compute.catalog_loader import load_compute_prices
from app.services.engine_runs.pipeline import jsonable
from app.services.estimation_evidence import comparisons
from app.services.estimation_evidence.comparisons import ComparisonInput

router = APIRouter(tags=["estimation"])


def _call(fn, *args):
    try:
        return fn(*args)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/proposals/{proposal_id}/estimate-comparisons", status_code=201)
def create_estimate_comparison(proposal_id: UUID, payload: ComparisonInput, session: SessionDep,
                               channel: ChannelDep) -> dict:
    comparison = _call(comparisons.create_comparison, session, proposal_id, payload, channel)
    return comparisons.comparison_dict(comparison)


@router.get("/proposals/{proposal_id}/estimate-comparisons")
def list_estimate_comparisons(proposal_id: UUID, session: SessionDep) -> list[dict]:
    return [comparisons.comparison_dict(row) for row in comparisons.list_comparisons(session, proposal_id)]


@router.get("/proposals/{proposal_id}/estimate-comparisons/{comparison_id}")
def get_estimate_comparison(proposal_id: UUID, comparison_id: UUID, session: SessionDep) -> dict:
    return comparisons.comparison_dict(_call(comparisons.get_comparison, session, proposal_id, comparison_id))


@router.get("/estimation/ai-assumptions")
def list_ai_assumptions() -> dict:
    catalog = load_ai_catalog()
    return {
        "version": catalog.version,
        "assumptions": [jsonable(assumption) for assumption in catalog.assumptions.values()],
    }


@router.get("/estimation/compute-prices")
def list_compute_prices() -> dict:
    catalog = load_compute_prices()
    return {
        "version": catalog.version,
        "prices": [jsonable(price) for price in catalog.prices.values()],
    }
