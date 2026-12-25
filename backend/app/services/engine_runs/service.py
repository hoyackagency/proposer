# backend/app/services/engine_runs/service.py
"""Store, adopt and offer engine runs. Commercial values are stamped from the proposal and the organization's settings."""

import hashlib
import json
import logging
from decimal import Decimal
from uuid import UUID

from sqlmodel import Session, select

from app.core import auth
from app.estimation.methods.packages import LaborCostBasis
from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.economics import ECONOMICS_CURRENCY
from app.estimation.registry import default_paths, registry
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace
from app.schemas.org_settings import profile_payment_terms, recorded_payment_terms
from app.services.commercial import BillingRateMissing, billing_rate_for
from app.services.defaults_snapshot import snapshot_payment_terms
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import Commercial, EngineRunInput
from app.services.pricing.sliding_rate import load_plan
from app.services.settings_store import get_org_settings

logger = logging.getLogger(__name__)

ENGINE_VERSION = "ws3a-1"
METHODS_ENGINE = "mm-1"  # the mixed-method path (work packages); recorded only on runs that take it
SCENARIO_ENGINE = "airisk-1"
PLAN_VERSION = "v1.4"


def constants_hash() -> str:
    """SHA-256 over the constants registry files the engines load (Path or importlib Traversable)."""
    digest = hashlib.sha256()
    for path in sorted(default_paths(), key=str):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def artifacts_hash(versions: dict, artifacts: dict) -> str:
    """The hash over a run's versions and artifact manifest (R10): the stored JSON is re-read before hashing."""
    return sha256_of({"versions": versions, "artifacts": artifacts})


def _plain(value) -> Decimal:
    """A Decimal that serialises without an exponent: 180.0 -> 180, 12.5 -> 12.5."""
    number = Decimal(str(value))
    return number.to_integral_value() if number == number.to_integral_value() else number.normalize()


def _proposal(session: Session, proposal_id: UUID) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise LookupError("Proposal not found")
    return proposal


REVIEW_RUNNING = "an automatic review or draft is in progress; wait until it finishes before changing the engine offer"


def _require_review_settled(session: Session, proposal_id: UUID) -> None:
    """Changing the offer mid-review would abort the master revision (the packet hashes the bound pricing)."""
    from app.services.adversarial.dispatch import automatic_result
    from app.services.engine_pricing import ConflictError

    if not automatic_result(session, proposal_id)["terminal"]:
        raise ConflictError(REVIEW_RUNNING)


def get_run(session: Session, proposal_id: UUID, run_id: UUID) -> EngineRun:
    run = session.get(EngineRun, run_id)
    if run is None or run.proposal_id != proposal_id:
        raise LookupError("Engine run not found")
    return run


RATE_NEEDED = "Enter an hourly rate first."


def approved_rate(session: Session, proposal: Proposal, sent: float | None = None) -> Decimal | None:
    """The hourly rate a run of this proposal is priced at, or None when there is none.

    A firm (a client workspace) is priced at its own rate: the one `sent` with a write, then the proposal's, the client's,
    the workspace's. None there means no rate is set, or it is 0: the firm shows no prices. The internal workspace is
    priced at a rate typed on the proposal, and without one from the sliding-rate cost plan, which is Hoyack's own."""
    if auth.is_internal(proposal.organization_id):
        rate = proposal.billing_rate_override
    else:
        try:
            rate = billing_rate_for(session, session.get(Client, proposal.client_id), proposal, sent)
        except BillingRateMissing:
            rate = None
    return _plain(rate) if rate and rate > 0 else None


def current_commercial(session: Session, proposal: Proposal, sent: float | None = None) -> Commercial:
    """The commercial values a run is stamped with. The advance is the proposal's terms, then the terms its defaults
    snapshot records (the organization's hourly terms when it has none), as payment_terms_text prints them; a
    snapshot's none stands for the hourly terms at the seed. The rate floor and the Upwork fee are the organization's
    internal pricing. All three are always stamped: the schema's defaults only parse runs stored before them. The rate is
    approved_rate's; `sent` is the rate sent with a write."""
    settings = get_org_settings(session, proposal.organization_id)
    recorded = recorded_payment_terms(
        snapshot_payment_terms(proposal, profile_payment_terms(settings.commercial.payment_terms.hourly)))
    terms = proposal.payment_terms or recorded.model_dump()
    advance = terms["advance_percent"] if terms.get("advance_percent") is not None else recorded.advance_percent
    return Commercial(
        approved_rate=approved_rate(session, proposal, sent),
        upwork_safe=bool(proposal.upwork_safe),
        upwork_fee_percent=_plain(settings.internal_pricing.upwork_fee_percent),
        rate_floor=_plain(settings.internal_pricing.rate_floor),
        advance_percent=_plain(advance),
    )


def current_labor_cost(session: Session, organization_id: UUID | None = None) -> LaborCostBasis:
    """The organization's labor cost rates (internal pricing, ECO-01); ``rates`` is None when none are set."""
    rates = get_org_settings(session, organization_id).internal_pricing.labor_cost_rates
    return LaborCostBasis(rates=None if not rates else {role: Decimal(str(rate)) for role, rate in rates.items()})


