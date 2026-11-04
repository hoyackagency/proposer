# backend/app/api/routes/estimate_baselines.py
"""Estimate baselines, calculation traces, verify, replay and the estimation audit trail (Defensible Estimation)."""

import csv
import io
import json
from dataclasses import asdict
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel
from sqlmodel import select

from app.api.channel import ChannelDep
from app.api.deps import SessionDep
from app.estimation.canonical import canonical_json
from app.estimation.trace import reconcile
from app.models.estimation_evidence import EngineRunTrace, EstimateAuditEvent, EstimateBaseline
from app.models.proposal import Proposal
from app.services.engine_runs import service
from app.services.estimation_evidence import baselines as bl
from app.services.estimation_evidence.findings import load_trace
from app.services.estimation_evidence.replay import replay_run, verify_run

router = APIRouter(tags=["estimation"])

CSV_COLUMNS = ["node_id", "formula_id", "output_value", "output_unit", "display_value", "evidence_status",
               "use_status", "calibration_status", "inputs"]


class ReviewBody(BaseModel):
    expected_version: int


class FreezeBody(BaseModel):
    expected_sha256: str


def _call(fn, *args):
    try:
        return fn(*args)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:  # ConflictError is a ValueError; its message carries the current version or hash
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _baseline(b: EstimateBaseline) -> dict:
    return {
        "id": str(b.id), "proposal_id": str(b.proposal_id), "revision": b.revision, "status": b.status,
        "purpose": b.purpose, "maturity": b.maturity, "validity_conditions": b.validity_conditions, "owner": b.owner,
        "boundary": b.boundary, "exclusions": json.loads(b.exclusions_json), "currency": b.currency,
        "definition_snapshot_id": str(b.definition_snapshot_id) if b.definition_snapshot_id else None,
        "definition_hash": b.definition_hash, "requirements": json.loads(b.requirements_json),
        "requirements_sha256": b.requirements_sha256, "canonical_sha256": b.canonical_sha256,
        "preview_sha256": bl.preview_hash(b), "supersedes_id": str(b.supersedes_id) if b.supersedes_id else None,
        "version": b.version, "created_at": b.created_at.isoformat(),
        "frozen_at": b.frozen_at.isoformat() if b.frozen_at else None,
    }


@router.post("/proposals/{proposal_id}/estimate-baselines", status_code=201)
def create_baseline(proposal_id: UUID, payload: bl.BaselineInput, session: SessionDep, channel: ChannelDep) -> dict:
    return _baseline(_call(bl.create_baseline, session, proposal_id, payload, channel))


@router.get("/proposals/{proposal_id}/estimate-baselines")
def list_baselines(proposal_id: UUID, session: SessionDep) -> list[dict]:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return [_baseline(b) for b in bl.list_baselines(session, proposal_id)]


@router.get("/proposals/{proposal_id}/estimate-baselines/{baseline_id}")
def get_baseline(proposal_id: UUID, baseline_id: UUID, session: SessionDep) -> dict:
    return _baseline(_call(bl.get_baseline, session, proposal_id, baseline_id))


@router.post("/proposals/{proposal_id}/estimate-baselines/{baseline_id}/review")
def review_baseline(proposal_id: UUID, baseline_id: UUID, body: ReviewBody, session: SessionDep,
                    channel: ChannelDep) -> dict:
    return _baseline(_call(bl.review_baseline, session, proposal_id, baseline_id, body.expected_version, channel))


@router.post("/proposals/{proposal_id}/estimate-baselines/{baseline_id}/freeze")
def freeze_baseline(proposal_id: UUID, baseline_id: UUID, body: FreezeBody, session: SessionDep,
                    channel: ChannelDep) -> dict:
    return _baseline(_call(bl.freeze_baseline, session, proposal_id, baseline_id, body.expected_sha256, channel))


@router.post("/proposals/{proposal_id}/estimate-baselines/{baseline_id}/supersede", status_code=201)
def supersede_baseline(proposal_id: UUID, baseline_id: UUID, payload: bl.BaselineInput, session: SessionDep,
                       channel: ChannelDep) -> dict:
    return _baseline(_call(bl.supersede_baseline, session, proposal_id, baseline_id, payload, channel))


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}/calculations")
def engine_run_calculations(proposal_id: UUID, run_id: UUID, session: SessionDep, node_id: str | None = None,
                            offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=1000),
                            format: str = Query("json", pattern="^(json|csv)$")):
    run = _call(service.get_run, session, proposal_id, run_id)
    trace = session.get(EngineRunTrace, run.id)
    nodes: list[dict] = []
    problem = None
    if trace is not None:
        loaded, problem = load_trace(trace)  # parse, validate and check the recorded sha256 (an edited trace is not shown)
        nodes = loaded or []
    if format == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(CSV_COLUMNS)
        for n in nodes[offset:offset + limit]:
            display = n.get("display")
            writer.writerow([n["node_id"], n["formula_id"], n["output"]["value"], n["output"]["unit"],
                             display["value"] if display else "", n["evidence_status"], n["use_status"],
                             n["calibration_status"], canonical_json(n["inputs"])])
        return Response(buffer.getvalue(), media_type="text/csv")
    status = "not_recorded" if trace is None else ("altered" if problem else "recorded")
    result: dict = {"trace_status": status, "total": len(nodes), "offset": offset, "limit": limit}
    if problem:
        result["reason"] = problem
    if status != "recorded":
        return {**result, "nodes": [], "reconciliation": []}
    result["reconciliation"] = reconcile(nodes, run.outputs)
    if node_id is not None:
        node = next((n for n in nodes if n["node_id"] == node_id), None)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node {node_id} not found")
        children = [n["node_id"] for n in nodes if any(i.get("from_node") == node_id for i in n["inputs"])]
        return {**result, "nodes": nodes[offset:offset + limit], "node": {**node, "children": children}}
    return {**result, "nodes": nodes[offset:offset + limit]}


@router.get("/proposals/{proposal_id}/engine-runs/{run_id}/verify")
def verify_engine_run(proposal_id: UUID, run_id: UUID, session: SessionDep) -> dict:
    return asdict(verify_run(_call(service.get_run, session, proposal_id, run_id)))


@router.post("/proposals/{proposal_id}/engine-runs/{run_id}/replay")
def replay_engine_run(proposal_id: UUID, run_id: UUID, session: SessionDep) -> dict:
    return asdict(_call(replay_run, session, proposal_id, run_id))


@router.get("/proposals/{proposal_id}/estimate-audit")
def estimate_audit(proposal_id: UUID, session: SessionDep, entity: str | None = None,
                   limit: int = Query(100, ge=1, le=1000)) -> list[dict]:
    if session.get(Proposal, proposal_id) is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    query = select(EstimateAuditEvent).where(EstimateAuditEvent.proposal_id == proposal_id)
    if entity:
        query = query.where(EstimateAuditEvent.entity == entity)
    events = session.exec(query.order_by(EstimateAuditEvent.created_at.desc(), EstimateAuditEvent.id).limit(limit)).all()
    return [{"id": str(e.id), "entity": e.entity, "entity_id": e.entity_id, "action": e.action, "channel": e.channel,
             "actor_verified": e.actor_verified, "detail": json.loads(e.detail_json),
             "created_at": e.created_at.isoformat()} for e in events]
