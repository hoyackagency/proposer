import json
from collections import defaultdict
from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import and_, func, or_
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Client, GeneratedDocument, PricingModel, Proposal
from app.services import quote
from app.services.commercial import earliest_open_day
from app.services.estimates.store import MODEL_TYPE, TYPED_PRICE_TYPE, prices

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

# A second key keeps simultaneous price revisions consistent between the two views.
_NEWEST_PRICE = (PricingModel.created_at.desc(), PricingModel.id.desc())


@router.get("/summary")
def dashboard_summary(session: SessionDep, totals_only: bool = False) -> dict:
    """Return totals and the status pipeline. Omit proposal, client and pricing method details for totals_only."""
    if totals_only:
        return _dashboard_totals(session)

    proposals = list(session.exec(select(Proposal).order_by(Proposal.updated_at.desc())).all())
    clients = list(session.exec(select(Client)).all())
    documents = list(session.exec(select(GeneratedDocument)).all())
    pricing_records = list(session.exec(prices(select(PricingModel)).order_by(*_NEWEST_PRICE)).all())
    latest_pricing_by_proposal: dict[str, PricingModel] = {}
    for pricing in pricing_records:
        latest_pricing_by_proposal.setdefault(str(pricing.proposal_id), pricing)

    status_buckets: dict[str, dict[str, float | int | str]] = {}
    pricing_method_buckets: dict[str, dict[str, float | int | str]] = {}
    client_values: dict[str, dict[str, float | int | str]] = defaultdict(lambda: {"client_id": "", "client": "Unknown", "value": 0.0, "count": 0})

    total_value = 0.0
    priced_count = 0
    for proposal in proposals:
        proposal_id = str(proposal.id)
        pricing = latest_pricing_by_proposal.get(proposal_id)
        value = _value(session, proposal, pricing)
        total_value += value
        if value > 0:
            priced_count += 1

        status = proposal.status or "draft"
        bucket = status_buckets.setdefault(status, {"label": status, "value": 0.0, "count": 0})
        bucket["value"] = float(bucket["value"]) + value
        bucket["count"] = int(bucket["count"]) + 1

        method = proposal.pricing_method or "auto"
        method_bucket = pricing_method_buckets.setdefault(method, {"label": method, "value": 0.0, "count": 0})
        method_bucket["value"] = float(method_bucket["value"]) + value
        method_bucket["count"] = int(method_bucket["count"]) + 1

        client = session.get(Client, proposal.client_id)
        client_bucket = client_values[str(proposal.client_id)]
        client_bucket["client_id"] = str(proposal.client_id)
        client_bucket["client"] = client.company_name if client else "Unknown"
        client_bucket["value"] = float(client_bucket["value"]) + value
        client_bucket["count"] = int(client_bucket["count"]) + 1

    generated_proposal_ids = {str(document.proposal_id) for document in documents}
    pipeline = sorted(status_buckets.values(), key=lambda item: float(item["value"]), reverse=True)
    pricing_methods = sorted(pricing_method_buckets.values(), key=lambda item: float(item["value"]), reverse=True)
    top_clients = sorted(client_values.values(), key=lambda item: float(item["value"]), reverse=True)[:5]

    recent_proposals = []
    for proposal in proposals[:6]:
        pricing = latest_pricing_by_proposal.get(str(proposal.id))
        client = session.get(Client, proposal.client_id)
        recent_proposals.append(
            {
                "id": str(proposal.id),
                "title": proposal.title,
                "client": client.company_name if client else "Unknown",
                "status": proposal.status,
                "pricing_method": proposal.pricing_method,
                "value": _value(session, proposal, pricing),
                "updated_at": proposal.updated_at.isoformat(),
                "campaign_ids": _parse_json_array(proposal.campaign_ids_json),
            }
        )

    return {
        "totals": _totals(total_value, priced_count, proposal_count=len(proposals), client_count=len(clients),
                          document_count=len(documents), generated_count=len(generated_proposal_ids)),
        "pipeline": pipeline,
        "pricing_methods": pricing_methods,
        "top_clients": top_clients,
        "recent_proposals": recent_proposals,
    }