def create_run(session: Session, proposal_id: UUID, inputs: EngineRunInput, created_by: str = "mcp", *,
               allow_scenario: bool = False, restamp: bool = True, commit: bool = True,
               catalog_bundle: dict | None = None, sent_rate: float | None = None) -> EngineRun:
    """Price `inputs` and store the run. `sent_rate` is the hourly rate sent with the write that asks for it. A firm with
    no rate is asked for one: a run without a rate is priced from the internal workspace's cost plan."""
    proposal = _proposal(session, proposal_id)
    if inputs.scenario is not None and not allow_scenario:
        raise ValueError("scenario metadata is service-stamped; create an estimate comparison instead")
    # Public runs never trust caller commercials or labor rates. Comparisons preserve the base's already-stamped values.
    commercial = current_commercial(session, proposal, sent_rate) if restamp else None
    if commercial is not None and commercial.approved_rate is None and not auth.is_internal(proposal.organization_id):
        raise ValueError(RATE_NEEDED)
    stamped = inputs.model_copy(update={
        "commercial": commercial,
        "labor_cost": current_labor_cost(session, proposal.organization_id) if inputs.packages else None,
        "delivery_block_cap_hours": (
            Decimal(proposal.max_block_hours) if proposal.max_block_hours is not None else inputs.delivery_block_cap_hours
        ),
    }) if restamp else inputs.model_copy(deep=True)
    snapshot_text = snapshot_id = None
    economics_currency = ECONOMICS_CURRENCY
    if inputs.baseline_id is not None:
        from app.services.estimation_evidence.baselines import bound_snapshot, get_baseline  # engine_pricing imports this module

        baseline = get_baseline(session, proposal_id, inputs.baseline_id)
        if baseline.status != "frozen":
            raise ValueError("bind a frozen baseline")
        if sha256_of([r.model_dump(mode="json") for r in inputs.requirements]) != baseline.requirements_sha256:
            raise ValueError(f"the run's requirements differ from baseline revision {baseline.revision}")
        snapshot = bound_snapshot(session, baseline)  # re-hashes the stored baseline and snapshot (ValueError -> 409)
        snapshot_text, snapshot_id = snapshot.text, str(snapshot.id)
        economics_currency = baseline.currency
    from app.services.estimation_evidence.artifacts import artifact_manifest  # it reads ENGINE_VERSION from here

    from app.services.engine_runs.mixed import _phase3_requested

    reg = catalog_bundle["reg"] if catalog_bundle is not None else registry()
    catalog = catalog_bundle["catalog"] if catalog_bundle is not None else (load_catalog() if stamped.packages else None)
    phase3 = bool(stamped.packages) and _phase3_requested(stamped)
    ai_catalog = risk_policy = compute_prices = None
    if phase3:
        if catalog_bundle is not None:
            ai_catalog = catalog_bundle["ai_catalog"]
            risk_policy = catalog_bundle["risk_policy"]
            compute_prices = catalog_bundle["compute_prices"]
        else:
            from app.estimation.ai.catalog_loader import load_ai_catalog
            from app.estimation.compute.catalog_loader import load_compute_prices
            from app.estimation.risk.catalog_loader import load_risk_policy

            ai_catalog, risk_policy, compute_prices = load_ai_catalog(), load_risk_policy(), load_compute_prices()
    result = run_engines(stamped, reg, load_plan(reg), snapshot=snapshot_text, snapshot_id=snapshot_id, catalog=catalog,
                         ai_catalog=ai_catalog, risk_policy=risk_policy, compute_prices=compute_prices,
                         economics_currency=economics_currency)
    # Payload columns are write-once (ImmutablePayloadError): compute every one before the first INSERT.
    inputs_json = stamped.model_dump_json()
    archived = catalog_bundle["manifest"] if catalog_bundle is not None else None
    manifest = {**artifact_manifest(session, phase3=phase3, archived=archived), "quote_locators": result.quote_locators}
    if result.trace_error is not None:
        manifest["trace_error"] = result.trace_error
    constants_sha256 = catalog_bundle["constants_sha256"] if catalog_bundle is not None else constants_hash()
    versions = {"engine": ENGINE_VERSION, "plan": PLAN_VERSION, "constants_sha256": constants_sha256}
    if catalog is not None:
        versions["methods_engine"] = METHODS_ENGINE
        versions["methods_catalog"] = catalog.version
    if phase3:
        versions["scenario_engine"] = SCENARIO_ENGINE
    run = EngineRun(
        proposal_id=proposal_id,
        schema_version=2,
        legacy_evidence_status="assessed",
        baseline_id=inputs.baseline_id,
        created_by=created_by,
        status=result.status,
        reason=result.reason,
        inputs_json=inputs_json,
        outputs_json=json.dumps(result.outputs),
        inputs_sha256=sha256_of(json.loads(inputs_json)),
        outputs_sha256=sha256_of(result.outputs),
        artifacts_json=json.dumps(manifest),
        versions_json=json.dumps(versions),
        artifacts_sha256=artifacts_hash(versions, manifest),
    )
    session.add(run)
    if result.trace is not None:
        session.flush()  # the run row first: the trace's run_id references it; one transaction, one commit
        session.add(EngineRunTrace(run_id=run.id, nodes_json=canonical_json(result.trace), sha256=sha256_of(result.trace),
                                   node_count=len(result.trace)))
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(run)
    return run


def adopt(session: Session, proposal_id: UUID, run_id: UUID, channel: str = "ui") -> EngineRun:
    proposal = _proposal(session, proposal_id)
    _require_review_settled(session, proposal_id)
    run = get_run(session, proposal_id, run_id)
    if run.inputs.get("scenario") is not None:
        raise ValueError("sensitivity comparison runs cannot be adopted or offered")
    if run.status != "complete":
        raise ValueError(f"only a complete run can be adopted; this run is {run.status}")
    for other in session.exec(select(EngineRun).where(EngineRun.proposal_id == proposal_id, EngineRun.adopted == True)).all():  # noqa: E712
        other.adopted = False
        session.add(other)
    run.adopted = True
    offer = proposal.engine_offer
    cleared = None
    if offer and offer.get("run_id") != str(run.id):
        cleared = offer
        proposal.engine_offer_json = None
        session.add(proposal)
    session.add(run)
    from app.services.estimation_evidence.audit import record_event

    record_event(session, proposal_id, "run", run.id, "adopt", channel, {"run_id": str(run.id), "cleared_offer": cleared})
    session.commit()
    session.refresh(run)
    _warm_preview(proposal)
    return run


def set_offer(session: Session, proposal_id: UUID, run_id: UUID, row_id: str, exception_reason: str | None = None,
              channel: str = "ui") -> dict:
    from datetime import datetime, timezone

    from app.services.engine_pricing import ConflictError
    from app.services.estimation_evidence.audit import record_event
    from app.services.estimation_evidence.findings import evidence_findings
    from app.services.estimation_evidence.replay import verify_run

    proposal = _proposal(session, proposal_id)
    _require_review_settled(session, proposal_id)
    run = get_run(session, proposal_id, run_id)
    if run.inputs.get("scenario") is not None:
        raise ConflictError("sensitivity comparison runs cannot be adopted or offered")
    if not run.adopted:
        raise ValueError("the offer must come from the adopted run")
    rows = {r["row_id"]: r for r in run.outputs.get("client", {}).get("menu", [])}
    if row_id not in rows or not rows[row_id].get("priced"):
        raise ValueError(f"row {row_id} is not a priced row of this run")
    if verify_run(run).status == "altered":
        logger.info("engine offer refused: proposal %s run %s codes payload_altered", proposal_id, run.id)
        raise ConflictError("the run payload was altered; it cannot be offered")  # no waiver
    reason = (exception_reason or "").strip()
    selectable = rows[row_id].get("selectable") is not False
    if not selectable and not reason:
        raise ValueError(f"row {row_id} needs owner review: send exception_reason to offer it")
    offer: dict = {"run_id": str(run.id), "row_id": row_id}
    if not selectable:
        offer["exception"] = {"reason": reason, "channel": channel,
                              "recorded_at": datetime.now(timezone.utc).isoformat()}
    findings = evidence_findings(session, run, offer)
    blocking = [f.code for f in findings if f.severity == "block"]
    if blocking:
        logger.info("engine offer refused: proposal %s run %s codes %s", proposal_id, run.id, ",".join(blocking))
        raise ConflictError("the run has blocking evidence findings and cannot be offered: " + ", ".join(blocking))
    proposal.engine_offer_json = json.dumps(offer)
    session.add(proposal)
    record_event(session, proposal_id, "offer", run.id, "set", channel,
                 {"row_id": row_id, "selectable": selectable, "exception_reason": reason or None,
                  "findings": [f.code for f in findings]})
    from app.services.layout import editor

    editor.try_enqueue(session, proposal_id, reason="offer_changed")
    session.commit()
    _warm_preview(proposal)
    return offer


def _warm_preview(proposal) -> None:
    """FB-32: render the preview in the background after an adoption or an offer (committed), so it is cached."""
    from app.services import preview_cache

    preview_cache.warm(proposal.organization_id, proposal.id)


def clear_offer(session: Session, proposal_id: UUID, channel: str = "ui", *, commit: bool = True) -> dict:
    from app.services.estimation_evidence.audit import record_event

    proposal = _proposal(session, proposal_id)
    _require_review_settled(session, proposal_id)
    previous = proposal.engine_offer
    proposal.engine_offer_json = None
    session.add(proposal)
    record_event(session, proposal_id, "offer", (previous or {}).get("run_id") or proposal_id, "clear", channel,
                 {"previous": previous})
    if commit:
        session.commit()
    return {"offer": None}


def client_view(run: EngineRun) -> dict:
    return run.outputs.get("client", {})


def summary(run: EngineRun) -> dict:
    hours = run.outputs.get("estimate", {}).get("hours", {})
    return {"id": str(run.id), "created_at": run.created_at.isoformat(), "created_by": run.created_by, "status": run.status,
            "reason": run.reason, "p70_hours": hours.get("P70"), "adopted": run.adopted,
            "scenario_only": run.inputs.get("scenario") is not None}
