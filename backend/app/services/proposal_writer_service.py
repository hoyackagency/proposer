import json
import logging
import math
import os
import re
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from app.core.config import configure_llm_provider_env, get_llm_api_key, get_openai_api_key, get_settings
from app.models import AgentConfig, AgentRun, Campaign, Client, PricingModel, Proposal, QARecord
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft, ProposalDraftUpdate, ProposalSectionRegenerateRequest, ProposalWriterRequest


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
DEFAULT_WEEKLY_HOURS = 15

DEFAULT_LLM_PROVIDER = "openai"
GENERATION_LOG_PATH = Path("logs") / "proposal_writer.jsonl"
LOGGER = logging.getLogger("app.proposal_writer")
LITELLM_PROVIDER_PREFIX = {
    "openai": "openai",
    "anthropic": "anthropic",
    "deepseek": "deepseek",
    "grok": "xai",
    "xai": "xai",
    "perplexity": "perplexity",
    "ollama": "ollama",
}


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
    llm_config: dict[str, str | bool] | None = None
    run = _create_running_writer_run(session, proposal, client, qa_records, pricing, request)
    _log_generation_event(
        "proposal_writer.start",
        run=run,
        proposal=proposal,
        client=client,
        request=request,
        qa_count=len(qa_records),
        latest_pricing_id=str(pricing.id) if pricing else None,
    )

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
            llm_model=llm_config["model_name"],
            model_string=llm_config["model_string"],
            reasoning_effort=llm_config["reasoning_effort"],
        )
        stage_started = time.perf_counter()
        raw_draft = _run_crewai_writer(proposal, client, qa_records, pricing, request, run_id=run.id)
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
        )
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
        model_used = str(llm_config["model_string"])
    except Exception as exc:
        _log_generation_event(
            "proposal_writer.error",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(started),
            error_type=type(exc).__name__,
            error_message=str(exc),
            traceback=traceback.format_exc(limit=8),
        )
        if request.force_llm:
            run.status = "failed"
            run.error_message = f"{type(exc).__name__}: {exc}"
            run.completed_at = datetime.now(timezone.utc)
            session.add(run)
            session.commit()
            session.refresh(run)
            raise
        stage_started = time.perf_counter()
        draft = _finalize_client_facing_draft(_fallback_draft(qa_records, pricing, request, client), client)
        _log_generation_event(
            "proposal_writer.fallback_completed",
            run=run,
            proposal=proposal,
            client=client,
            request=request,
            elapsed_ms=_elapsed_ms(stage_started),
        )
        status = "fallback"
        error_message = str(exc)
        model_used = "deterministic-fallback"

    stage_started = time.perf_counter()
    cost_model_record = _save_ai_cost_model(session, proposal_id, draft.pricing_model)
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
    run = AgentRun(
        proposal_id=proposal.id,
        agent_name="proposal_writer",
        input_json=json.dumps(
            {
                "status": "running",
                "proposal_title": proposal.title,
                "client_id": str(client.id) if client else None,
                "client_company": client.company_name if client else None,
                "qa_record_count": len(qa_records),
                "latest_pricing_id": str(pricing.id) if pricing else None,
                "target_budget": request.target_budget,
                "adversarial_constraints_chars": len(request.adversarial_constraints or ""),
                "allow_research_plan": request.allow_research_plan,
                "force_llm": request.force_llm,
                "llm_provider": request.llm_provider,
                "llm_model": request.llm_model,
                "reasoning_effort": request.reasoning_effort,
                "pricing_method": request.pricing_method,
                "billing_rate_override": request.billing_rate_override,
            }
        ),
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
    llm_config: dict[str, str | bool] | None,
    status: str,
) -> dict:
    return {
        "target_budget": request.target_budget,
        "adversarial_constraints": request.adversarial_constraints,
        "allow_research_plan": request.allow_research_plan,
        "proposal_title": proposal.title,
        "pricing_model_id": str(cost_model_record.id) if cost_model_record else None,
        "llm_provider": llm_config["provider"] if llm_config and status == "completed" else request.llm_provider,
        "llm_model": llm_config["model_name"] if llm_config and status == "completed" else request.llm_model,
        "reasoning_effort": llm_config["reasoning_effort"] if llm_config and status == "completed" else request.reasoning_effort,
        "pricing_method": request.pricing_method,
        "billing_rate_override": request.billing_rate_override,
    }


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _log_generation_event(event: str, **payload: object) -> None:
    record = _json_safe_log_record(event, payload)
    LOGGER.info("%s %s", event, json.dumps(record, sort_keys=True))
    try:
        GENERATION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with GENERATION_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except Exception:
        LOGGER.exception("failed to write proposal generation log")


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
            "force_llm": request.force_llm,
            "llm_provider": request.llm_provider,
            "llm_model": request.llm_model,
            "reasoning_effort": request.reasoning_effort,
            "pricing_method": request.pricing_method,
            "billing_rate_override": request.billing_rate_override,
        }
    for key, value in payload.items():
        if key == "traceback" and isinstance(value, str):
            record[key] = value[-6000:]
        elif isinstance(value, (str, int, float, bool)) or value is None:
            record[key] = value
        else:
            record[key] = str(value)
    return record


