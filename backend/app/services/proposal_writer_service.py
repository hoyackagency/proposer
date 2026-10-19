import json
import logging
import logging.handlers
import math
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager
from uuid import UUID

import httpx
from pydantic import ValidationError
from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from app.core import config as app_config
from app.core.config import get_settings
from app.models.client import CLIENT_INTERNAL_FIELDS
from app.models import AgentConfig, AgentRun, Campaign, Client, PricingModel, Proposal, QARecord
from app.schemas.planning import PlanningPricingTable, PlanningScopeInputs
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import (
    HERMES_PROFILE_RE,
    PLANNING_ENGAGEMENT_KINDS,
    PlanningDraft,
    PricingCostModel,
    ProposalDraft,
    ProposalDraftUpdate,
    ProposalSectionRegenerateRequest,
    ProposalWriterRequest,
    invalid_profile_message,
)
from app.schemas.gov import GovDraftUpdate, GovProposalDraft
from app.services.variants import registry as variant_registry
from app.services import exhibits as exhibits_service
from app.services import hermes_client
from app.services import llm_ledger


EDITABLE_DRAFT_FIELDS = {
    "overview_objectives",
    "issues_you_face",
    "solutions_that_define_success",
    "scope_limitations",
    "pricing",
    "executive_summary",
}

EXECUTIVE_SIGNATURE_BLOCK = """-Brandon Cross
CEO, Hoyack LLC
brandon@hoyack.com
(210)639-8324 - Cell
(512) 967-3270 - Office

Schedule a meeting:
https://calendly.com/hoyack"""

PRICING_PAYMENT_TERMS = (
    "Payment terms: Hoyack will invoice 20% of the approved project budget up front as a project deposit. "
    "After kickoff, Hoyack will invoice monthly based on time accrued."
)
DEFAULT_BILLING_RATE = 125

EXHIBITS_WRITER_RULE = (
    "Also include the key exhibits: an array (at most 6) of supporting tables for the Exhibits section, each an object with "
    "title, intro, columns (2-8 short labels) and rows (arrays of plain-text cells, one per column). Add a table only for tabular "
    "facts stated in the input or adversarial constraints, such as scope by workflow, schedule, capacity options or the P50-P80 range. "
    "Copy those facts exactly; never invent or derive numbers. Never put dollar amounts or any currency in an exhibit; money belongs in "
    "the Pricing section only. Do not use the characters |, < or > in exhibits. Do not add a milestone task table; Hoyack adds that one. "
    "Use an empty array when the input has no such facts. "
)

# Agent-config keys that route the model call (Hermes owns them); the prompt never shows them.
PROMPT_EXCLUDED_SETTINGS = frozenset({"hermes_profile", "llm_provider", "llm_model", "reasoning_effort", "thinking_mode", "thinking_budget_tokens"})


def _is_standard_writer_path(proposal: Proposal, request: ProposalWriterRequest) -> bool:
    """The Hoyack consultative path: not Gov, not a planning engagement, not the Thunderstaff variant."""
    if proposal.proposal_template == "gov" or _is_planning_request(request):
        return False
    return variant_registry.variant_for_campaigns(_proposal_campaigns(proposal)).key != THUNDERSTAFF_VARIANT_KEY


def _resolve_payment_terms(request: ProposalWriterRequest, proposal: Proposal | None) -> PaymentTerms | None:
    """Request, then proposal, then company default. Upwork-safe proposals always pay through Upwork escrow."""
    terms = request.payment_terms
    if terms is None and proposal is not None and proposal.payment_terms:
        terms = PaymentTerms.model_validate(proposal.payment_terms)
    if terms is None:
        from app.services.company_profile import load as load_company_profile

        terms = load_company_profile().default_payment_terms
    if terms is not None and proposal is not None and proposal.upwork_safe and terms.type != "upwork_escrow":
        terms = terms.model_copy(update={"type": "upwork_escrow"})
    return terms


def _apply_experience(draft: ProposalDraft, proposal: Proposal) -> ProposalDraft:
    from app.services import company_profile, experience as experience_service

    return experience_service.apply_experience(draft, company_profile.load(), proposal.experience)


def _writer_exhibits_instruction(request: ProposalWriterRequest | None) -> str:
    return EXHIBITS_WRITER_RULE if request is not None and request.include_exhibits else ""
DEFAULT_WEEKLY_HOURS = 15
THUNDERSTAFF_VARIANT_KEY = "thunderstaff_subscription"

PLANNING_RULES_BLOCK = """

Planning engagement rules:
- For planning engagements, the only price in the document is the planning fixed fee; implementation and remediation are described as later, separately priced work.
- Do not invent any dollar figure, hour total, phase duration, or implementation price. The pricing section is rendered deterministically from the planning table and presents exactly that fee and those deliverables.
- solutions_that_define_success must describe the planning deliverables and their sequence (requirements, specifications, prototype where included, code planning, PRDs, story-point estimation) and state that implementation is scoped and priced from the planning output.
- If the client requires a binding implementation total up front, say plainly that this proposal offers the planning engagement and that implementation pricing follows planning. Still state no implementation price."""


def _is_planning_request(request: ProposalWriterRequest | None) -> bool:
    return bool(request is not None and request.engagement_kind in PLANNING_ENGAGEMENT_KINDS)


def _planning_request_fields(request: ProposalWriterRequest) -> dict:
    """Planning keys for run input payloads. Empty for non-planning runs so existing payloads do not change."""
    if request.engagement_kind is None and request.planning_tier is None and request.planning_scope_override is None:
        return {}
    return {
        "engagement_kind": request.engagement_kind,
        "planning_tier": request.planning_tier,
        "planning_scope_override": request.planning_scope_override.model_dump() if request.planning_scope_override else None,
    }


def _planning_identity_from_output(run: AgentRun) -> dict:
    """Recover the planning kind (and a requested tier) from a stored planning table.

    Derived runs written by older code, or by callers that dropped the request
    keys, still identify themselves as planning through output_json.
    """
    try:
        table = json.loads(run.output_json or "{}").get("planning_table")
    except (json.JSONDecodeError, AttributeError):
        return {}
    if not isinstance(table, dict) or table.get("engagement_kind") not in PLANNING_ENGAGEMENT_KINDS:
        return {}
    identity = {"engagement_kind": table["engagement_kind"]}
    if table.get("tier_source") == "requested" and table.get("tier"):
        identity["planning_tier"] = table["tier"]
    return identity


# Keys a planning draft carries beside the ProposalDraft fields. Only these survive
# an edit or a section regeneration; a Thunderstaff draft's extras are dropped on
# edit exactly as they were before planning existed.
PLANNING_DRAFT_EXTRA_KEYS = ("planning_table", "planning_scope")


def _planning_extra_fields(raw: dict) -> dict:
    return {key: raw[key] for key in PLANNING_DRAFT_EXTRA_KEYS if raw.get(key) is not None}


def _planning_review(draft: ProposalDraft, extra_fields: dict | None) -> tuple[str | None, str | None, dict]:
    """Re-run the planning price guard on a derived (edited or merged) draft.

    The fresh run's guard judged the fresh draft; an edit or a merge produces a new
    client-facing text, so the draft that is actually saved is what gets checked
    (spec 3.7.5: a human looks, nothing is silently dropped). Returns
    (status or None, error_message or None, input_json fields).
    """
    table_data = (extra_fields or {}).get("planning_table")
    if not table_data:
        return None, None, {}
    from app.services import planning_writer_service

    try:
        table = PlanningPricingTable.model_validate(table_data)
    except ValidationError as exc:
        raise ValueError("stored planning table is invalid; regenerate the pricing section") from exc
    reasons = planning_writer_service.unexpected_amounts(
        draft,
        planning_writer_service.allowed_amounts(table),
        planning_writer_service.pricing_allowed_amounts(table),
    )
    if reasons:
        return "needs_review", f"{planning_writer_service.UNEXPECTED_PRICE_REASON}: " + "; ".join(reasons), {"review_reasons": reasons}
    return None, None, {"review_reasons": []}


def _inherited_request_fields(latest_run: AgentRun) -> dict:
    """Request keys a derived run (edit, section regeneration) must carry.

    A planning proposal stays a planning proposal across edits: without these
    keys a later "regenerate pricing" would fall into the Hoyack pricing
    modeler or _fallback_cost_model and invent a price. Empty for non-planning
    runs so their derived-run payloads do not change.
    """
    request = _writer_request_from_run(latest_run)
    if not _is_planning_request(request):
        return {}
    return {
        **_planning_request_fields(request),
        "pricing_method": request.pricing_method,
        "billing_rate_override": request.billing_rate_override,
        "target_budget": request.target_budget,
        "adversarial_constraints": request.adversarial_constraints,
        "allow_research_plan": request.allow_research_plan,
        "hermes_profile": request.hermes_profile,
        "research_mode": request.research_mode,
    }


GENERATION_LOG_PATH = Path("logs") / "proposal_writer.jsonl"
# Size-based rotation: proposal_writer.jsonl rolls to .1 ... .5 at 20 MB, the oldest dropped (about 25 MB had
# accumulated on the live host with no rotation at all).
GENERATION_LOG_MAX_BYTES = 20 * 1024 * 1024
GENERATION_LOG_BACKUP_COUNT = 5
LOGGER = logging.getLogger("app.proposal_writer")
# The JSONL event log has its own logger so its lines reach the rotating file only; LOGGER still mirrors every
# event to the application log as before.
EVENT_LOGGER = logging.getLogger("app.proposal_writer.events")
EVENT_LOGGER.setLevel(logging.INFO)
EVENT_LOGGER.propagate = False
_generation_log_lock = threading.Lock()
_generation_log_state: tuple[Path, logging.handlers.RotatingFileHandler] | None = None


def run_proposal_writer(
    session: Session,
    proposal_id: UUID,
    request: ProposalWriterRequest | None = None,
) -> AgentRun:
    started = time.perf_counter()
    request = request or ProposalWriterRequest()
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    client = session.get(Client, proposal.client_id)
    qa_records = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id).order_by(PricingModel.created_at.desc())).first()
    llm_config: dict[str, object] | None = None
    if _is_standard_writer_path(proposal, request):
        request = request.model_copy(update={"payment_terms": _resolve_payment_terms(request, proposal)})
    run = _create_running_writer_run(session, proposal, client, qa_records, pricing, request)

    campaigns = _proposal_campaigns(proposal)
    if proposal.proposal_template == "gov":
        from app.services.gov_writer_service import run_gov_writer
        return run_gov_writer(session, proposal, client, list(qa_records), campaigns, pricing, request, run)
    if _is_planning_request(request):
        from app.services import planning_writer_service

        return planning_writer_service.run_planning_writer(
            session=session,
            proposal=proposal,
            client=client,
            qa_records=list(qa_records),
            campaigns=campaigns,
            pricing=pricing,
            request=request,
            run=run,
        )
    variant = variant_registry.variant_for_campaigns(campaigns)
    if variant.key == THUNDERSTAFF_VARIANT_KEY:
        from app.services import thunderstaff_writer_service

        return thunderstaff_writer_service.run_thunderstaff_writer(
            session=session,
            proposal=proposal,
            client=client,
            qa_records=list(qa_records),
            campaigns=campaigns,
            request=request,
            run=run,
            context=_proposal_context(proposal, client, list(qa_records), pricing, request),
            payment_terms=_payment_terms_for_request(request),
            resolve_llm=_resolve_llm_config,
            configure_env=_prepare_hermes,
            build_llm=_build_crewai_llm,
            extract_json=_extract_json,
        )

    _log_generation_event(
        "proposal_writer.start",
        run=run,
        proposal=proposal,
        client=client,
        request=request,
        qa_count=len(qa_records),
        latest_pricing_id=str(pricing.id) if pricing else None,
    )

    view = None  # the engine offer that prices this draft (WS3c), when there is one
    try:
        stage_started = time.perf_counter()
        llm_config = _resolve_llm_config(request)
        _log_generation_event(
            "proposal_writer.llm_resolved",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(stage_started),
            llm_provider=llm_config["provider"],
            hermes_profile=llm_config["hermes_profile"],
            model_string=llm_config["model_string"],
        )
        stage_started = time.perf_counter()
        from app.services import engine_pricing, engine_pricing_render

        view = engine_pricing.engine_offer_view(session, proposal) if _is_standard_writer_path(proposal, request) else None
        facts = engine_pricing_render.facts_block(view, engine_pricing.payment_terms_text(session, proposal)) if view else None
        raw_draft = _run_crewai_writer(proposal, client, qa_records, pricing, request, run_id=run.id, **({"engine_facts": facts} if facts else {}))
        if view:
            # The engine prices this draft: the writer's own sizing is never rendered or stored.
            raw_draft = raw_draft.model_copy(update={"pricing_model": None})
        _log_generation_event(
            "proposal_writer.crewai_completed",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(stage_started),
        )
        stage_started = time.perf_counter()
        draft = _finalize_client_facing_draft(
            _sanitize_client_facing_draft(raw_draft),
            client,
            request,
        )
        draft = exhibits_service.apply_exhibits(draft, request.include_exhibits)
        draft = _apply_experience(draft, proposal)
        if view:
            draft = draft.model_copy(update={"milestone_scope": engine_pricing.describe_milestones(view, request)})
        _log_generation_event(
            "proposal_writer.draft_finalized",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(stage_started),
            output_chars=len(draft.model_dump_json()),
        )
        status = "completed"
        error_message = None
        model_used = _llm_model_used(llm_config)
    except Exception as exc:
        _log_generation_event(
            "proposal_writer.error",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(started),
            error_type=type(exc).__name__,
            error_message=hermes_client.redact(str(exc)),
            traceback=hermes_client.redact(traceback.format_exc(limit=8)),
        )
        if request.force_llm:
            run.status = "failed"
            run.error_message = hermes_client.redact(f"{type(exc).__name__}: {exc}")
            run.completed_at = datetime.now(timezone.utc)
            session.add(run)
            session.commit()
            session.refresh(run)
            raise
        stage_started = time.perf_counter()
        draft = _finalize_client_facing_draft(_fallback_draft(qa_records, pricing, request, client), client, request)
        draft = exhibits_service.apply_exhibits(draft, request.include_exhibits)
        draft = _apply_experience(draft, proposal)
        _log_generation_event(
            "proposal_writer.fallback_completed",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(stage_started),
        )
        status = "fallback"
        error_message = hermes_client.redact(str(exc))
        model_used = "deterministic-fallback"

    # Stamp the engine run whose offer priced this draft, so a later export without a usable offer blocks.
    draft = draft.model_copy(update={"engine_run_id": view.run_id if view else None})
    stage_started = time.perf_counter()
    cost_model_record = None if view else _save_ai_cost_model(session, proposal_id, draft.pricing_model)
    _log_generation_event(
        "proposal_writer.cost_model_saved",
        run=run,
        proposal=proposal,
        client=client,
        request=request,
        elapsed_ms=_elapsed_ms(stage_started),
        pricing_model_id=str(cost_model_record.id) if cost_model_record else None,
    )

    run.input_json = json.dumps(_writer_run_input_payload(request, proposal, cost_model_record, llm_config, status))
    run.output_json = draft.model_dump_json()
    run.model_used = model_used
    run.status = status
    run.error_message = error_message
    run.completed_at = datetime.now(timezone.utc)
    session.add(run)
    session.commit()
    session.refresh(run)
    _log_generation_event(
        "proposal_writer.completed",
        run=run,
        proposal=proposal,
        client=client,
        request=request,
        elapsed_ms=_elapsed_ms(started),
        status=status,
        model_used=model_used,
    )
    return run


def _create_running_writer_run(
    session: Session,
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
) -> AgentRun:
    payload = {
        "status": "running",
        "proposal_title": proposal.title,
        "client_id": str(client.id) if client else None,
        "client_company": client.company_name if client else None,
        "qa_record_count": len(qa_records),
        "latest_pricing_id": str(pricing.id) if pricing else None,
        "target_budget": request.target_budget,
        "adversarial_constraints_chars": len(request.adversarial_constraints or ""),
        "allow_research_plan": request.allow_research_plan,
        **({"include_exhibits": True} if request.include_exhibits else {}),
        **({"payment_terms": request.payment_terms.model_dump()} if request.payment_terms else {}),
        "force_llm": request.force_llm,
        "hermes_profile": request.hermes_profile,
        "research_mode": request.research_mode,
        "pricing_method": request.pricing_method,
        "billing_rate_override": request.billing_rate_override,
    }
    payload.update(_planning_request_fields(request))
    lock_proposal_drafts(session, proposal.id)  # created_at order must match commit order.
    run = AgentRun(
        proposal_id=proposal.id,
        agent_name="proposal_writer",
        input_json=json.dumps(payload),
        output_json="{}",
        model_used="pending",
        status="running",
        completed_at=None,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def _writer_run_input_payload(
    request: ProposalWriterRequest,
    proposal: Proposal,
    cost_model_record: PricingModel | None,
    llm_config: dict[str, object] | None,
    status: str,
) -> dict:
    payload = {
        "target_budget": request.target_budget,
        "adversarial_constraints": request.adversarial_constraints,
        "allow_research_plan": request.allow_research_plan,
        **({"include_exhibits": True} if request.include_exhibits else {}),
        **({"payment_terms": request.payment_terms.model_dump()} if request.payment_terms else {}),
        "proposal_title": proposal.title,
        "pricing_model_id": str(cost_model_record.id) if cost_model_record else None,
        "hermes_profile": llm_config["hermes_profile"] if llm_config and status == "completed" else request.hermes_profile,
        "research_mode": request.research_mode,
        "pricing_method": request.pricing_method,
        "billing_rate_override": request.billing_rate_override,
    }
    payload.update(_planning_request_fields(request))
    return payload


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _log_generation_event(event: str, **payload: object) -> None:
    record = _json_safe_log_record(event, payload)
    line = json.dumps(record, sort_keys=True)
    LOGGER.info("%s %s", event, line)
    try:
        _generation_log_handler()
        EVENT_LOGGER.info("%s", line)  # the handler's formatter is the bare message, so the file line is exactly `line`
    except Exception:
        LOGGER.exception("failed to write proposal generation log")


def _generation_log_handler() -> logging.handlers.RotatingFileHandler:
    """The rotating handler on GENERATION_LOG_PATH, configured once and attached to EVENT_LOGGER.

    Keyed by path: a test or script that points GENERATION_LOG_PATH elsewhere gets a handler on that file and the
    previous one is closed and detached. The size and backup count are read when the handler is created.
    """
    global _generation_log_state
    path = GENERATION_LOG_PATH
    with _generation_log_lock:
        if _generation_log_state is not None and _generation_log_state[0] == path:
            return _generation_log_state[1]
        if _generation_log_state is not None:
            EVENT_LOGGER.removeHandler(_generation_log_state[1])
            _generation_log_state[1].close()
            _generation_log_state = None
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=GENERATION_LOG_MAX_BYTES, backupCount=GENERATION_LOG_BACKUP_COUNT, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        EVENT_LOGGER.addHandler(handler)
        _generation_log_state = (path, handler)
        return handler


def _json_safe_log_record(event: str, payload: dict[str, object]) -> dict:
    run = payload.pop("run", None)
    proposal = payload.pop("proposal", None)
    client = payload.pop("client", None)
    request = payload.pop("request", None)
    record: dict[str, object] = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if isinstance(run, AgentRun):
        record["agent_run_id"] = str(run.id)
        record["agent_status"] = run.status
    if isinstance(proposal, Proposal):
        record["proposal_id"] = str(proposal.id)
        record["proposal_title"] = proposal.title
        record["pricing_method"] = proposal.pricing_method
        record["campaign_ids_json"] = proposal.campaign_ids_json
        record["billing_rate_override"] = proposal.billing_rate_override
    if isinstance(client, Client):
        record["client_id"] = str(client.id)
        record["client_company"] = client.company_name
        record["client_billing_rate"] = client.billing_rate
    if isinstance(request, ProposalWriterRequest):
        record["request"] = {
            "target_budget": request.target_budget,
            "adversarial_constraints_chars": len(request.adversarial_constraints or ""),
            "allow_research_plan": request.allow_research_plan,
            **({"include_exhibits": True} if request.include_exhibits else {}),
            **({"payment_terms": request.payment_terms.model_dump()} if request.payment_terms else {}),
            "force_llm": request.force_llm,
            "hermes_profile": request.hermes_profile,
            "research_mode": request.research_mode,
            "pricing_method": request.pricing_method,
            "billing_rate_override": request.billing_rate_override,
        }
        record["request"].update(_planning_request_fields(request))
    for key, value in payload.items():
        if key == "traceback" and isinstance(value, str):
            record[key] = value[-6000:]
        elif isinstance(value, (str, int, float, bool)) or value is None:
            record[key] = value
        else:
            record[key] = str(value)
    return record


def latest_proposal_draft(session: Session, proposal_id: UUID) -> ProposalDraft | GovProposalDraft | None:
    run = _latest_writer_run(session, proposal_id)
    if run is None:
        return None
    try:
        from app.services.document_profiles import parse_draft
        if run.status in {"running", "failed"}:
            proposal = session.get(Proposal, proposal_id)
            if proposal and (proposal.proposal_template == "gov" or json.loads(run.input_json).get("template_key") == "gov"):
                raise ValueError("No completed Gov draft is available; generate a proposal first")
        return parse_draft(json.loads(run.output_json))
    except ValidationError as exc:
        if json.loads(run.output_json).get("template_key") == "gov":
            raise ValueError("Saved Gov draft is invalid; regenerate or restore a valid version") from exc
        # Returning None here renders an empty document with no error anywhere
        # in the UI, so make the cause visible in the logs at least.
        LOGGER.warning(
            "stored draft for proposal %s (run %s, model %s) does not validate as ProposalDraft; "
            "document generation will produce an empty proposal: %s",
            proposal_id, run.id, run.model_used, exc,
        )
        return None


def update_latest_proposal_draft(
    session: Session,
    proposal_id: UUID,
    update: ProposalDraftUpdate | GovDraftUpdate,
) -> AgentRun:
    if session.get(Proposal, proposal_id) is None:
        raise ValueError("Proposal not found")
    # Read the latest draft under the per-proposal draft lock (released when the edit commits).
    lock_proposal_drafts(session, proposal_id)
    latest_run = _latest_writer_run(session, proposal_id)
    if latest_run is None:
        raise ValueError("Proposal writer run not found")
    raw = json.loads(latest_run.output_json)
    if raw.get("template_key") == "gov":
        from app.services.gov_writer_service import update_gov_draft
        return update_gov_draft(session, proposal_id, latest_run, update)
    if isinstance(update, GovDraftUpdate):
        raise ValueError("The saved draft is not a Gov draft; regenerate with Gov first")
    draft = ProposalDraft.model_validate(raw)
    extra_fields = _planning_extra_fields(raw)
    data = draft.model_dump()
    update_data = update.model_dump(exclude_unset=True)
    stored_model = draft.pricing_model.model_dump() if draft.pricing_model else None
    changed = (
        (update_data.get("pricing") is not None and update_data["pricing"] != draft.pricing)
        or (update_data.get("pricing_model") is not None and update_data["pricing_model"] != stored_model)
    )
    if changed:
        from app.services.engine_pricing import refuse_pricing_edit

        refuse_pricing_edit(session, session.get(Proposal, proposal_id), draft)
    if update.exhibits is not None:
        exhibits_service.require_valid_exhibits(update.exhibits)
    for key, value in update_data.items():
        if (key in EDITABLE_DRAFT_FIELDS or key in ("exhibits", "relevant_experience", "milestone_scope")) and value is not None:
            data[key] = value
    updated = ProposalDraft.model_validate(data)
    status, error_message, review_fields = _planning_review(updated, extra_fields)
    return _save_draft_run(
        session,
        proposal_id,
        updated,
        input_json={
            "edited_from_run_id": str(latest_run.id),
            "edit_fields": list(update_data.keys()),
            **_inherited_request_fields(latest_run),
            **review_fields,
        },
        status=status or "edited",
        model_used=latest_run.model_used,
        extra_fields=extra_fields or None,
        error_message=error_message,
    )


def regenerate_proposal_section(
    session: Session,
    proposal_id: UUID,
    request: ProposalSectionRegenerateRequest,
) -> AgentRun:
    latest = _latest_writer_run(session, proposal_id)
    if latest and json.loads(latest.output_json).get("template_key") == "gov":
        from app.services.gov_writer_service import regenerate_gov_section
        return regenerate_gov_section(session, proposal_id, latest, request)
    section_key = request.section_key
    if section_key not in EDITABLE_DRAFT_FIELDS:
        raise ValueError("Invalid proposal section.")
    latest_run = _latest_writer_run(session, proposal_id)
    if latest_run is None:
        raise ValueError("Proposal writer run not found")
    current = ProposalDraft.model_validate_json(latest_run.output_json)
    writer_request = _writer_request_from_run(latest_run)
    if request.instruction:
        note = f"\n\nSection regeneration instruction for {section_key}: {request.instruction}"
        writer_request.adversarial_constraints = (writer_request.adversarial_constraints or "") + note
    planning = _is_planning_request(writer_request)
    if section_key == "pricing" and not planning:
        from app.services.engine_pricing import refuse_pricing_edit

        refuse_pricing_edit(session, session.get(Proposal, proposal_id), current)
        return _regenerate_pricing_section(session, proposal_id, current, latest_run, writer_request, request.instruction)
    current_raw = json.loads(latest_run.output_json)
    if planning and section_key != "pricing" and writer_request.planning_scope_override is None:
        # Regenerating a narrative section must not re-size (and so re-price) the plan:
        # reuse the stored counts so the fee is reproduced deterministically without a sizing call.
        stored_scope = current_raw.get("planning_scope")
        if isinstance(stored_scope, dict):
            try:
                writer_request.planning_scope_override = PlanningScopeInputs.model_validate(stored_scope)
            except ValidationError as exc:
                # Never guess (spec 3.5): a bad stored scope must not silently re-size the plan.
                raise ValueError("stored planning scope is invalid; regenerate the pricing section") from exc
    from app.models.review_outbox import intermediate_draft

    with intermediate_draft(session):
        regenerated_run = run_proposal_writer(session, proposal_id, writer_request)
    if planning and regenerated_run.status == "failed":
        raise ValueError(f"Planning regeneration failed: {regenerated_run.error_message}")
    regenerated_raw = json.loads(regenerated_run.output_json)
    regenerated = ProposalDraft.model_validate(regenerated_raw)
    extra_fields = _planning_extra_fields(current_raw)
    data = current.model_dump()
    data[section_key] = getattr(regenerated, section_key)
    planning_fields: dict = {}
    if planning:
        if section_key == "pricing":
            data["pricing_model"] = regenerated_raw.get("pricing_model")
            extra_fields.update(_planning_extra_fields(regenerated_raw))
            planning_fields = {"pricing_model_id": _loads_dict(regenerated_run.input_json).get("pricing_model_id")}
        else:
            # The merged draft keeps its previous table, so it keeps the row that table was saved as.
            planning_fields = {"pricing_model_id": _loads_dict(latest_run.input_json).get("pricing_model_id")}
    merged = ProposalDraft.model_validate(data)
    # The fresh run's guard judged the fresh draft, not this merge: a stray figure in the
    # merged section would otherwise be saved as a clean run, and a flag on a field that
    # was not merged would wrongly carry over. Check the draft that is actually saved.
    status, error_message, review_fields = _planning_review(merged, extra_fields)
    return _save_draft_run(
        session,
        proposal_id,
        merged,
        input_json={
            "regenerated_from_run_id": str(latest_run.id),
            "source_regeneration_run_id": str(regenerated_run.id),
            "section_key": section_key,
            "instruction": request.instruction,
            **_inherited_request_fields(latest_run),
            **planning_fields,
            **review_fields,
        },
        status=status or "section-regenerated",
        model_used=regenerated_run.model_used,
        extra_fields=extra_fields or None,
        error_message=error_message,
    )


# input_json keys that belong to the one-time adversarial review of a specific run. Derived runs
# (edits, regenerations) must not inherit them from the run they were derived from.
REVIEW_MARKER_KEYS = (
    "adversarial_panel_id",
    "master_revision_of",
    "review_round",
    "revision",
    "selected_round",
    "reviewed_content_sha256",
)
# Lineage keys a derived writer run carries, most specific first.
WRITER_LINEAGE_KEYS = ("edited_from_run_id", "regenerated_from_run_id", "master_revision_of")


def _without_review_markers(payload: dict) -> dict:
    return {key: value for key, value in payload.items() if key not in REVIEW_MARKER_KEYS}


def _origin_writer_run(session: Session, run: AgentRun, max_depth: int = 64) -> AgentRun:
    """Walk edit, section-regeneration and master-revision lineage back to the originating run.

    Default-template edits and regenerations drop most of the writer request (profile,
    constraints, budget), so the run that carries the full request is the fresh writer run the
    chain started from. Stops at the first run without a usable lineage key.
    """
    current = run
    seen = {run.id}
    for _ in range(max_depth):
        data = _loads_dict(current.input_json)
        parent_id = next((data.get(key) for key in WRITER_LINEAGE_KEYS if data.get(key)), None)
        if not parent_id:
            return current
        try:
            parent = session.get(AgentRun, UUID(str(parent_id)))
        except (TypeError, ValueError):
            return current
        if (
            parent is None
            or parent.id in seen
            or parent.proposal_id != run.proposal_id
            or parent.agent_name != "proposal_writer"
        ):
            return current
        seen.add(parent.id)
        current = parent
    return current


def lock_proposal_drafts(session: Session, proposal_id: UUID) -> None:
    """Serialize draft writes for one proposal until the current transaction ends.

    Writer runs are ordered by created_at, so a run built before another run's save but committed
    after it would sort older and be hidden from the latest view. Every draft save (fresh writer
    run, owner edit, section regeneration, Gov edit, the review's master revision) takes this
    lock before reading the latest draft or building its run. Postgres: a row lock on the
    proposal. SQLite has no row locks: a no-op write takes the database write lock instead.
    """
    from sqlalchemy import update as sql_update

    if session.get_bind().dialect.name == "sqlite":
        session.execute(
            sql_update(Proposal).where(Proposal.id == proposal_id).values(id=Proposal.id)
        )
    else:
        session.exec(
            select(Proposal.id).where(Proposal.id == proposal_id).with_for_update()
        ).first()


def _latest_writer_run(session: Session, proposal_id: UUID) -> AgentRun | None:
    return session.exec(
        select(AgentRun)
        .where(AgentRun.proposal_id == proposal_id, AgentRun.agent_name == "proposal_writer")
        .order_by(AgentRun.created_at.desc())
    ).first()


def _save_draft_run(
    session: Session,
    proposal_id: UUID,
    draft: ProposalDraft,
    input_json: dict,
    status: str,
    model_used: str,
    extra_fields: dict | None = None,
    error_message: str | None = None,
) -> AgentRun:
    output_json = (
        draft.model_dump_json()
        if not extra_fields
        else json.dumps({**extra_fields, **draft.model_dump()}, ensure_ascii=False, separators=(",", ":"))
    )
    lock_proposal_drafts(session, proposal_id)  # created_at order must match commit order.
    run = AgentRun(
        proposal_id=proposal_id,
        agent_name="proposal_writer",
        input_json=json.dumps(input_json),
        output_json=output_json,
        model_used=model_used,
        status=status,
        error_message=error_message,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def _regenerate_pricing_section(
    session: Session,
    proposal_id: UUID,
    current: ProposalDraft,
    latest_run: AgentRun,
    writer_request: ProposalWriterRequest,
    instruction: str | None,
) -> AgentRun:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        raise ValueError("Proposal not found")
    client = session.get(Client, proposal.client_id)
    qa_records = session.exec(select(QARecord).where(QARecord.proposal_id == proposal_id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal_id).order_by(PricingModel.created_at.desc())).first()
    if _is_standard_writer_path(proposal, writer_request):
        writer_request = writer_request.model_copy(update={"payment_terms": _resolve_payment_terms(writer_request, proposal)})
    model_used = "deterministic-pricing-fallback"
    try:
        cost_model = _run_crewai_pricing_modeler(proposal, client, qa_records, pricing, current, writer_request)
        llm_config = _resolve_llm_config(writer_request)
        model_used = _llm_model_used(llm_config)
    except Exception:
        target_budget = writer_request.target_budget or (pricing.total_project_budget if pricing else 0)
        cost_model = _fallback_cost_model(target_budget, _effective_billing_rate(client, writer_request, proposal))
    normalized = _normalize_pricing_model(cost_model, _effective_billing_rate(client, writer_request, proposal))
    data = current.model_dump()
    if normalized:
        data["pricing_model"] = normalized.model_dump()
        data["pricing"] = _render_pricing_model_markdown(normalized, _payment_terms_for_request(writer_request))
    merged = exhibits_service.refresh_computed_exhibit(ProposalDraft.model_validate(data))
    cost_model_record = _save_ai_cost_model(session, proposal_id, normalized)
    return _save_draft_run(
        session,
        proposal_id,
        merged,
        input_json={
            "regenerated_from_run_id": str(latest_run.id),
            "section_key": "pricing",
            "instruction": instruction,
            "pricing_model_id": str(cost_model_record.id) if cost_model_record else None,
            "hermes_profile": writer_request.hermes_profile,
            "research_mode": writer_request.research_mode,
        },
        status="section-regenerated",
        model_used=model_used,
    )


def _save_ai_cost_model(session: Session, proposal_id: UUID, cost_model: PricingCostModel | None) -> PricingModel | None:
    if cost_model is None:
        return None
    deposit_percentage = 0.20
    record = PricingModel(
        proposal_id=proposal_id,
        model_type="ai_cost_model",
        hourly_rate=round(cost_model.billing_rate, 2),
        estimated_hours=round(cost_model.total_hours, 2),
        sprint_blocks=max(1, round(cost_model.total_hours / 100)) if cost_model.total_hours else None,
        deposit_amount=round(cost_model.total_budget * deposit_percentage, 2),
        deposit_percentage=deposit_percentage,
        weekly_burn=round(cost_model.weekly_burn, 2),
        timeline_weeks=cost_model.timeline_weeks,
        total_project_budget=round(cost_model.total_budget, 2),
        value_inputs_json=json.dumps({"pricing_source": "crew_ai_pricing_model_expert"}),
        value_outputs_json=cost_model.model_dump_json(),
        pricing_rationale=cost_model.constraint_rationale,
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return record


def _stored_hermes_profile(data: dict) -> str | None:
    """The profile a stored run's request names, for runs written before or after WS8.

    A run written through a direct provider (llm_provider "openai" and the like) names no profile, so a later
    revision or regeneration resolves to the configured default instead of its old model.
    """
    profile = data.get("hermes_profile")
    if not profile and str(data.get("llm_provider") or "").strip().lower() == "hermes":
        profile = data.get("llm_model")
    profile = str(profile).strip() if profile else ""
    return profile if HERMES_PROFILE_RE.match(profile) else None


def _writer_request_from_run(run: AgentRun) -> ProposalWriterRequest:
    try:
        data = json.loads(run.input_json)
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if data.get("engagement_kind") is None:
        data.update(_planning_identity_from_output(run))
    return ProposalWriterRequest(
        target_budget=data.get("target_budget"),
        adversarial_constraints=data.get("adversarial_constraints"),
        allow_research_plan=bool(data.get("allow_research_plan", True)),
        include_exhibits=bool(data.get("include_exhibits", False)),
        payment_terms=data.get("payment_terms"),
        force_llm=True,
        hermes_profile=_stored_hermes_profile(data),
        research_mode=data.get("research_mode"),
        pricing_method=data.get("pricing_method"),
        billing_rate_override=data.get("billing_rate_override"),
        engagement_kind=data.get("engagement_kind"),
        planning_tier=data.get("planning_tier"),
        planning_scope_override=data.get("planning_scope_override"),
    )


def default_hermes_profile() -> str:
    """The profile a request without hermes_profile resolves to: the active proposal_writer config, then HERMES_PROFILE.

    Each candidate is stripped before the next is tried, so a blank config value falls through to HERMES_PROFILE.
    """
    agent_profile = str(_active_agent_settings("proposal_writer").get("hermes_profile") or "").strip()
    return agent_profile or str(get_settings().hermes_profile or "").strip()


def _resolve_llm_config(request: ProposalWriterRequest) -> dict[str, object]:
    """The Hermes profile that answers this request and how CrewAI reaches it.

    Proposer chooses only the profile (request, then the active proposal_writer config, then HERMES_PROFILE);
    Hermes owns the model, the reasoning level and the persona. There is no other provider. The profile must be on
    the writer allowlist (HERMES_WRITER_PROFILES): the live preflight cannot see a profile's MCP servers.
    """
    settings = get_settings()
    profile = (request.hermes_profile or default_hermes_profile()).strip()
    if not HERMES_PROFILE_RE.match(profile):
        raise RuntimeError(invalid_profile_message(profile))
    allowed = app_config.writer_profiles()
    if profile not in allowed:
        raise RuntimeError(
            f"Hermes profile '{profile}' is not an allowed writer profile; allowed: {', '.join(sorted(allowed))}. "
            "Add it to HERMES_WRITER_PROFILES once it is provisioned tool-less."
        )
    base_url = _hermes_base_url(settings.hermes_api_base, profile)
    api_key = app_config.get_hermes_api_key()
    if not api_key:
        raise RuntimeError(
            "Hermes is not configured: HERMES_API_KEY is not set and no API_SERVER_KEY was found in "
            f"{settings.hermes_api_key_file}."
        )
    alias = (settings.hermes_model_alias or "hermes-agent").strip()
    return {
        "provider": "hermes",
        "hermes_profile": profile,
        "model_name": profile,
        "model_string": f"openai/{alias}",
        "base_url": base_url,
        "api_key": api_key,
        "timeout": settings.hermes_timeout_seconds,
        "model_used": f"hermes/{profile}",
    }


def _hermes_base_url(api_base: str | None, profile: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("Hermes is not configured: set HERMES_API_BASE (e.g. http://host.docker.internal:8642).")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return f"{base}/v1" if profile == "default" else f"{base}/p/{profile}/v1"


def _llm_model_used(llm_config: dict[str, object]) -> str:
    """The label stored on AgentRun.model_used: hermes/<profile>."""
    return str(llm_config.get("model_used") or llm_config["model_string"])


def _crewai_llm_kwargs(llm_config: dict[str, object]) -> dict[str, object]:
    """CrewAI reaches the gateway as an OpenAI-compatible endpoint: bare alias, explicit provider, route, key, timeout.

    Nothing else is sent: the profile owns reasoning, thinking and temperature. max_retries=0: the gateway keeps
    running a request the client abandoned, so a retry would start a second run; a failed call fails the write.
    """
    return {
        "model": str(llm_config["model_string"]).partition("/")[2],
        "provider": "openai",
        "base_url": llm_config["base_url"],
        "api_key": llm_config["api_key"],
        "timeout": llm_config["timeout"],
        "max_retries": 0,
    }


def _request_chars(messages) -> int:
    """The normalised text length of everything a call sends (the WS9 measure, summed over the messages)."""
    if isinstance(messages, str):
        return len(messages)
    return sum(
        hermes_client.message_text_length(m.get("content") if isinstance(m, dict) else getattr(m, "content", None))
        for m in messages or []
    )


def _note_gateway_response(response: httpx.Response) -> None:
    """Copy the gateway facts of one chat response onto the calling thread's open ledger handle."""
    handle = llm_ledger.current_handle()
    if handle is None:
        return
    handle.http_status = response.status_code
    handle.session_id = response.headers.get("X-Hermes-Session-Id") or handle.session_id
    try:
        body = response.json()
    except ValueError:
        return
    if not isinstance(body, dict):
        return
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
    if usage is not None:
        handle.usage = usage
    runtime = body.get("runtime") if isinstance(body.get("runtime"), dict) else None
    if runtime is None and usage is not None and isinstance(usage.get("runtime"), dict):
        runtime = usage["runtime"]
    if runtime is not None and isinstance(runtime.get("model"), str):
        handle.effective_model = runtime["model"]
    choices = body.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            handle.response_chars = hermes_client.message_text_length(message.get("content"))


def _ledger_response_hook(response: httpx.Response) -> None:
    """httpx response hook of the writer LLM's sync client. Runs in the calling thread; never raises."""
    try:
        response.read()
        _note_gateway_response(response)
    except Exception as exc:  # the ledger must never disturb a model call
        LOGGER.warning("llm ledger response hook failed: %s", hermes_client.redact(f"{type(exc).__name__}: {exc}"))


async def _ledger_async_response_hook(response: httpx.Response) -> None:
    """The async twin of _ledger_response_hook, for the client acall() uses."""
    try:
        await response.aread()
        _note_gateway_response(response)
    except Exception as exc:  # the ledger must never disturb a model call
        LOGGER.warning("llm ledger response hook failed: %s", hermes_client.redact(f"{type(exc).__name__}: {exc}"))


def _is_timeout(exc: BaseException) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or type(exc).__name__ == "APITimeoutError":
            return True
        exc = exc.__cause__ or exc.__context__
    return False


_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _crewai_usage(llm: object) -> dict[str, int]:
    usage = getattr(llm, "_token_usage", None)
    return {k: int(usage.get(k) or 0) for k in _USAGE_KEYS} if isinstance(usage, dict) else {}


@contextmanager
def _ledgered_call(llm: object, messages, profile: str, requested_model: str):
    """One ledger row for one crewai model call, written on every exit (ok, refused, error, timeout).

    The gateway facts come from the response hook. When the hook saw no body on a call that succeeded (a client
    that bypassed the hook), crewai's own token counter delta across the call stands in, and only when positive."""
    handle = llm_ledger.open_call(profile=profile, requested_model=requested_model,
                                  request_chars=_request_chars(messages))
    before = _crewai_usage(llm)
    outcome, error = "ok", None
    try:
        yield
    except hermes_client.HermesMessageTooLarge as exc:
        outcome, error = "refused", str(exc)
        raise
    except BaseException as exc:
        outcome, error = ("timeout" if _is_timeout(exc) else "error"), (str(exc) or type(exc).__name__)
        raise
    finally:
        if outcome == "ok" and handle.http_status is None and handle.usage is None and before:
            delta = {k: v - before.get(k, 0) for k, v in _crewai_usage(llm).items()}
            if delta.get("total_tokens", 0) > 0:
                handle.usage = delta
        llm_ledger.close_call(handle, outcome=outcome, error=error)


def _build_crewai_llm(llm_cls: type, llm_config: dict[str, object]) -> object:
    """A crewai LLM bound to the gateway whose every call is checked against the gateway's message cap first and
    recorded in the WS14 ledger.

    crewai assembles the prompts itself (task description, context, earlier task outputs), so the check sits on
    the call: a message over the cap raises hermes_client.HermesMessageTooLarge before anything is sent, instead
    of the gateway truncating it silently. The cap and its source are read once per LLM build.

    The guard subclasses the class of the instance crewai returned, not llm_cls: crewai.LLM(...) is a factory
    that, given provider="openai", returns a native OpenAICompletion (not an instance of LLM, let alone of a
    subclass of it), so overriding call() on a subclass of LLM would never run. The returned instance adopts the
    guard class.

    Ledger: call()/acall() open a ledger handle and close it on every exit. The gateway facts (status, usage,
    runtime.model, X-Hermes-Session-Id) are read by an httpx response hook on the OpenAI clients, which runs in the
    calling thread (or task) before call() returns. crewai 1.14.4 hands one client_params dict to both OpenAI(...)
    and AsyncOpenAI(...), and each rejects the other's httpx client type, so the hooked clients cannot travel in
    client_params: the guard overrides the two client builders instead and the clients are rebuilt after the swap.
    """
    cap, source = hermes_client.message_cap()
    profile = str(llm_config["hermes_profile"])
    requested_model = get_settings().hermes_model_alias
    llm = llm_cls(**_crewai_llm_kwargs(llm_config))
    concrete = type(llm)  # the provider class the factory chose (OpenAICompletion for the gateway)

    class Guarded(concrete):  # type: ignore[misc,valid-type]
        def call(self, messages, *args, **kwargs):
            with _ledgered_call(self, messages, profile, requested_model):
                hermes_client.check_message_sizes(messages, cap, source)
                return super().call(messages, *args, **kwargs)

        async def acall(self, messages, *args, **kwargs):
            # crewai's async paths (kickoff_async, async flows) bypass call(); the same check sits here.
            with _ledgered_call(self, messages, profile, requested_model):
                hermes_client.check_message_sizes(messages, cap, source)
                return await super().acall(messages, *args, **kwargs)

        def _build_sync_client(self):
            from openai import OpenAI

            hooked = httpx.Client(timeout=self.timeout, event_hooks={"response": [_ledger_response_hook]})
            return OpenAI(**{**self._get_client_params(), "http_client": hooked})

        def _build_async_client(self):
            from openai import AsyncOpenAI

            hooked = httpx.AsyncClient(timeout=self.timeout, event_hooks={"response": [_ledger_async_response_hook]})
            return AsyncOpenAI(**{**self._get_client_params(), "http_client": hooked})

    Guarded.__name__ = Guarded.__qualname__ = f"Guarded{concrete.__name__}"  # a guard in tracebacks, not a disguise
    llm.__class__ = Guarded
    if hasattr(concrete, "_build_sync_client"):  # the native provider: swap in the hooked clients
        llm._client = llm._build_sync_client()
        llm._async_client = llm._build_async_client()
    return llm


def _prepare_hermes(llm_config: dict[str, object]) -> None:
    """Fail before the first model call when the gateway is not configured or the profile is not tool-less.

    Nothing is exported to the environment: the key travels in crewai.LLM(api_key=...). The preflight runs once per
    LLM setup (the writer crew once, each planning stage once), never per crew task.
    """
    settings = get_settings()
    profile = str(llm_config["hermes_profile"])
    _hermes_base_url(settings.hermes_api_base, profile)
    if not app_config.get_hermes_api_key():
        raise RuntimeError("Hermes is not configured: HERMES_API_KEY / API_SERVER_KEY not found.")
    try:
        hermes_client.preflight(profile)
    except hermes_client.HermesError as exc:
        raise RuntimeError(str(exc)) from exc


ENGINE_PRICING_WRITER_RULE = (
    "pricing_model must be null: Hoyack prices this proposal from the controlling price facts in the context and "
    "inserts the pricing tables itself. Keep the pricing field to a short introduction and state no other price. "
)


def _run_crewai_writer(
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
    run_id: UUID | None = None,
    engine_facts: str | None = None,
) -> ProposalDraft:
    started = time.perf_counter()
    llm_config = _resolve_llm_config(request)
    _log_generation_event(
        "crewai_writer.configure_provider.start",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        llm_provider=llm_config["provider"],
        hermes_profile=llm_config["hermes_profile"],
        model_string=llm_config["model_string"],
    )
    _prepare_hermes(llm_config)
    _log_generation_event(
        "crewai_writer.configure_provider.completed",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        elapsed_ms=_elapsed_ms(started),
    )
    os.environ.setdefault("XDG_DATA_HOME", str((Path.cwd() / ".crewai-data").resolve()))
    os.environ.setdefault("CREWAI_STORAGE_DIR", "proposer")

    stage_started = time.perf_counter()
    from crewai import Agent, Crew, LLM, Process, Task
    _log_generation_event(
        "crewai_writer.imported",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        elapsed_ms=_elapsed_ms(stage_started),
    )

    stage_started = time.perf_counter()
    llm = _build_crewai_llm(LLM, llm_config)
    context = _proposal_context(proposal, client, qa_records, pricing, request, engine_facts=engine_facts)
    _log_generation_event(
        "crewai_writer.context_built",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        elapsed_ms=_elapsed_ms(stage_started),
        context_chars=len(context),
        qa_count=len(qa_records),
    )

    adversarial_estimator = Agent(
        role="Adversarial Proposal Estimator",
        goal="Challenge scope, price, and assumptions so the proposal fits the client's real budget.",
        backstory=(
            "You are a pragmatic senior delivery lead. You protect both Hoyack and the client by shrinking scope, "
            "calling out integration risk, and refusing to imply that a small budget can buy a large automation platform."
        ),
        llm=llm,
        verbose=False,
        max_retry_limit=0,  # one attempt per task: a re-run would start another gateway run
    )
    proposal_writer = Agent(
        role="Hoyack Proposal Writer",
        goal="Write a concise, founder-led Hoyack proposal using the approved scope and pricing constraint.",
        backstory=(
            "You write in Brandon Cross's direct style: practical, specific, business-outcome driven, and honest about uncertainty."
        ),
        llm=llm,
        verbose=False,
        max_retry_limit=0,
    )
    pricing_model_expert = Agent(
        role="Pricing Model Expert",
        goal="Turn project scope, constraints, and client billing settings into a structured milestone cost model.",
        backstory=(
            "You are a delivery pricing expert. You break projects into milestones, estimate high-level internal tasks, "
            "apply the blended billing rate, and keep pricing aligned with client constraints without hiding scope tradeoffs."
        ),
        llm=llm,
        verbose=False,
        max_retry_limit=0,
    )

    estimate_task = Task(
        description=(
            "Review the proposal context adversarially. Apply any adversarial constraints exactly as given. "
            "If the constraints include price, rate, time, cash-flow, scope, sequencing, or client expectation signals, "
            "use those as the controlling scope/pricing facts and define the smallest honest phase. "
            "Identify what must be excluded. Do not invent a budget that is not present in the proposal context. "
            "Do not invent phase durations, hour ranges, fixed caps, or dollar ranges that are not explicitly present in the context, except direct arithmetic from an explicit hourly rate and explicit hours. "
            "Do not mark explicit In Scope, required, critical, must include, or most important items as exclusions. Protected scope may be simplified, but it must remain in scope unless the user explicitly removes it. "
            "This adversarial memo is internal only; it may discuss overridden estimates or conflicting assumptions, but the final client-facing proposal must not. "
            "Never frame a controlling constraint as a conflict in the client-facing proposal; simply write the proposal around the controlling constraint.\n\n"
            f"{context}"
        ),
        expected_output="A concise adversarial scope and estimate memo with exclusions, delivery risks, and budget-fit logic.",
        agent=adversarial_estimator,
    )
    pricing_task = Task(
        description=(
            "Using the adversarial memo and proposal context, create a structured pricing cost model as JSON only. "
            "No markdown fences. The JSON must have exactly these keys: billing_rate, recommended_weekly_hours, "
            "weekly_burn, timeline_weeks, total_hours, total_budget, milestones, deferred_items, constraint_rationale. "
            "milestones must be an array of 2-5 objects with keys: milestone, scope, tasks, hours, estimate, notes. "
            "tasks must be an array of high-level internal task objects with keys: task, hours, notes. "
            "Use the client billing_rate from context as the blended billing rate. If absent, use 125. "
            "Use the selected pricing method from context. For t_and_m, estimate hours and multiply by the blended billing rate. "
            "Default recommended_weekly_hours to 15 unless constraints set a different delivery pace. "
            "weekly_burn must equal recommended_weekly_hours multiplied by billing_rate. "
            "timeline_weeks must be the ceiling of total_hours divided by recommended_weekly_hours, with a minimum of 1. "
            "For each milestone, estimate must equal hours multiplied by billing_rate. total_hours and total_budget must equal the milestone totals. "
            "If a budget cap or expectation is lower than the full estimated scope, shrink optional or lower-priority work to fit the cap. "
            "Do not defer explicit In Scope, required, critical, must include, or most important items. Reduce optional/stretch work, implementation depth, integrations, polish, or post-MVP scope before cutting protected scope. "
            "Record deferred work in deferred_items and keep the client-facing milestone scope aligned to the constrained budget. "
            "Use constraints fairly as controlling facts. Do not mention discarded, overridden, prior, or conflicting estimates. "
            "Do not invent unsupported features or downstream automation that the constraints do not support.\n\n"
            "When the proposal context includes a selected campaign, avoid one giant milestone. Use the campaign's workflow hour assumptions "
            "and default pricing table to break the work into granular milestones that mirror its delivery units (for example: base setup/harness install, "
            "system connections at the campaign hours-per-system assumption, workflow/process design per unit, build per unit, and iteration turns when requested or implied). "
            "A single unit may remain one milestone, but setup and integrations should not be hidden inside it.\n\n"
            f"{context}"
        ),
        expected_output="Valid JSON matching the structured pricing cost model schema.",
        agent=pricing_model_expert,
        context=[estimate_task],
    )
    writer_task = Task(
        description=(
            "Using the adversarial memo and proposal context, write the proposal as JSON only. "
            "No markdown fences. The JSON must have exactly these keys: "
            "overview_objectives, issues_you_face, solutions_that_define_success, scope_limitations, pricing, "
            "executive_summary, adversarial_estimate_notes, research_plan, pricing_model, relevant_experience_ids"
            + (", exhibits" if request.include_exhibits else "")
            + ". "
            "scope_limitations, adversarial_estimate_notes, research_plan and relevant_experience_ids must be arrays of strings. "
            + _writer_exhibits_instruction(request)
            + "overview_objectives, issues_you_face, solutions_that_define_success, pricing, and executive_summary must be polished client-facing prose strings. "
            + (ENGINE_PRICING_WRITER_RULE if engine_facts else (
                "pricing_model must be the exact structured JSON object produced by the Pricing Model Expert. "
                "The pricing field will be deterministically rendered from pricing_model after generation, so keep it brief if needed. "
                "If target_budget is present, pricing_model must use that budget and scope must fit it. "))
            + "If adversarial constraints are present, apply them faithfully as controlling facts in pricing and scope. "
            "Explicit In Scope, required, critical, must include, or most important items are protected scope. Do not put protected scope in scope_limitations or pricing_model.deferred_items unless the user explicitly removes it. "
            "If budget pressure exists, reduce optional/stretch work, integrations, implementation depth, or polish before removing protected scope. "
            "Do not mention discarded, overridden, internal, prior, default, legacy, or conflicting estimates in client-facing fields. "
            "Do not say phrases like 'current pricing record', 'existing estimate', 'should not be sent', 'conflicts with', or 'original estimate'. "
            "Do not add constraints that are not in the provided context. "
            "The executive_summary is the hype section, not another dry scope recap. It must: "
            "open by gratefully thanking the client contact by name when available; "
            "reassure the client that Hoyack is the right choice for this project; "
            "make the benefits of the proposed scope feel exciting, concrete, and valuable; "
            "define the scope in confident business language; "
            "and close with a true call to action telling the client exactly what to do next to start. "
            "After the call to action, the executive_summary must end with this exact signature block:\n"
            f"{EXECUTIVE_SIGNATURE_BLOCK}\n"
            "Keep the excitement credible and grounded in the provided facts. "
            "Write the client-facing sections as full proposal pages, not short section summaries.\n\n"
            f"{context}"
        ),
        expected_output="Valid JSON matching the requested keys.",
        agent=proposal_writer,
        # With engine facts the engine prices the work, so the pricing sizing task never runs (WS3c).
        context=[estimate_task] if engine_facts else [estimate_task, pricing_task],
    )
    agents = [adversarial_estimator, proposal_writer] if engine_facts else [adversarial_estimator, pricing_model_expert, proposal_writer]
    tasks = [estimate_task, writer_task] if engine_facts else [estimate_task, pricing_task, writer_task]
    crew = Crew(
        agents=agents,
        tasks=tasks,
        process=Process.sequential,
        verbose=False,
    )
    _log_generation_event(
        "crewai_writer.kickoff.start",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        task_count=len(tasks),
        agent_count=len(agents),
        elapsed_ms=_elapsed_ms(started),
    )
    stage_started = time.perf_counter()
    result = crew.kickoff()
    _log_generation_event(
        "crewai_writer.kickoff.completed",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        elapsed_ms=_elapsed_ms(stage_started),
        total_elapsed_ms=_elapsed_ms(started),
    )
    raw = getattr(result, "raw", None) or str(result)
    _log_generation_event(
        "crewai_writer.parse.start",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        raw_chars=len(raw),
    )
    return ProposalDraft.model_validate_json(_extract_json(raw))


def _run_crewai_pricing_modeler(
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    current: ProposalDraft,
    request: ProposalWriterRequest,
) -> PricingCostModel:
    llm_config = _resolve_llm_config(request)
    _prepare_hermes(llm_config)
    os.environ.setdefault("XDG_DATA_HOME", str((Path.cwd() / ".crewai-data").resolve()))
    os.environ.setdefault("CREWAI_STORAGE_DIR", "proposer")

    from crewai import Agent, Crew, LLM, Process, Task

    llm = _build_crewai_llm(LLM, llm_config)
    context = _proposal_context(proposal, client, qa_records, pricing, request)
    current_context = f"""
Current proposal draft:
Overview: {current.overview_objectives}
Issues: {current.issues_you_face}
Solution: {current.solutions_that_define_success}
Scope limitations: {json.dumps(current.scope_limitations)}
Existing pricing text: {current.pricing}
Existing structured pricing model: {current.pricing_model.model_dump_json() if current.pricing_model else "{}"}
"""

    pricing_model_expert = Agent(
        role="Pricing Model Expert",
        goal="Regenerate only the proposal pricing model quickly and defensibly.",
        backstory=(
            "You are a delivery pricing expert. You convert proposal scope into client-facing milestones, "
            "internal task estimates, weekly burn, and budget-fit rationale."
        ),
        llm=llm,
        verbose=False,
        max_retry_limit=0,  # one attempt per task: a re-run would start another gateway run
    )
    pricing_task = Task(
        description=(
            "Create a structured pricing cost model as JSON only. No markdown fences. "
            "The JSON must have exactly these keys: billing_rate, recommended_weekly_hours, weekly_burn, "
            "timeline_weeks, total_hours, total_budget, milestones, deferred_items, constraint_rationale. "
            "milestones must be an array of 2-5 objects with keys: milestone, scope, tasks, hours, estimate, notes. "
            "tasks must be high-level internal task objects with keys: task, hours, notes. "
            "Use the client billing_rate from context as the blended billing rate. If absent, use 125. "
            "Use the selected pricing method from context. For t_and_m, estimate hours and multiply by the blended billing rate. "
            "Default recommended_weekly_hours to 15 unless constraints set a different delivery pace. "
            "If budget constraints are lower than the estimated work, shrink optional/stretch work and implementation depth before placing lower-priority work in deferred_items. "
            "Do not defer explicit In Scope, required, critical, must include, or most important items unless the user explicitly removes them. "
            "Do not expose internal conflicts, discarded estimates, or old pricing assumptions.\n\n"
            "When the context includes a selected campaign, create granular milestones that follow the campaign's workflow hour assumptions and default pricing table "
            "rather than a single lump milestone. Apply the campaign's hour-per-unit assumptions where applicable.\n\n"
            f"{context}\n\n{current_context}"
        ),
        expected_output="Valid JSON matching the structured pricing cost model schema.",
        agent=pricing_model_expert,
    )
    crew = Crew(
        agents=[pricing_model_expert],
        tasks=[pricing_task],
        process=Process.sequential,
        verbose=False,
    )
    result = crew.kickoff()
    raw = getattr(result, "raw", None) or str(result)
    return PricingCostModel.model_validate_json(_extract_json(raw))


def context_excerpt(value, limit: int | None):
    """value cut to its first `limit` characters with a "[truncated N chars]" marker.

    None (or a short value, or a non-string) is returned unchanged."""
    if limit is None or not isinstance(value, str) or len(value) <= limit:
        return value
    return value[:limit] + f" [truncated {len(value) - limit} chars]"


def _excerpt_json(model, fields: set[str], limit: int, exclude: set[str] | None = None) -> str:
    data = model.model_dump(mode="json", exclude=exclude)
    for name in fields:
        data[name] = context_excerpt(data.get(name), limit)
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _proposal_context(
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
    planning_block: str | None = None,
    excerpt_chars: int | None = None,
    engine_facts: str | None = None,
) -> str:
    """The writer's context. excerpt_chars (the master revision only) cuts the long free text
    (proposal notes, the client's known context, Q&A answers) to bounded excerpts; campaign
    scope, constraints, budget, pricing method and rate and the writing rules stay whole."""
    qa = "\n".join(
        f"- {record.question}: {context_excerpt(record.answer, excerpt_chars)}"
        for record in qa_records
    )
    proposal_exclude = {"proposal_template", "bid_context_json", "gov_attach_msa", "msa_fields_json", "support_annual_percent", "payment_terms_json", "experience_json", "engine_offer_json", "include_charts", "include_visuals"}
    if excerpt_chars is None:
        client_text = client.model_dump_json(exclude={"legal_name", "entity_type", "formation_jurisdiction"} | CLIENT_INTERNAL_FIELDS) if client else "{}"
        proposal_text = proposal.model_dump_json(exclude=proposal_exclude)
    else:
        client_text = (
            _excerpt_json(client, {"known_context"}, excerpt_chars, set(CLIENT_INTERNAL_FIELDS)) if client else "{}"
        )
        proposal_text = _excerpt_json(proposal, {"notes"}, excerpt_chars, proposal_exclude)
    pricing_text = pricing.model_dump_json() if pricing else "{}"
    billing_rate = _effective_billing_rate(client, request, proposal)
    campaigns = _proposal_campaigns(proposal)
    campaign_text = _campaign_context_block(campaigns)
    pricing_method = request.pricing_method or proposal.pricing_method or _campaign_pricing_method(campaigns)
    # A planning request is one path: the Hoyack rules carry it even when the
    # proposal's campaign names another variant (Thunderstaff).
    variant = variant_registry.get_variant(None) if _is_planning_request(request) else variant_registry.variant_for_campaigns(campaigns)
    agent_settings = _active_agent_settings(variant.agent_key)
    prompt_settings = {k: v for k, v in agent_settings.items() if k not in PROMPT_EXCLUDED_SETTINGS}
    writing_rules = variant.render_writing_rules(
        _payment_terms_for_request(request),
        EXECUTIVE_SIGNATURE_BLOCK,
    )
    research_mode = (request.research_mode or ("plan" if request.allow_research_plan else "off")).lower().strip()
    from app.services import company_profile, experience as experience_service

    standard_path = not _is_planning_request(request) and variant.key != THUNDERSTAFF_VARIANT_KEY
    experience_block = "\n\n" + experience_service.prompt_block(company_profile.load(), proposal.experience) if standard_path else ""
    planning_suffix = ""
    planning_rules = ""
    if _is_planning_request(request):
        pricing_method = "fixed_price"
        planning_suffix = (
            f"\nEngagement kind: planning ({request.engagement_kind}). You are scoping a fixed-price planning engagement. "
            "Emit planning_scope counts; do not emit any dollar figure, hour total, phase duration or implementation price."
            + (f"\n{planning_block.strip()}" if planning_block else "")
        )
        planning_rules = PLANNING_RULES_BLOCK
    context = f"""
Client: {client_text}
Proposal: {proposal_text}
Campaigns:
{campaign_text}
Active proposal writer agent settings:
{json.dumps(prompt_settings, indent=2)}
Internal fallback pricing object: {pricing_text}
Client blended billing rate: ${billing_rate:,.2f}/hour
Selected pricing method: {pricing_method}{planning_suffix}
Research mode: {research_mode}
Default delivery pace: {float(agent_settings.get("default_weekly_hours", DEFAULT_WEEKLY_HOURS)):g} hours/week unless constraints specify otherwise.
Target client budget: {request.target_budget if request.target_budget is not None else "not provided"}
Adversarial constraints:
{request.adversarial_constraints or "none provided"}

Discovery record:
{qa}

{writing_rules}{planning_rules}{experience_block}
"""
    return context + (f"\n{engine_facts.strip()}\n" if engine_facts else "")


def _fallback_draft(
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
    client: Client | None = None,
) -> ProposalDraft:
    budget = request.target_budget or (pricing.total_project_budget if pricing else 0)
    budget_text = f"${budget:,.0f}" if budget else "the approved first-phase budget"
    constraints_note = request.adversarial_constraints.strip() if request.adversarial_constraints else ""
    billing_rate = pricing.hourly_rate if pricing else _effective_billing_rate(client, request)
    cost_model = _fallback_cost_model(budget, billing_rate)
    return ProposalDraft(
        overview_objectives=_answer(qa_records, "what_need_to_accomplish")
        or "The first phase should define a practical path around the client's current workflow.",
        issues_you_face=_answer(qa_records, "what_is_your_pain")
        or "The current process creates manual work, repeated entry, and unclear handoffs.",
        solutions_that_define_success=_answer(qa_records, "how_will_this_solve")
        or "The solution should improve the first workflow step without replacing the entire operating process.",
        scope_limitations=[
            f"Keep Phase 1 constrained to work that fits within {budget_text}.",
            "Treat this as planning, workflow design, data review, and a small proof-of-concept unless a larger budget is approved.",
            "Do not include production integrations, data migration, reporting, or downstream automation unless explicitly approved for this phase.",
        ],
        pricing=(
            "| Milestone | Scope | Hours | Estimate | Notes |\n"
            "| --- | --- | ---: | ---: | --- |\n"
            f"| Phase 1 kickoff and workflow mapping | Confirm the first workflow, required inputs, review points, and boundaries. | {cost_model.milestones[0].hours:g} | {budget_text} | Keep the first step constrained and reviewable. |\n\n"
            f"{_payment_terms_for_request(request)}\n\n"
            "Additional work should be approved in writing before Hoyack expands beyond the agreed first-phase scope."
        ),
        executive_summary=(
            "Thank you for the opportunity to provide this proposal. The practical first step is to confirm the target "
            "workflow, define the first approved delivery increment, and prove value against clear acceptance criteria "
            "before expanding into additional systems or downstream automation."
        ),
        adversarial_estimate_notes=[
            "The current scope should be challenged against the available pricing, time, and cash-flow constraints.",
            constraints_note or "No external adversarial constraints were provided.",
            "The proposal must explicitly defer downstream systems, reporting, data migration, and unapproved integrations.",
        ],
        research_plan=[
            "Validate the source materials, target workflow, system access requirements, and stakeholder review process.",
            "Review representative examples of the inputs and outputs the first delivery increment must support.",
            "Identify integration, data quality, security, and acceptance risks before promising downstream automation.",
        ],
        pricing_model=cost_model,
    )


def _fallback_cost_model(budget: float, billing_rate: float) -> PricingCostModel:
    rate = billing_rate or DEFAULT_BILLING_RATE
    total_hours = round((budget / rate), 2) if budget else DEFAULT_WEEKLY_HOURS
    total_budget = round(budget or (total_hours * rate), 2)
    weekly_burn = round(DEFAULT_WEEKLY_HOURS * rate, 2)
    timeline_weeks = max(1, math.ceil(total_hours / DEFAULT_WEEKLY_HOURS))
    return PricingCostModel(
        billing_rate=rate,
        recommended_weekly_hours=DEFAULT_WEEKLY_HOURS,
        weekly_burn=weekly_burn,
        timeline_weeks=timeline_weeks,
        total_hours=total_hours,
        total_budget=total_budget,
        milestones=[
            {
                "milestone": "Phase 1 kickoff and workflow mapping",
                "scope": "Confirm the first workflow, required inputs, review points, and boundaries.",
                "tasks": [
                    {"task": "Review source materials", "hours": round(total_hours * 0.35, 2), "notes": "Internal estimate."},
                    {"task": "Map workflow and handoffs", "hours": round(total_hours * 0.45, 2), "notes": "Internal estimate."},
                    {"task": "Define next approval point", "hours": round(total_hours * 0.20, 2), "notes": "Internal estimate."},
                ],
                "hours": total_hours,
                "estimate": total_budget,
                "notes": "Keep the first step constrained and reviewable.",
            }
        ],
        deferred_items=["Broader automation is separately scoped."],
        constraint_rationale="Fallback cost model uses the approved first-phase budget and blended billing rate.",
    )


INTERNAL_ONLY_PATTERNS = [
    r"(?i)\b(current|existing|original|prior)\s+(pricing\s+)?record\b[^.]*\.",
    r"(?i)\b(current|existing|original|prior)\s+(estimate|pricing|budget)\b[^.]*\b(conflict|conflicts|overridden|discarded|should not be sent)\b[^.]*\.",
    # Only strips Hoyack's internal sprint-window phrasing. It must NOT fire on a genuine
    # 100-hour phase or allocation, which is ordinary client-facing scope.
    r"(?i)\b100[- ]hours?\b[^.]*\b(?:sprints?|windows?|blocks?|internal|internally|default)\b[^.]*\.",
    r"(?i)\$12,500[^.]*\b(conflict|should not be sent|record|overridden)\b[^.]*\.",
]


def _sanitize_client_facing_draft(draft: ProposalDraft) -> ProposalDraft:
    """Remove internal-estimate language if the model leaks it into client fields."""
    data = draft.model_dump()
    for field in ["overview_objectives", "issues_you_face", "solutions_that_define_success", "pricing", "executive_summary"]:
        data[field] = _remove_internal_language(str(data[field]))
    data["scope_limitations"] = [_remove_internal_language(item) for item in data["scope_limitations"]]
    data["research_plan"] = [_remove_internal_language(item) for item in data["research_plan"]]
    return ProposalDraft.model_validate(data)


def _strengthen_executive_summary(draft: ProposalDraft, client: Client | None) -> ProposalDraft:
    """Ensure the summary sells the work and ends with a real next step."""
    data = draft.model_dump()
    summary = str(data["executive_summary"]).strip()
    contact = _contact_first_name(client)
    company = client.company_name if client and client.company_name else "your team"

    if not re.search(r"(?i)\b(thank|appreciate|grateful)\b", summary[:450]):
        summary = (
            f"{contact}, thank you for the opportunity to put this proposal together for {company}. "
            "We appreciate the chance to help turn the workflow you described into a practical first automation win.\n\n"
            f"{summary}"
        )

    if not re.search(r"(?i)\b(right|best|strong)\s+(choice|fit|partner)\b|\bHoyack is\b", summary):
        summary += (
            "\n\nHoyack is the right partner for this project because the approach is grounded in the way the work actually happens: "
            "start with the real workflow, protect the human review points, build the smallest useful automation first, and expand only when the results justify it."
        )

    if not re.search(r"(?i)\b(next step|move forward|approve|authorize|kickoff|working session)\b", summary[-700:]):
        summary += (
            "\n\nThe next step is straightforward: approve this proposal, confirm the first working session, and send the source materials we should review first. "
            "Once that is done, Hoyack can begin the mapping work and move the project from concept into execution."
        )

    summary = _ensure_executive_signature(summary)
    data["executive_summary"] = summary
    return ProposalDraft.model_validate(data)


def _finalize_client_facing_draft(draft: ProposalDraft, client: Client | None, request: ProposalWriterRequest | None = None) -> ProposalDraft:
    data = _strengthen_executive_summary(draft, client).model_dump()
    pricing_model = _normalize_pricing_model(draft.pricing_model, _client_billing_rate(client))
    payment_terms = _payment_terms_for_request(request)
    if pricing_model:
        data["pricing_model"] = pricing_model.model_dump()
        data["pricing"] = _render_pricing_model_markdown(pricing_model, payment_terms)
    else:
        data["pricing"] = _ensure_pricing_payment_terms(str(data["pricing"]).strip(), payment_terms)
    return ProposalDraft.model_validate(data)


def _normalize_pricing_model(cost_model: PricingCostModel | None, fallback_rate: float) -> PricingCostModel | None:
    if cost_model is None or not cost_model.milestones:
        return None
    rate = cost_model.billing_rate or fallback_rate or DEFAULT_BILLING_RATE
    weekly_hours = cost_model.recommended_weekly_hours or DEFAULT_WEEKLY_HOURS
    milestones = []
    for milestone in cost_model.milestones:
        hours = round(milestone.hours or sum(task.hours for task in milestone.tasks), 2)
        estimate = round(hours * rate, 2)
        tasks = []
        task_total = sum(task.hours for task in milestone.tasks)
        for task in milestone.tasks:
            task_hours = round(task.hours, 2)
            tasks.append({"task": task.task, "hours": task_hours, "notes": task.notes})
        if tasks and task_total and abs(task_total - hours) > 0.25:
            tasks.append({"task": "Milestone estimate adjustment", "hours": round(hours - task_total, 2), "notes": "Balances task estimate to milestone total."})
        milestones.append(
            {
                "milestone": milestone.milestone,
                "scope": milestone.scope,
                "tasks": tasks,
                "hours": hours,
                "estimate": estimate,
                "notes": milestone.notes,
            }
        )
    total_hours = round(sum(item["hours"] for item in milestones), 2)
    total_budget = round(sum(item["estimate"] for item in milestones), 2)
    timeline_weeks = max(1, math.ceil(total_hours / weekly_hours)) if weekly_hours else 1
    return PricingCostModel(
        billing_rate=rate,
        recommended_weekly_hours=weekly_hours,
        weekly_burn=round(rate * weekly_hours, 2),
        timeline_weeks=timeline_weeks,
        total_hours=total_hours,
        total_budget=total_budget,
        milestones=milestones,
        deferred_items=cost_model.deferred_items,
        constraint_rationale=cost_model.constraint_rationale,
    )


def _render_pricing_model_markdown(cost_model: PricingCostModel, payment_terms: str = PRICING_PAYMENT_TERMS) -> str:
    lines = [
        "| Milestone | Scope | Hours | Estimate | Notes |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for milestone in cost_model.milestones:
        lines.append(
            "| "
            f"{_table_cell(milestone.milestone)} | "
            f"{_table_cell(milestone.scope)} | "
            f"{milestone.hours:g} | "
            f"${milestone.estimate:,.0f} | "
            f"{_table_cell(milestone.notes or '')} |"
        )
    lines.extend(
        [
            "",
            "| Pricing Summary | Amount |",
            "| --- | ---: |",
            f"| Blended billing rate | ${cost_model.billing_rate:,.0f}/hr |",
            f"| Total estimated hours | {cost_model.total_hours:g} |",
            f"| Total estimated budget | ${cost_model.total_budget:,.0f} |",
            f"| Recommended weekly burn | {cost_model.recommended_weekly_hours:g} hrs/week (${cost_model.weekly_burn:,.0f}/week) |",
            f"| Estimated timeline | {cost_model.timeline_weeks} weeks |",
            "",
            payment_terms,
            "",
            "Additional work should be approved in writing before Hoyack expands beyond the agreed scope.",
        ]
    )
    return "\n".join(lines)


def _table_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _structured_payment_terms(terms: PaymentTerms) -> str:
    advance = int(terms.advance_percent) if float(terms.advance_percent).is_integer() else terms.advance_percent
    review = f" The client has {terms.review_days} business days to review each delivery." if terms.review_days else ""
    deposit = f"Hoyack will invoice {advance}% of the approved project budget up front as a project deposit. " if advance else ""
    if terms.type == "upwork_escrow":
        return _escrow_text(advance, "Upwork escrow") + review
    if terms.type == "deposit_monthly":
        due = f" Invoices are due within {terms.net_days} days." if terms.net_days else ""
        return f"Payment terms: {deposit}After kickoff, Hoyack will invoice monthly based on time accrued.{due}" + review
    days = terms.net_days or 30
    if terms.type == "substantial_completion":
        return f"Payment terms: {deposit}Hoyack will invoice upon substantial completion, with payment due {days} days after substantial completion." + review
    return f"Payment terms: {deposit}Hoyack will invoice on acceptance of each milestone, with payment due {days} days after invoice." + review


def _payment_terms_for_request(request: ProposalWriterRequest | None) -> str:
    if request is not None and request.payment_terms is not None:
        return _structured_payment_terms(request.payment_terms)
    if request is None or not request.adversarial_constraints:
        return PRICING_PAYMENT_TERMS
    constraints = request.adversarial_constraints.lower()
    if re.search(r"\bescrow\b", constraints):
        return _escrow_payment_terms(constraints)
    no_deposit = bool(re.search(r"\b(no|without)\s+(project\s+)?deposit\b", constraints))
    substantial_completion = "substantial completion" in constraints
    days_match = re.search(r"\bnet\s*(\d{1,3})\b", constraints) or re.search(r"\b(?:due|payment due|terms?)\D{0,20}(\d{1,3})\s*days?\b", constraints)
    due_days = int(days_match.group(1)) if days_match else None

    if no_deposit and substantial_completion and due_days:
        return (
            "Payment terms: Hoyack will not invoice a project deposit for this engagement. "
            f"Hoyack will invoice upon substantial completion, with payment due {due_days} days after substantial completion."
        )
    if substantial_completion and due_days:
        return f"Payment terms: Hoyack will invoice upon substantial completion, with payment due {due_days} days after substantial completion."
    if no_deposit:
        return "Payment terms: Hoyack will not invoice a project deposit for this engagement. Remaining payment timing will follow the approved proposal terms."
    return PRICING_PAYMENT_TERMS


def _escrow_payment_terms(constraints: str) -> str:
    """Per-milestone advance plus escrow, read from constraints that mention escrow."""
    advance_match = re.search(r"(\d{1,3})\s*%\s*(?:of\s+[^.;%]{0,30})?(?:project\s+)?(?:deposit|advance|up\s*front|upfront|released|cleared)", constraints) or re.search(
        r"(?:deposit|advance)\D{0,20}(\d{1,3})\s*%", constraints
    )
    escrow_match = re.search(r"(\d{1,3})\s*%[^.;%]{0,60}\bescrow\b", constraints)
    if re.search(r"\b(no|without)\s+(project\s+)?(deposit|advance)\b", constraints):
        advance = 0
    elif advance_match:
        advance = int(advance_match.group(1))
    elif escrow_match:
        advance = 100 - int(escrow_match.group(1))
    else:
        advance = 0
    advance = max(0, min(advance, 100))
    holder = "Upwork escrow" if "upwork" in constraints else "escrow"
    text = _escrow_text(advance, holder)
    review = re.search(r"(\d{1,2})\s*business\s*days?", constraints)
    if review:
        text += f" The client has {review.group(1)} business days to review each delivery."
    return text


def _escrow_text(advance, holder: str) -> str:
    if advance and holder == "Upwork escrow":
        text = (
            f"Payment terms: For each milestone, {advance}% of the milestone price is paid through Upwork as an advance, "
            "released and cleared before substantive work on that milestone begins. The remaining "
            f"{100 - advance}% is funded in Upwork escrow before the milestone starts and released on acceptance."
        )
    elif advance:
        text = (
            f"Payment terms: Hoyack will invoice {advance}% of each milestone price as an advance, payable and cleared "
            f"before substantive work on that milestone begins. The remaining {100 - advance}% is funded in {holder} "
            "before the milestone starts and released on acceptance."
        )
    else:
        text = f"Payment terms: 100% of each milestone price is funded in {holder} before the milestone starts and released on acceptance."
    return text


def _ensure_pricing_payment_terms(pricing: str, payment_terms: str = PRICING_PAYMENT_TERMS) -> str:
    without_duplicate_terms = re.sub(
        r"(?is)\n*\s*Payment terms:.*?(?=\n\n|$)",
        "",
        pricing,
    ).strip()
    return f"{without_duplicate_terms}\n\n{payment_terms}"


EXECUTIVE_SIGNATURE_RE = re.compile(r"(?is)(warm regards,?\s*)?[-\s]*Brandon Cross.*?(https?://calendly\.com/hoyack|$)")


def _strip_executive_signature(summary: str) -> str:
    """Remove a trailing executive signature block; the text is returned unchanged when none is present."""
    tail = summary[-900:]
    match = EXECUTIVE_SIGNATURE_RE.search(tail)
    if match:
        summary = (summary[: len(summary) - len(tail)] + tail[: match.start()]).strip()
    return summary


def _has_executive_signature(summary: str) -> bool:
    return bool(EXECUTIVE_SIGNATURE_RE.search(summary[-900:]))


def _ensure_executive_signature(summary: str) -> str:
    return f"{_strip_executive_signature(summary)}\n\n{EXECUTIVE_SIGNATURE_BLOCK}"


def _with_executive_signature(draft: ProposalDraft) -> ProposalDraft:
    data = draft.model_dump()
    data["executive_summary"] = _ensure_executive_signature(str(data["executive_summary"]).strip())
    return ProposalDraft.model_validate(data)


def _contact_first_name(client: Client | None) -> str:
    if client and client.contact_name:
        return client.contact_name.split()[0].strip(",")
    if client and client.company_name:
        return client.company_name
    return "Client"


def _client_billing_rate(client: Client | None) -> float:
    return float(client.billing_rate) if client and client.billing_rate else DEFAULT_BILLING_RATE


def _active_agent_settings(agent_key: str) -> dict:
    from app.core.db import engine

    with Session(engine) as db:
        config = db.exec(
            select(AgentConfig)
            .where(AgentConfig.agent_key == agent_key, AgentConfig.is_active == True)  # noqa: E712
            .order_by(AgentConfig.updated_at.desc())
        ).first()
        if not config:
            return {}
        try:
            parsed = json.loads(config.settings_json or "{}")
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}


def _effective_billing_rate(client: Client | None, request: ProposalWriterRequest, proposal: Proposal | None = None) -> float:
    if request.billing_rate_override:
        return float(request.billing_rate_override)
    if proposal and proposal.billing_rate_override:
        return float(proposal.billing_rate_override)
    return _client_billing_rate(client)


def _proposal_campaigns(proposal: Proposal) -> list[Campaign]:
    try:
        ids = json.loads(proposal.campaign_ids_json or "[]")
    except json.JSONDecodeError:
        ids = []
    if not ids:
        return []
    session = object_session(proposal)
    if session is None:
        return []
    campaigns: list[Campaign] = []
    for campaign_id in ids:
        campaign = session.get(Campaign, campaign_id)
        if campaign:
            campaigns.append(campaign)
    return campaigns


def _campaign_pricing_method(campaigns: list[Campaign]) -> str:
    return campaigns[0].default_pricing_method if campaigns else "auto"


def _loads_list(raw: str | None) -> list:
    try:
        value = json.loads(raw or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _loads_dict(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def _campaign_context_block(campaigns: list[Campaign]) -> str:
    """Render selected campaigns as readable, labeled guidance for the LLM (not raw JSON)."""
    if not campaigns:
        return "No campaign selected for this proposal."
    blocks: list[str] = []
    for campaign in campaigns:
        lines = [f"### Campaign: {campaign.name}"]
        if campaign.description:
            lines.append(f"Description: {campaign.description}")
        if campaign.philosophy:
            lines.append(f"Philosophy: {campaign.philosophy}")
        if campaign.voice_and_tone:
            lines.append(f"Voice & tone (apply to the writing): {campaign.voice_and_tone}")
        if campaign.target_client_profile:
            lines.append(f"Target client profile: {campaign.target_client_profile}")

        win_themes = _loads_list(campaign.win_themes_json)
        if win_themes:
            lines.append("Win themes to emphasize:")
            lines.extend(f"- {theme}" for theme in win_themes)

        tools = _loads_list(campaign.tools_json)
        if tools:
            lines.append(f"Tools / stack: {', '.join(str(tool) for tool in tools)}")

        workflow = _loads_dict(campaign.workflow_schema_json)
        if workflow:
            lines.append("Workflow hour assumptions:")
            lines.extend(f"- {key}: {value}" for key, value in workflow.items())

        pricing_schema = _loads_dict(campaign.pricing_schema_json)
        if pricing_schema:
            lines.append("Pricing schema:")
            lines.extend(f"- {key}: {value}" for key, value in pricing_schema.items())

        pricing_table = _loads_list(campaign.default_pricing_table_json)
        if pricing_table:
            lines.append("Default pricing table (starting point — adapt to scope and constraints):")
            lines.append("| Milestone | Scope | Hours | Estimate | Notes |")
            lines.append("| --- | --- | --- | --- | --- |")
            for row in pricing_table:
                if not isinstance(row, dict):
                    continue
                lines.append(
                    f"| {row.get('milestone', '')} | {row.get('scope', '')} | "
                    f"{row.get('hours', '')} | {row.get('estimate', '')} | {row.get('notes', '')} |"
                )

        deliverables = _loads_list(campaign.default_deliverables_json)
        if deliverables:
            lines.append("Default deliverables (default into scope unless discovery overrides):")
            lines.extend(f"- {item}" for item in deliverables)

        exclusions = _loads_list(campaign.default_exclusions_json)
        if exclusions:
            lines.append("Default exclusions:")
            lines.extend(f"- {item}" for item in exclusions)

        lines.append(
            f"Default pricing method: {campaign.default_pricing_method}; "
            f"default billing rate: ${campaign.default_billing_rate:,.2f}/hour."
        )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _remove_internal_language(value: str) -> str:
    cleaned = value
    for pattern in INTERNAL_ONLY_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _answer(records: list[QARecord], key: str) -> str | None:
    record = next((item for item in records if item.question_key == key), None)
    return record.answer if record else None


class WriterOutputError(ValueError):
    """The writer model's answer held no JSON object: a failed model call (the write routes answer 502), not a missing record."""


def _extract_json(raw: str) -> str:
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise WriterOutputError("CrewAI proposal writer did not return JSON.")
    return raw[start : end + 1]
