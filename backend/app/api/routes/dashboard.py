import json
from collections import defaultdict

from fastapi import APIRouter
from sqlalchemy import func
from sqlmodel import select

from app.api.deps import SessionDep
from app.models import Client, GeneratedDocument, Proposal
from app.schemas.dashboard import OpenProposals
from app.services import open_proposals

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


def _proposals_and_values(session: SessionDep) -> tuple[list[Proposal], dict]:
    """Every proposal the session can read, the last changed first, and what each counts for: the contract value its
    quote shows (open_proposals.value_of, the price of Home's wheel), whatever its status. Added quote items count, an
    offer counts while the client has it or once it was accepted, typed prices are the items, and a hidden price counts
    only the items with a price of their own. Each quote is read once for every total and list of a request."""
    proposals = list(session.exec(select(Proposal).order_by(Proposal.updated_at.desc())).all())
    return proposals, {proposal.id: open_proposals.value_of(session, proposal) for proposal in proposals}


def _pipeline(session: SessionDep, proposals: list[Proposal], values: dict) -> list[dict]:
    """The value and the number of proposals of each status, the highest value first, and in `from_link` the part of
    both that discovery links started."""
    linked = open_proposals.started_by_links(session, proposals)
    buckets: dict[str, dict] = {}
    for proposal in proposals:
        status = proposal.status or "draft"
        bucket = buckets.setdefault(status, {"label": status, "value": 0.0, "count": 0,
                                             "from_link": {"value": 0.0, "count": 0}})
        for part in (bucket, bucket["from_link"]) if proposal.id in linked else (bucket,):
            part["value"] = round(part["value"] + values[proposal.id], 2)
            part["count"] += 1
    return sorted(buckets.values(), key=lambda item: item["value"], reverse=True)


@router.get("/summary")
def dashboard_summary(session: SessionDep, totals_only: bool = False) -> dict:
    """Return totals and the status pipeline. Omit proposal, client and pricing method details for totals_only."""
    # Every value is the contract value the proposal's quote shows, the price Home's wheel counts (_proposals_and_values).
    if totals_only:
        return _dashboard_totals(session)

    proposals, values = _proposals_and_values(session)
    clients = list(session.exec(select(Client)).all())
    documents = list(session.exec(select(GeneratedDocument)).all())

    pricing_method_buckets: dict[str, dict[str, float | int | str]] = {}
    client_values: dict[str, dict[str, float | int | str]] = defaultdict(lambda: {"client_id": "", "client": "Unknown", "value": 0.0, "count": 0})

    for proposal in proposals:
        value = values[proposal.id]

        method = proposal.pricing_method or "auto"
        method_bucket = pricing_method_buckets.setdefault(method, {"label": method, "value": 0.0, "count": 0})
        method_bucket["value"] = round(float(method_bucket["value"]) + value, 2)
        method_bucket["count"] = int(method_bucket["count"]) + 1

        client = session.get(Client, proposal.client_id)
        client_bucket = client_values[str(proposal.client_id)]
        client_bucket["client_id"] = str(proposal.client_id)
        client_bucket["client"] = client.company_name if client else "Unknown"
        client_bucket["value"] = round(float(client_bucket["value"]) + value, 2)
        client_bucket["count"] = int(client_bucket["count"]) + 1

    generated_proposal_ids = {str(document.proposal_id) for document in documents}
    pipeline = _pipeline(session, proposals, values)
    pricing_methods = sorted(pricing_method_buckets.values(), key=lambda item: float(item["value"]), reverse=True)
    top_clients = sorted(client_values.values(), key=lambda item: float(item["value"]), reverse=True)[:5]

    recent_proposals = []
    for proposal in proposals[:6]:
        client = session.get(Client, proposal.client_id)
        recent_proposals.append(
            {
                "id": str(proposal.id),
                "title": proposal.title,
                "client": client.company_name if client else "Unknown",
                "status": proposal.status,
                "pricing_method": proposal.pricing_method,
                "value": values[proposal.id],
                "updated_at": proposal.updated_at.isoformat(),
                "campaign_ids": _parse_json_array(proposal.campaign_ids_json),
            }
        )

    return {
        "totals": _totals(values, proposal_count=len(proposals), client_count=len(clients),
                          document_count=len(documents), generated_count=len(generated_proposal_ids)),
        "pipeline": pipeline,
        "pricing_methods": pricing_methods,
        "top_clients": top_clients,
        "recent_proposals": recent_proposals,
    }


@router.get("/open-proposals", response_model=OpenProposals)
def dashboard_open_proposals(session: SessionDep) -> OpenProposals:
    """Every proposal that is Draft, Sent or Pending, for Home's wheel: the price its quote shows, what it waits on, its
    last change and the day it was marked Sent. The session's scope limits the rows to the caller's organization and
    shows a private draft only to its own member."""
    return OpenProposals(proposals=open_proposals.list_open(session))


def _dashboard_totals(session: SessionDep) -> dict:
    """The same totals and pipeline as the full summary, from the same values, without its lists."""
    proposals, values = _proposals_and_values(session)
    client_count = session.exec(select(func.count(Client.id))).one()
    document_count, generated_count = session.exec(
        select(func.count(GeneratedDocument.id), func.count(GeneratedDocument.proposal_id.distinct()))
    ).one()
    return {
        "totals": _totals(values, proposal_count=len(proposals), client_count=client_count,
                          document_count=document_count, generated_count=generated_count),
        "pipeline": _pipeline(session, proposals, values),
    }


def _totals(values: dict, *, proposal_count: int, client_count: int, document_count: int, generated_count: int) -> dict:
    total_value, priced_count = sum(values.values()), sum(value > 0 for value in values.values())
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