def latest_proposal_draft(session: Session, proposal_id: UUID) -> ProposalDraft | None:
    run = _latest_writer_run(session, proposal_id)
    if run is None:
        return None
    try:
        proposal = session.get(Proposal, proposal_id)
        client = session.get(Client, proposal.client_id) if proposal else None
        return _finalize_client_facing_draft(ProposalDraft.model_validate_json(run.output_json), client)
    except ValidationError:
        return None


def update_latest_proposal_draft(
    session: Session,
    proposal_id: UUID,
    update: ProposalDraftUpdate,
) -> AgentRun:
    if session.get(Proposal, proposal_id) is None:
        raise ValueError("Proposal not found")
    latest_run = _latest_writer_run(session, proposal_id)
    if latest_run is None:
        raise ValueError("Proposal writer run not found")
    draft = ProposalDraft.model_validate_json(latest_run.output_json)
    data = draft.model_dump()
    update_data = update.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        if key in EDITABLE_DRAFT_FIELDS and value is not None:
            data[key] = value
    updated = ProposalDraft.model_validate(data)
    return _save_draft_run(
        session,
        proposal_id,
        updated,
        input_json={"edited_from_run_id": str(latest_run.id), "edit_fields": list(update_data.keys())},
        status="edited",
        model_used=latest_run.model_used,
    )


def regenerate_proposal_section(
    session: Session,
    proposal_id: UUID,
    request: ProposalSectionRegenerateRequest,
) -> AgentRun:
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
    if section_key == "pricing":
        return _regenerate_pricing_section(session, proposal_id, current, latest_run, writer_request, request.instruction)
    regenerated_run = run_proposal_writer(session, proposal_id, writer_request)
    regenerated = ProposalDraft.model_validate_json(regenerated_run.output_json)
    data = current.model_dump()
    data[section_key] = getattr(regenerated, section_key)
    merged = ProposalDraft.model_validate(data)
    return _save_draft_run(
        session,
        proposal_id,
        merged,
        input_json={
            "regenerated_from_run_id": str(latest_run.id),
            "source_regeneration_run_id": str(regenerated_run.id),
            "section_key": section_key,
            "instruction": request.instruction,
        },
        status="section-regenerated",
        model_used=regenerated_run.model_used,
    )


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
) -> AgentRun:
    run = AgentRun(
        proposal_id=proposal_id,
        agent_name="proposal_writer",
        input_json=json.dumps(input_json),
        output_json=draft.model_dump_json(),
        model_used=model_used,
        status=status,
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
    model_used = "deterministic-pricing-fallback"
    try:
        cost_model = _run_crewai_pricing_modeler(proposal, client, qa_records, pricing, current, writer_request)
        llm_config = _resolve_llm_config(writer_request)
        model_used = llm_config["model_string"]
    except Exception:
        target_budget = writer_request.target_budget or (pricing.total_project_budget if pricing else 0)
        cost_model = _fallback_cost_model(target_budget, _effective_billing_rate(client, writer_request, proposal))
    normalized = _normalize_pricing_model(cost_model, _effective_billing_rate(client, writer_request, proposal))
    data = current.model_dump()
    if normalized:
        data["pricing_model"] = normalized.model_dump()
        data["pricing"] = _render_pricing_model_markdown(normalized)
    merged = ProposalDraft.model_validate(data)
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
            "llm_provider": writer_request.llm_provider,
            "llm_model": writer_request.llm_model,
            "reasoning_effort": writer_request.reasoning_effort,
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


def _writer_request_from_run(run: AgentRun) -> ProposalWriterRequest:
    try:
        data = json.loads(run.input_json)
    except json.JSONDecodeError:
        data = {}
    return ProposalWriterRequest(
        target_budget=data.get("target_budget"),
        adversarial_constraints=data.get("adversarial_constraints"),
        allow_research_plan=bool(data.get("allow_research_plan", True)),
        force_llm=True,
        llm_provider=data.get("llm_provider"),
        llm_model=data.get("llm_model"),
        reasoning_effort=data.get("reasoning_effort"),
        pricing_method=data.get("pricing_method"),
        billing_rate_override=data.get("billing_rate_override"),
    )


def _resolve_llm_config(request: ProposalWriterRequest) -> dict[str, str | bool]:
    settings = get_settings()
    agent_settings = _active_agent_settings("proposal_writer")
    provider = (request.llm_provider or agent_settings.get("llm_provider") or DEFAULT_LLM_PROVIDER).lower().strip()
    model_name = (request.llm_model or agent_settings.get("llm_model") or settings.proposal_writer_model).strip()
    if provider not in LITELLM_PROVIDER_PREFIX:
        raise RuntimeError(f"Unsupported LLM provider for CrewAI: {provider}")

    prefix = LITELLM_PROVIDER_PREFIX[provider]
    model_string = model_name if "/" in model_name else f"{prefix}/{model_name}"
    supports_reasoning_effort = provider == "openai" and model_name.startswith("gpt-5")
    return {
        "provider": provider,
        "model_name": model_name,
        "model_string": model_string,
        "reasoning_effort": request.reasoning_effort or agent_settings.get("reasoning_effort") or settings.proposal_writer_reasoning_effort,
        "supports_reasoning_effort": supports_reasoning_effort,
    }


def _configure_crewai_provider_env(provider: str) -> None:
    if provider == "openai":
        api_key = get_openai_api_key()
        if not api_key:
            raise RuntimeError("OpenAI API key not found. Expected OPENAI_API_KEY or openai-api-key.")
        os.environ["OPENAI_API_KEY"] = api_key
        return

    if provider == "ollama":
        configure_llm_provider_env(provider)
        return

    if not get_llm_api_key(provider):
        raise RuntimeError(f"{provider} API key not found in .env.")
    configure_llm_provider_env(provider)


def _run_crewai_writer(
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
    run_id: UUID | None = None,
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
        model_string=llm_config["model_string"],
    )
    _configure_crewai_provider_env(llm_config["provider"])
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

    llm_kwargs = {
        "model": llm_config["model_string"],
    }
    if llm_config["supports_reasoning_effort"]:
        llm_kwargs["reasoning_effort"] = llm_config["reasoning_effort"]
    else:
        llm_kwargs["temperature"] = 0.2
    stage_started = time.perf_counter()
    llm = LLM(**llm_kwargs)
    context = _proposal_context(proposal, client, qa_records, pricing, request)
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
    )
    proposal_writer = Agent(
        role="Hoyack Proposal Writer",
        goal="Write a concise, founder-led Hoyack proposal using the approved scope and pricing constraint.",
        backstory=(
            "You write in Brandon Cross's direct style: practical, specific, business-outcome driven, and honest about uncertainty."
        ),
        llm=llm,
        verbose=False,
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
    )

    estimate_task = Task(
        description=(
            "Review the proposal context adversarially. Apply any adversarial constraints exactly as given. "
            "If the constraints include price, rate, time, cash-flow, scope, sequencing, or client expectation signals, "
            "use those as the controlling scope/pricing facts and define the smallest honest phase. "
            "Identify what must be excluded. Do not invent a budget that is not present in the proposal context. "
            "Do not invent phase durations, hour ranges, fixed caps, or dollar ranges that are not explicitly present in the context, except direct arithmetic from an explicit hourly rate and explicit hours. "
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
            "If a budget cap or expectation is lower than the full estimated scope, shrink scope to fit the cap by deferring lower-priority work. "
            "Record deferred work in deferred_items and keep the client-facing milestone scope aligned to the constrained budget. "
            "Use constraints fairly as controlling facts. Do not mention discarded, overridden, prior, or conflicting estimates. "
            "Do not invent unsupported features or downstream automation that the constraints do not support.\n\n"
            "For AI Automation / AI Harness campaign work, avoid one giant milestone. Break the work into granular milestones that reflect: "
            "base AI harness install/configuration, system connections at the campaign hours-per-system assumption, process workflow design per skill, "
            "skill creation per skill, and iteration turns when requested or implied. A single skill may remain one milestone, but system setup and integrations should not be hidden inside it.\n\n"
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
            "executive_summary, adversarial_estimate_notes, research_plan, pricing_model. "
            "scope_limitations, adversarial_estimate_notes, and research_plan must be arrays of strings. "
            "overview_objectives, issues_you_face, solutions_that_define_success, pricing, and executive_summary must be polished client-facing prose strings. "
            "pricing_model must be the exact structured JSON object produced by the Pricing Model Expert. "
            "The pricing field will be deterministically rendered from pricing_model after generation, so keep it brief if needed. "
            "If target_budget is present, pricing_model must use that budget and scope must fit it. "
            "If adversarial constraints are present, apply them faithfully as controlling facts in pricing and scope. "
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
        context=[estimate_task, pricing_task],
    )
    crew = Crew(
        agents=[adversarial_estimator, pricing_model_expert, proposal_writer],
        tasks=[estimate_task, pricing_task, writer_task],
        process=Process.sequential,
        verbose=False,
    )
    _log_generation_event(
        "crewai_writer.kickoff.start",
        proposal=proposal,
        client=client,
        request=request,
        agent_run_id=str(run_id) if run_id else None,
        task_count=3,
        agent_count=3,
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
    _configure_crewai_provider_env(llm_config["provider"])
    os.environ.setdefault("XDG_DATA_HOME", str((Path.cwd() / ".crewai-data").resolve()))
    os.environ.setdefault("CREWAI_STORAGE_DIR", "proposer")

    from crewai import Agent, Crew, LLM, Process, Task

    llm_kwargs = {"model": llm_config["model_string"]}
    if llm_config["supports_reasoning_effort"]:
        llm_kwargs["reasoning_effort"] = llm_config["reasoning_effort"]
    else:
        llm_kwargs["temperature"] = 0.2
    llm = LLM(**llm_kwargs)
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
            "If budget constraints are lower than the estimated work, shrink scope and place lower-priority work in deferred_items. "
            "Do not expose internal conflicts, discarded estimates, or old pricing assumptions.\n\n"
            "For AI Automation / AI Harness campaign work, create granular milestones for base harness setup, system connections, workflow design, skill creation, and iteration turns. "
            "Use campaign pricing assumptions where applicable: base harness setup hours per agent, system connection hours each, workflow design hours per skill, skill build hours each, and iteration hours each.\n\n"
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


def _proposal_context(
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
) -> str:
    qa = "\n".join(f"- {record.question}: {record.answer}" for record in qa_records)
    client_text = client.model_dump_json() if client else "{}"
    pricing_text = pricing.model_dump_json() if pricing else "{}"
    billing_rate = _effective_billing_rate(client, request, proposal)
    campaigns = _proposal_campaigns(proposal)
    campaign_text = "\n".join(campaign.model_dump_json() for campaign in campaigns) or "[]"
    pricing_method = request.pricing_method or proposal.pricing_method or _campaign_pricing_method(campaigns)
    agent_settings = _active_agent_settings("proposal_writer")
    return f"""
Client: {client_text}
Proposal: {proposal.model_dump_json()}
Campaigns:
{campaign_text}
Active proposal writer agent settings:
{json.dumps(agent_settings, indent=2)}
Internal fallback pricing object: {pricing_text}
Client blended billing rate: ${billing_rate:,.2f}/hour
Selected pricing method: {pricing_method}
Default delivery pace: {float(agent_settings.get("default_weekly_hours", DEFAULT_WEEKLY_HOURS)):g} hours/week unless constraints specify otherwise.
Target client budget: {request.target_budget if request.target_budget is not None else "not provided"}
Adversarial constraints:
{request.adversarial_constraints or "none provided"}

Discovery record:
{qa}

Writing rules:
- Preserve Hoyack's founder-led, practical style.
- Be honest about budget/scope tension.
- Do not invent budget constraints, meeting facts, commitments, or client objections that are not in the provided context.
- Do not invent client budgets, caps, rates, deadlines, or commitments.
- The Pricing Model Expert may estimate delivery hours from the supported scope, but must use the client billing rate and record constraint rationale.
- Outside the structured pricing model, if process mapping is described qualitatively with no hours, do not assign it a casual hour range or dollar range in prose.
- If constraints include a lower hourly rate or initial mapping phase, reflect that in pricing and phase design.
- Use the client's blended billing rate for cost calculations unless constraints explicitly override it.
- If a proposal-level billing_rate_override is present, use it as the blended billing rate.
- Use the selected pricing method. If it is auto, choose the method that best fits the campaign, constraints, and scope.
- Default to a prospect-friendly burn plan of 15 hours per week unless timing constraints require a different pace.
- Hoyack can internally deliver in 100-hour/two-week sprint windows, but the client-facing burn recommendation should generally fit 10-20 hours per week unless constraints say otherwise.
- If budget constraints are lower than the full estimated work, shrink scope and defer lower-priority work rather than exceeding the budget.
- Treat later constraints as controlling. Do not discuss older/default pricing that has been overridden.
- If a constraint overrides a prior estimate or pricing object, do not tell the client about the override. Use the constraint as the proposal fact.
- Client-facing sections are the armor. They must be clear, specific, defensible, and fit inside the MSA framework.
- Do not render internal adversarial debate, superseded estimates, prompt instructions, or implementation notes into the client-facing proposal.
- Do not imply full downstream systems, reporting, claims, data migration, crawling, or third-party integration work is included unless the scope and budget explicitly support it.
- Research tasks are internal planning support unless explicitly requested for the client-facing proposal.
- Executive Summary requirements:
  - Start with a grateful thank-you to the client contact by name when known.
  - Reassure the client that Hoyack is the right partner for this scope because the work is practical, controlled, and grounded in their real workflow.
  - Hype the business upside of the approved scope: speed, clarity, reduced manual effort, better structure, safer handoffs, and a foundation for future automation where supported by the facts.
  - Define the scope in plain business terms so the excitement does not blur boundaries.
  - End with a direct call to action, such as approving the proposal, confirming the first working session, sending the required source materials, or authorizing kickoff.
  - Do not end passively. The client should know the exact next step.
  - End with this exact signature block:
{EXECUTIVE_SIGNATURE_BLOCK}
- Pricing section requirements:
  - Pricing is a scannable milestone page, not a persuasive essay.
  - Use a Markdown table with columns: Milestone, Scope, Hours, Estimate, Notes.
  - Base milestones on the project requirements, constraints, and determined scope of work.
  - Render client-facing milestone detail only. Do not include internal task-level estimates in the proposal.
  - For AI Automation campaigns, prefer separate milestone rows for base harness setup, system connections, workflow design, skill build, and iteration turns when those activities are in scope.
  - Keep the table to 2-5 rows and keep notes short.
  - After the table, include this exact payment-terms statement once: {PRICING_PAYMENT_TERMS}
  - Keep any other post-table text to at most one short sentence about approval, pacing, or change control.

Page-fill targets for 12 point proposal formatting:
- Assume one full page is roughly 3,000-3,600 characters of prose after headings, depending on bullets and whitespace.
- Overview & Objectives should aim for 1,800-2,600 characters.
- Issues You Face should aim for 1,800-2,500 characters and must stay under 2,800 characters so it does not spill onto a second printed page.
- Solutions That Define Success must fill one full page. Aim for 3,000-4,200 characters.
- Pricing should be one of the easiest pages to digest. Aim for a concise milestone table plus 0-2 short sentences, generally 900-1,700 characters.
- Executive Summary should be a light page. Aim for 1,800-2,600 characters, roughly 60%-80% of a page.
- If you cannot support a longer section from the provided facts, expand by explaining implications, tradeoffs, assumptions, and review controls rather than inventing facts.
"""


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
            f"{PRICING_PAYMENT_TERMS}\n\n"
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
    r"(?i)\b100[- ]hour\b[^.]*\.",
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


def _finalize_client_facing_draft(draft: ProposalDraft, client: Client | None) -> ProposalDraft:
    data = _strengthen_executive_summary(draft, client).model_dump()
    pricing_model = _normalize_pricing_model(draft.pricing_model, _client_billing_rate(client))
    if pricing_model:
        data["pricing_model"] = pricing_model.model_dump()
        data["pricing"] = _render_pricing_model_markdown(pricing_model)
    else:
        data["pricing"] = _ensure_pricing_payment_terms(str(data["pricing"]).strip())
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


def _render_pricing_model_markdown(cost_model: PricingCostModel) -> str:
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
            PRICING_PAYMENT_TERMS,
            "",
            "Additional work should be approved in writing before Hoyack expands beyond the agreed scope.",
        ]
    )
    return "\n".join(lines)


def _table_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _ensure_pricing_payment_terms(pricing: str) -> str:
    without_duplicate_terms = re.sub(
        r"(?is)\n*\s*Payment terms:\s*Hoyack will invoice 20% of the approved project budget up front as a project deposit\.\s*"
        r"After kickoff, Hoyack will invoice monthly based on time accrued\.?",
        "",
        pricing,
    ).strip()
    return f"{without_duplicate_terms}\n\n{PRICING_PAYMENT_TERMS}"


def _ensure_executive_signature(summary: str) -> str:
    tail = summary[-900:]
    match = re.search(r"(?is)(warm regards,?\s*)?[-\s]*Brandon Cross.*?(https?://calendly\.com/hoyack|$)", tail)
    if match:
        summary = (summary[: len(summary) - len(tail)] + tail[: match.start()]).strip()
    return f"{summary}\n\n{EXECUTIVE_SIGNATURE_BLOCK}"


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


def _remove_internal_language(value: str) -> str:
    cleaned = value
    for pattern in INTERNAL_ONLY_PATTERNS:
        cleaned = re.sub(pattern, "", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _answer(records: list[QARecord], key: str) -> str | None:
    record = next((item for item in records if item.question_key == key), None)
    return record.answer if record else None


def _extract_json(raw: str) -> str:
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("CrewAI proposal writer did not return JSON.")
    return raw[start : end + 1]
