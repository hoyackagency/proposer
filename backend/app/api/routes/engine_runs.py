# backend/app/api/routes/engine_runs.py
"""Engine runs (WS3a): stored estimate-and-price runs, adoption, offer and the client-safe view."""

import json
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import select

from app.api.channel import ChannelDep
from app.api.deps import PersonIfOffered, SessionDep
from app.models.engine_run import EngineRun
from app.models.proposal import Proposal
from app.services.engine_pricing import draft_run_mismatch, hours_allowance, offer_applies, offer_status, stale_reason
from app.services.engine_runs import service
from app.services.engine_runs.schemas import EngineRunInput

router = APIRouter(tags=["engine-runs"])


class OfferChoice(BaseModel):
    run_id: UUID
    row_id: str
    exception_reason: str | None = Field(default=None, max_length=1000)


def _full(run: EngineRun) -> dict:
    return {**service.summary(run), "proposal_id": str(run.proposal_id), "versions": json.loads(run.versions_json),
            "inputs": run.inputs, "outputs": run.outputs,
            "baseline_id": str(run.baseline_id) if run.baseline_id else None, "schema_version": run.schema_version,
            "legacy_evidence_status": run.legacy_evidence_status, "inputs_sha256": run.inputs_sha256,
            "outputs_sha256": run.outputs_sha256, "artifacts_sha256": run.artifacts_sha256}


def _call(fn, *args):
    try:
        return fn(*args)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/proposals/{proposal_id}/engine-runs", status_code=201)
def create_engine_run(proposal_id: UUID, payload: EngineRunInput, session: SessionDep, channel: ChannelDep) -> dict:
    return _full(_call(service.create_run, session, proposal_id, payload, channel))


@router.get("/proposals/{proposal_id}/engine-runs")
def list_engine_runs(proposal_id: UUID, session: SessionDep) -> list[dict]:
    runs = session.exec(select(EngineRun).where(EngineRun.proposal_id == proposal_id).order_by(EngineRun.created_at)).all()
    return [service.summary(run) for run in runs]


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}")
def get_engine_run(proposal_id: UUID, run_id: UUID, session: SessionDep) -> dict:
    return _full(_call(service.get_run, session, proposal_id, run_id))


@router.post("/proposals/{proposal_id}/engine-runs/{run_id}/adopt", dependencies=[PersonIfOffered])
def adopt_engine_run(proposal_id: UUID, run_id: UUID, session: SessionDep, channel: ChannelDep) -> dict:
    return _full(_call(service.adopt, session, proposal_id, run_id, channel))


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}/client-view")
def engine_run_client_view(proposal_id: UUID, run_id: UUID, session: SessionDep) -> dict:
    return service.client_view(_call(service.get_run, session, proposal_id, run_id))


@router.put("/proposals/{proposal_id}/engine-offer", dependencies=[PersonIfOffered])
def set_engine_offer(proposal_id: UUID, choice: OfferChoice, session: SessionDep, channel: ChannelDep) -> dict:
    return _call(service.set_offer, session, proposal_id, choice.run_id, choice.row_id, choice.exception_reason, channel)


@router.delete("/proposals/{proposal_id}/engine-offer", dependencies=[PersonIfOffered])
def clear_engine_offer(proposal_id: UUID, session: SessionDep, channel: ChannelDep) -> dict:
    return _call(service.clear_offer, session, proposal_id, channel)


@router.get("/proposals/{proposal_id}/engine-offer")
def engine_offer_status(proposal_id: UUID, session: SessionDep) -> dict:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    view = offer_status(session, proposal)[0]
    from app.services import document_service

    try:
        draft = document_service.latest_proposal_draft(session, proposal_id)
    except ValueError:
        draft = None
    reason = stale_reason(session, proposal, draft)
    offer = proposal.engine_offer
    findings = []
    if offer:
        from app.services.estimation_evidence.findings import evidence_findings

        try:
            offered_run = session.get(EngineRun, UUID(str(offer.get("run_id"))))
        except ValueError:
            offered_run = None
        if offered_run is not None and offered_run.proposal_id == proposal_id:
            findings = [f.as_dict() for f in evidence_findings(session, offered_run)]
    status = {
        "offer": offer,
        "stale_reason": reason,
        "applies": offer_applies(session, proposal, draft),
        "draft_run_mismatch": draft_run_mismatch(session, proposal, draft),
        "milestones": [_status_milestone(m) for m in view.milestones] if view else [],
        "findings": findings,
    }
    if offer and offer.get("exception"):
        status["exception"] = offer["exception"]
    allowance = hours_allowance(view) if view else None
    if allowance:  # for the firm: the client view does not carry it
        status["hours_allowance"] = allowance.model_dump()
    return status


def _status_milestone(m: dict) -> dict:
    """A milestone for the offer status: id and titles, plus the plan label and note when it has them (WS6)."""
    entry = {"id": m["id"], "titles": m.get("titles", [])}
    for key in ("label", "note"):
        if m.get(key):
            entry[key] = m[key]
    return entry
