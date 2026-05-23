import json
from collections import defaultdict

from fastapi import APIRouter
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Client, GeneratedDocument, PricingModel, Proposal

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/summary")
def dashboard_summary(session: SessionDep) -> dict:
    proposals = list(session.exec(select(Proposal).order_by(Proposal.updated_at.desc())).all())
    clients = list(session.exec(select(Client)).all())
    documents = list(session.exec(select(GeneratedDocument)).all())
    pricing_records = list(session.exec(select(PricingModel).order_by(PricingModel.created_at.desc())).all())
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
        value = float(pricing.total_project_budget) if pricing else 0.0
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
                "value": float(pricing.total_project_budget) if pricing else 0.0,
                "updated_at": proposal.updated_at.isoformat(),
                "campaign_ids": _parse_json_array(proposal.campaign_ids_json),
            }
        )

    return {
        "totals": {
            "pipeline_value": round(total_value, 2),
            "proposal_count": len(proposals),
            "priced_proposal_count": priced_count,
            "client_count": len(clients),
            "generated_document_count": len(documents),
            "generated_proposal_count": len(generated_proposal_ids),
            "average_priced_value": round(total_value / priced_count, 2) if priced_count else 0,
        },
        "pipeline": pipeline,
        "pricing_methods": pricing_methods,
        "top_clients": top_clients,
        "recent_proposals": recent_proposals,
    }


def _parse_json_array(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []
