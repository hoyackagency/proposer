# backend/app/api/routes/estimate_checks.py
"""Independent estimate checks and their reconciliations (MET-07)."""

from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.channel import ChannelDep
from app.api.deps import SessionDep
from app.services.estimation_evidence import checks as ck
from app.services.estimation_evidence.checks import Action, CheckInput

router = APIRouter(tags=["estimation"])


class ReconcileBody(BaseModel):
    explanation: str
    action: Action


def _call(fn, *args):
    try:
        return fn(*args)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:  # ConflictError is a ValueError
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/proposals/{proposal_id}/engine-runs/{run_id}/checks", status_code=201)
def create_check(proposal_id: UUID, run_id: UUID, payload: CheckInput, session: SessionDep,
                 channel: ChannelDep) -> dict:
    check = _call(ck.record_check, session, proposal_id, run_id, payload, channel)
    return ck.check_dict(check, [])


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}/checks")
def list_checks(proposal_id: UUID, run_id: UUID, session: SessionDep) -> list[dict]:
    return _call(ck.list_checks, session, proposal_id, run_id)


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}/findings")
def run_findings(proposal_id: UUID, run_id: UUID, session: SessionDep) -> dict:
    from app.models.proposal import Proposal
    from app.services.engine_runs import service
    from app.services.estimation_evidence.findings import evidence_findings

    run = _call(service.get_run, session, proposal_id, run_id)
    proposal = session.get(Proposal, proposal_id)
    offered = str((proposal.engine_offer or {}).get("run_id")) == str(run.id) if proposal is not None else False
    return {"run_id": str(run.id), "offered": offered,
            "findings": [f.as_dict() for f in evidence_findings(session, run)]}


@router.post("/proposals/{proposal_id}/estimate-checks/{check_id}/reconcile", status_code=201)
def reconcile_check(proposal_id: UUID, check_id: UUID, body: ReconcileBody, session: SessionDep,
                    channel: ChannelDep) -> dict:
    return ck.reconciliation_dict(
        _call(ck.reconcile_check, session, proposal_id, check_id, body.explanation, body.action, channel))