def _offered(session: SessionDep, proposal: Proposal) -> bool:
    """Whether the offer is what the client pays: the price that was accepted, else an offer that has not ended."""
    if not quote.has_offer(proposal):
        return False
    if proposal.acceptance is not None:
        return proposal.acceptance.price == "offer"
    ends_on = proposal.offer.ends_on if proposal.offer is not None else None
    return ends_on is None or ends_on >= earliest_open_day(session, proposal)


def _worth(session: SessionDep, proposal: Proposal, model_type: str, budget: float) -> float:
    offered = _offered(session, proposal)
    if model_type == TYPED_PRICE_TYPE:
        return float(quote.totals(proposal, None, offer=offered).contract_value)
    percent = quote.discount_percent(proposal, None) if offered else None
    return float(budget) if percent is None else float(quote.less(Decimal(str(budget)), percent))


def _value(session: SessionDep, proposal: Proposal, pricing: PricingModel | None) -> float:
    """What a proposal is worth in the lists: its saved price, or its quote items where the person types the prices, with
    the offer the client has."""
    return 0.0 if pricing is None else _worth(session, proposal, pricing.model_type, pricing.total_project_budget)


def _with_typed_prices(session: SessionDep, rows: list, prices) -> list:
    """The rows of the totals, corrected for the proposals whose saved price is not what the client pays: typed prices
    are saved as 0, and an offer lowers the saved one."""
    found = session.exec(select(Proposal, prices.c.model_type, prices.c.total_project_budget)
                         .join(prices, and_(prices.c.proposal_id == Proposal.id, prices.c.rank == 1))
                         .where(or_(prices.c.model_type == TYPED_PRICE_TYPE, Proposal.offer_json.is_not(None)))).all()
    more: dict[str, float] = defaultdict(float)
    priced: dict[str, int] = defaultdict(int)
    for proposal, model_type, budget in found:
        value, label = _worth(session, proposal, model_type, budget), proposal.status or "draft"
        more[label] += value - float(budget)
        priced[label] += (value > 0) - (budget > 0)
    if not any(more.values()):
        return rows
    out = [(label, value + more[label], count, known + priced[label]) for label, value, count, known in rows]
    return sorted(out, key=lambda row: row[1], reverse=True)


def _dashboard_totals(session: SessionDep) -> dict:
    # Keep all four models on the scoped ORM session so the usual organization and membership filters apply.
    prices = select(
        PricingModel.proposal_id, PricingModel.total_project_budget,
        PricingModel.model_type,
        func.row_number().over(partition_by=PricingModel.proposal_id, order_by=_NEWEST_PRICE).label("rank"),
    ).where(PricingModel.model_type != MODEL_TYPE).subquery()
    status = func.coalesce(func.nullif(Proposal.status, ""), "draft")
    budget = func.coalesce(prices.c.total_project_budget, 0.0)
    rows = session.exec(
        select(status, func.sum(budget), func.count(Proposal.id), func.count().filter(budget > 0))
        .select_from(Proposal)
        .outerjoin(prices, and_(prices.c.proposal_id == Proposal.id, prices.c.rank == 1))
        .group_by(status)
        .order_by(func.sum(budget).desc(), func.max(Proposal.updated_at).desc())
    ).all()
    rows = _with_typed_prices(session, rows, prices)
    client_count = session.exec(select(func.count(Client.id))).one()
    document_count, generated_count = session.exec(
        select(func.count(GeneratedDocument.id), func.count(GeneratedDocument.proposal_id.distinct()))
    ).one()
    return {
        "totals": _totals(sum(row[1] for row in rows), sum(row[3] for row in rows),
                          proposal_count=sum(row[2] for row in rows), client_count=client_count,
                          document_count=document_count, generated_count=generated_count),
        "pipeline": [{"label": label, "value": value, "count": count} for label, value, count, _ in rows],
    }


def _totals(total_value: float, priced_count: int, *, proposal_count: int, client_count: int,
            document_count: int, generated_count: int) -> dict:
    return {
        "pipeline_value": round(total_value, 2),
        "proposal_count": proposal_count,
        "priced_proposal_count": priced_count,
        "client_count": client_count,
        "generated_document_count": document_count,
        "generated_proposal_count": generated_count,
        "average_priced_value": round(total_value / priced_count, 2) if priced_count else 0,
    }


def _parse_json_array(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []
