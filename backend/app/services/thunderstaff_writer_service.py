"""Two-stage generation for Thunderstaff subscription proposals.

Stage 1 asks the model for connector selection plus narrative sections and
nothing else. Stage 2 computes every figure in Python and renders the pricing
section. The model never writes a dollar amount.

Unlike the Hoyack path there is no deterministic fallback. The Hoyack fallback
emits an hours-based consultative template; for a subscription deal that would
be a plausible-looking wrong proposal delivered silently. Failures here are
recorded as failed runs instead.
"""

import json
import time
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlmodel import Session

from app.models import AgentRun, Campaign, Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalWriterRequest
from app.schemas.thunderstaff import (
    ThunderstaffConnector,
    ThunderstaffDraft,
    ThunderstaffRoi,
)
from app.core.config import get_settings
from app.services import hermes_client, llm_ledger, llm_tasks
from app.services.pricing.roi import compute_roi
from app.services.pricing.thunderstaff import TIER_PRICE, compute_pricing_from_mix
from app.services.variants.thunderstaff import render_pricing_section, taxonomy_for_prompt

DEFAULTS = {
    "setup_fee": 750.0,
    "build_cost": 1875.0,
    "default_complexity": "medium",
    "default_term_months": 24,
}

# Discovery keys the ROI model needs. Absent or unparseable -> no ROI section.
ROI_QA_KEYS = {
    "employees": ("roi_employees", "affected_headcount", "employees"),
    "pay_basis": ("roi_pay_basis", "pay_basis"),
    "rate": ("roi_rate", "pay_rate", "salary", "hourly_rate"),
    "wasted_hrs_per_day": ("roi_wasted_hours", "wasted_hours_per_day", "hours_lost_per_day"),
}


class ThunderstaffWriterOutput(BaseModel):
    """What stage 1 is allowed to produce. Note: no pricing field."""

    connectors: list[ThunderstaffConnector]
    overview_objectives: str
    issues_you_face: str
    solutions_that_define_success: str
    scope_limitations: list[str]
    executive_summary: str


def campaign_defaults(campaigns: list[Campaign]) -> dict:
    """Merge Thunderstaff defaults from the first campaign that supplies them."""
    merged = dict(DEFAULTS)
    for campaign in campaigns:
        raw = getattr(campaign, "thunderstaff_defaults_json", "") or "{}"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            merged.update({k: v for k, v in parsed.items() if v is not None})
    return merged


def _answer(qa_records: list[QARecord], keys: tuple[str, ...]) -> str | None:
    for record in qa_records:
        if record.question_key in keys and (record.answer or "").strip():
            return record.answer.strip()
    return None


def roi_from_discovery(
    qa_records: list[QARecord],
    monthly_cost: float,
    setup_fee: float,
) -> ThunderstaffRoi | None:
    """Build ROI inputs from discovery, or None. Never guesses a missing value."""
    employees = _answer(qa_records, ROI_QA_KEYS["employees"])
    basis = _answer(qa_records, ROI_QA_KEYS["pay_basis"])
    rate = _answer(qa_records, ROI_QA_KEYS["rate"])
    wasted = _answer(qa_records, ROI_QA_KEYS["wasted_hrs_per_day"])
    if not (employees and basis and rate and wasted):
        return None
    try:
        parsed_employees = int(float(employees.replace(",", "")))
        parsed_rate = float(rate.replace(",", "").lstrip("$"))
        parsed_wasted = float(wasted)
    except (ValueError, AttributeError):
        return None
    return compute_roi(
        basis=basis.strip().lower(),
        rate=parsed_rate,
        employees=parsed_employees,
        wasted_hrs_per_day=parsed_wasted,
        monthly_cost=monthly_cost,
        setup_fee=setup_fee,
    )


def complexity_mix(
    connectors: list[ThunderstaffConnector],
    fallback: str = "medium",
) -> dict[str, int]:
    """Count connectors per tier, using each connector's own complexity.

    A connector whose complexity the model returned as something other than
    low/medium/high falls back to the campaign default rather than being
    dropped, because dropping it would silently undercount and underprice.
    """
    counts: dict[str, int] = {}
    default = fallback if fallback in TIER_PRICE else "medium"
    for connector in connectors:
        tier = (connector.complexity or "").strip().lower()
        if tier not in TIER_PRICE:
            tier = default
        counts[tier] = counts.get(tier, 0) + 1
    return counts


def build_draft(
    output: ThunderstaffWriterOutput,
    defaults: dict,
    qa_records: list[QARecord],
    payment_terms: str = "",
) -> ThunderstaffDraft:
    """Stage 2: compute pricing and ROI, render the pricing section."""
    pricing = compute_pricing_from_mix(
        complexity_mix=complexity_mix(output.connectors, str(defaults["default_complexity"])),
        term_months=int(defaults["default_term_months"]),
        build_cost=float(defaults["build_cost"]),
        setup_fee=float(defaults["setup_fee"]),
        platform_fee=(
            None if defaults.get("platform_fee") is None else float(defaults["platform_fee"])
        ),
        connector_rate=(
            None if defaults.get("connector_rate") is None else float(defaults["connector_rate"])
        ),
        partner_discount_pct=float(defaults.get("partner_discount_pct", 0.0) or 0.0),
    )
    pricing = pricing.model_copy(update={"connectors": output.connectors})
    roi = roi_from_discovery(qa_records, pricing.monthly_shown, pricing.setup_fee)
    return ThunderstaffDraft(
        overview_objectives=output.overview_objectives,
        issues_you_face=output.issues_you_face,
        solutions_that_define_success=output.solutions_that_define_success,
        scope_limitations=output.scope_limitations,
        pricing=render_pricing_section(
            pricing,
            roi,
            payment_terms,
            commercial_terms=str(defaults.get("commercial_terms", "") or ""),
            include_roi_note=bool(defaults.get("include_roi_note", True)),
        ),
        executive_summary=output.executive_summary,
        subscription_pricing=pricing,
        roi=roi,
    )


def _stage_one(context: str, request: ProposalWriterRequest, resolve_llm, configure_env, extract_json):
    """One model call: connectors plus narrative, no figures. The writer role's profile answers it."""
    llm_config = resolve_llm(request, role="writer")
    configure_env(llm_config)
    writer = llm_tasks.Persona(
        role="ThunderStaff Subscription Proposal Writer",
        goal=(
            "Select the connectors this engagement requires and write the client-facing "
            "narrative. Never write any dollar amount, percentage, or hour estimate."
        ),
        backstory=(
            "You write subscription proposals for an operated automation platform. Pricing is "
            "computed by a separate deterministic engine, so any figure you write would "
            "contradict the real numbers."
        ),
    )
    task = llm_tasks.TaskSpec(
        name="stage_one",
        persona=writer,
        description=(
            f"{context}\n\nConnector taxonomy (use these exact ids):\n{taxonomy_for_prompt()}\n\n"
            "Return a single JSON object with keys: connectors (array of "
            "{label, category, complexity}), overview_objectives, issues_you_face, "
            "solutions_that_define_success, scope_limitations (array of strings), "
            "executive_summary."
        ),
        expected_output="A single JSON object matching the described shape. No prose outside the JSON.",
    )
    with llm_ledger.scope(caller="thunderstaff.stage_one"):
        outputs = llm_tasks.run_sequence(
            str(llm_config["hermes_profile"]), [task], timeout=get_settings().hermes_timeout_seconds
        )
    return ThunderstaffWriterOutput.model_validate_json(extract_json(outputs[task.name]))


def run_thunderstaff_writer(
    session: Session,
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    campaigns: list[Campaign],
    request: ProposalWriterRequest,
    run: AgentRun,
    context: str,
    payment_terms: str,
    resolve_llm,
    configure_env,
    extract_json,
) -> AgentRun:
    """Generate a subscription proposal. Fails loudly rather than falling back."""
    started = time.perf_counter()
    defaults = campaign_defaults(campaigns)
    llm_config = None
    try:
        output = _stage_one(context, request, resolve_llm, configure_env, extract_json)
        draft = build_draft(output, defaults, qa_records, payment_terms)
        status = "completed"
        error_message = None
        llm_config = resolve_llm(request)
        model_used = str(llm_config.get("model_used") or llm_config["model_string"])
        run.output_json = draft.model_dump_json()
    except Exception as exc:
        # Includes ThunderstaffPricingError. No fallback draft: the Hoyack
        # fallback is hours-based and would silently ship a consultative
        # proposal for a subscription deal.
        status = "failed"
        error_message = hermes_client.redact(f"{type(exc).__name__}: {exc}")
        model_used = "thunderstaff-failed"

    from app.services import proposal_writer_service as pws  # local: pws imports this module

    run.input_json = json.dumps(pws.with_definition_snapshot(run,
        {
            "variant": "thunderstaff_subscription",
            "proposal_title": proposal.title,
            "client_id": str(client.id) if client else None,
            "defaults": defaults,
            "status": status,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            # The writer request, so a later master revision or regeneration reuses this writer's profile and the owner's constraints.
            "target_budget": request.target_budget,
            "adversarial_constraints": request.adversarial_constraints,
            "allow_research_plan": request.allow_research_plan,
            # The profile that wrote the draft; a failed run keeps the request's value.
            "hermes_profile": llm_config["hermes_profile"] if llm_config and status == "completed" else request.hermes_profile,
            "research_mode": request.research_mode,
            "pricing_method": request.pricing_method,
            "billing_rate_override": request.billing_rate_override,
        }
    ))
    run.model_used = model_used
    run.status = status
    run.error_message = error_message
    run.completed_at = datetime.now(timezone.utc)
    # The measured partial sum when some rows have no usage (see proposal_writer_service._record_run_tokens).
    run.tokens_used = llm_ledger.total_tokens(agent_run_id=run.id)[0]
    session.add(run)
    session.commit()
    session.refresh(run)
    return run
