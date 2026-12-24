"""Fixed-price planning engagements: the LLM sizes, Python prices.

Stage 1 asks the model for PlanningScopeInputs (counts) and nothing else,
unless a human handed the counts in through planning_scope_override. Stage 2
prices those counts deterministically (pricing.planning) and renders the
pricing section. Stage 3 asks the model for the narrative with the rendered
table as a controlling fact. The model never writes a figure that reaches
the client; any stray dollar amount marks the run needs_review.

There is no deterministic fallback: a pricing or
LLM failure is recorded as a failed run.
"""

from __future__ import annotations

import json
import re
import time
import traceback
from datetime import datetime, timezone
from decimal import Decimal

from sqlmodel import Session

import app.services.proposal_writer_service as pws
from app.core.config import get_settings
from app.models import AgentRun, Campaign, Client, PricingModel, Proposal, QARecord
from app.schemas.org_settings import CommercialSettings
from app.schemas.planning import PlanningPricingTable, PlanningScopeInputs
from app.schemas.proposal_writer import PlanningDraft, ProposalDraft, ProposalWriterRequest
from app.services import hermes_client, llm_ledger, llm_tasks
from app.services.identity import vendor_text
from app.services.industries.notes import writer_note
from app.services.pricing.money import money, round_half_up
from app.services.pricing.planning import (
    PlanningPricesHidden,
    CATALOG,
    GROUP_LABELS,
    GROUPS,
    REVIEW_GROUP_LABEL,
    item_caption,
    planning_table_to_cost_model,
    price_planning_scope,
    refuse_hidden_rate,
    review_row_hours,
    review_row_scope,
)
from app.services.commercial import billing_rate_for, hourly_terms_sentence, planning_deposit_fraction
from app.services.pricing_service import save_planning_pricing
from app.services.settings_store import get_org_settings

CLIENT_FACING_FIELDS = (
    "overview_objectives", "issues_you_face", "solutions_that_define_success",
    "scope_limitations", "pricing", "executive_summary",
)
UNEXPECTED_PRICE_REASON = "unexpected_price_in_planning_draft"
KIND_LABELS = {"greenfield": "Greenfield", "brownfield": "Brownfield", "audit": "Technical audit"}
TIER_LABELS = {"poc": "proof-of-concept plan", "sprint": "planning sprint", "program": "planning program"}
DOLLAR_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")


def _usd(value: float) -> str:
    return f"${value:,.0f}" if float(value).is_integer() else f"${value:,.2f}"


# ---------------------------------------------------------------- rendering

def render_planning_pricing_markdown(table: PlanningPricingTable, payment_terms: str) -> str:
    """The pricing section: deliverable groups with hours, one fee, the fixed note, payment terms.

    Never emit "100-hour ... sprint" or "100 hours": the Hoyack sanitizer deletes
    the former and Updraft's audit flags the latter.
    """
    lines = ["| Deliverable group | Deliverables | Hours |", "| --- | --- | ---: |"]
    for group in GROUPS:
        items = [item for item in table.line_items if item.included and item.group == group]
        if not items:
            continue
        hours = round_half_up(sum((Decimal(str(item.hours)) for item in items), Decimal(0)), 2)
        deliverables = "; ".join(item_caption(item, table.scope) for item in items)
        lines.append(f"| {GROUP_LABELS[group]} | {pws._table_cell(deliverables)} | {hours:g} |")
    lines.append(f"| {REVIEW_GROUP_LABEL} | {pws._table_cell(review_row_scope(table))} | {review_row_hours(table):g} |")
    weeks = table.timeline_weeks
    lines.extend(
        [
            "",
            "| Planning engagement | Detail |",
            "| --- | ---: |",
            f"| Engagement | {KIND_LABELS[table.engagement_kind]} {TIER_LABELS[table.tier]} |",
            f"| Billed hours | {table.billed_hours:g} |",
            f"| Billing rate | {_usd(table.billing_rate)}/hr |",
            f"| Fixed planning fee | {_usd(table.fixed_fee)} |",
            f"| Timeline | {weeks} week{'s' if weeks != 1 else ''} |",
            "",
            table.implementation_pricing_note,
            "",
            payment_terms,
        ]
    )
    return "\n".join(lines)


def planning_payment_terms(table: PlanningPricingTable, request_terms: str, commercial: CommercialSettings) -> str:
    """The deposit split on the fixed fee (the organization's fixed-price deposit), unless the request or its
    constraints already changed the terms from the organization's hourly sentence."""
    if request_terms != hourly_terms_sentence(commercial):
        return request_terms
    fraction = planning_deposit_fraction(commercial)
    deposit = money(table.fixed_fee * fraction)
    balance = money(table.fixed_fee - deposit)
    return pws.in_export_voice(
        f"Payment terms: Hoyack will invoice {fraction:.0%} of the fixed planning fee ({_usd(deposit)}) "
        f"up front as a project deposit. The remaining {_usd(balance)} is invoiced on delivery of the planning deliverables."
    )


_STATED_DEPOSIT = re.compile(r"invoice (\d+(?:\.\d+)?)% of the fixed planning fee \(\$([\d,]+(?:\.\d{1,2})?)\)")


def stated_deposit(table: PlanningPricingTable, pricing_text: str | None) -> float | None:
    """The deposit a stored draft's own planning sentence (planning_payment_terms) prints, or None when the draft
    states none (the request replaced the terms) or its amount does not match its own percent of the fee.

    The draft records the deposit only in that sentence, so a re-check of a stored draft reads it here instead of
    today's fixed-price deposit, which the owner may have changed since the draft was written. The percent is printed
    rounded to a whole number, so the amount is trusted when it is within half a percent of the fee of it."""
    match = _STATED_DEPOSIT.search(pricing_text or "")
    if match is None:
        return None
    percent, amount = float(match.group(1)), money(float(match.group(2).replace(",", "")))
    fee = money(table.fixed_fee)
    if not 0 <= amount <= fee or abs(amount - fee * percent / 100) > fee * 0.005 + 0.01:
        return None
    return amount


def allowed_amounts(table: PlanningPricingTable, commercial: CommercialSettings, *,
                    pricing_text: str | None = None) -> set[float]:
    """The only dollar figures a model-written field may carry: the fee and its deposit split.

    `pricing_text`: a stored draft's rendered pricing section, whose stated deposit (stated_deposit) wins over the
    organization's current fixed-price deposit; a new run passes none and splits at the current deposit."""
    deposit = stated_deposit(table, pricing_text)
    if deposit is None:
        deposit = money(table.fixed_fee * planning_deposit_fraction(commercial))
    return {money(table.fixed_fee), deposit, money(table.fixed_fee - deposit)}


def pricing_allowed_amounts(table: PlanningPricingTable, commercial: CommercialSettings, *,
                            pricing_text: str | None = None) -> set[float]:
    """The rendered pricing section (never model-written) also prints the billing rate."""
    return allowed_amounts(table, commercial, pricing_text=pricing_text) | {money(table.billing_rate)}


def unexpected_amounts(
    draft: ProposalDraft,
    allowed: set[float],
    pricing_allowed: set[float] | None = None,
    *,
    summary_allowed: set[float] | None = None,
) -> list[str]:
    """Every dollar figure in a client-facing field that is not permitted in that field."""
    problems: list[str] = []
    for field in CLIENT_FACING_FIELDS:
        permitted = allowed
        if field == "pricing" and pricing_allowed is not None:
            permitted = pricing_allowed
        elif field == "executive_summary" and summary_allowed is not None:
            permitted = summary_allowed
        value = getattr(draft, field)
        text = "\n".join(value) if isinstance(value, list) else str(value)
        for match in DOLLAR_RE.finditer(text):
            amount = money(float(match.group(1).replace(",", "")))
            if not any(abs(amount - ok) < 0.005 for ok in permitted):
                problems.append(f"{field}: ${match.group(1)}")
    return problems


# ---------------------------------------------------------------- prompts

def scope_sizing_block(kind: str) -> str:
    catalog = "\n".join(f"- {item.key}: {item.label} (applies when {item.applies_when})" for item in CATALOG)
    return (
        f"Planning scope sizing for a {kind} engagement. The counts you emit drive these catalog items:\n{catalog}\n"
        "Count only what the discovery record supports. Where it is silent, choose the lowest defensible count and list the assumption in rationale."
    )


def planning_pricing_block(table: PlanningPricingTable, pricing_markdown: str) -> str:
    return (
        "Controlling planning pricing facts (computed deterministically; reproduce exactly, never alter, never add figures):\n"
        f"{pricing_markdown}\n"
        f"Scope counts behind the table: {table.scope.model_dump_json()}"
    )


def _size_scope_with_llm(context: str, request: ProposalWriterRequest, kind: str, *, session: Session) -> PlanningScopeInputs:
    """Stage 1: counts only. Replaced in tests."""
    profile = pws._prepared_profile(request, "sizer", session=session)
    sizer = llm_tasks.Persona(
        role="Planning Scope Sizer",
        goal="Turn the discovery record into evidence-backed counts of what a planning engagement must cover.",
        backstory=(
            "You size planning work by counting feature areas, views, integrations, research items and existing "
            "systems. You never price anything; a deterministic calculator prices your counts."
        ),
    )
    task = llm_tasks.TaskSpec(
        name="sizing",
        persona=sizer,
        description=(
            f"{context}\n\n"
            "Return a single JSON object and nothing else, with exactly these keys: engagement_kind, tier, "
            "functional_areas, has_ux, ux_views, prototype, external_integrations, research_items, compliance_or_nfr, "
            "repos_or_locations, approx_loc_k, client_hard_specs, rationale.\n"
            f'engagement_kind must be "{kind}". tier must be null unless the discovery record explicitly asks for a '
            'small, bounded proof of concept with no implementation pricing expected, in which case it is "poc". '
            "functional_areas is the number of distinct feature areas the functional requirements document must cover (at least 1). "
            "ux_views is the number of distinct screens or views to mock up; has_ux is false only when there is no user interface. "
            "prototype is true only when a clickable non-functional prototype is wanted. external_integrations counts external "
            "APIs or frameworks to cross-connect. research_items counts algorithms or unknown logic to research. compliance_or_nfr "
            "is true when security, compliance, scale or performance requirements need their own document. repos_or_locations and "
            "approx_loc_k (thousands of lines) describe existing code for brownfield or audit work and are 0 for greenfield. "
            "client_hard_specs is true when the client supplies specifications to plan against. rationale is one paragraph "
            "explaining the counts with evidence from the record and listing every assumption. Do not output any dollar "
            "figure, hour total, phase duration or implementation price."
        ),
        expected_output="A single JSON object matching the described shape. No prose outside the JSON.",
    )
    with llm_ledger.scope(caller="planning.sizing"):
        outputs = llm_tasks.run_sequence(profile, [task], timeout=get_settings().hermes_timeout_seconds)
    raw = outputs[task.name]
    scope = PlanningScopeInputs.model_validate_json(pws._extract_json(raw))
    return scope.model_copy(update={"engagement_kind": kind})


def _writer_backstory(*, private: bool) -> str:
    """The planning writer's voice: the signer's style (the bound identity), or the applicant's when there is none."""
    if private:
        return pws.PRIVATE_VOICE_RULE
    name = pws._signer_name()
    whose = f"{name}'s" if name else "the applicant's"
    return f"You write in {whose} direct style: practical, specific, business-outcome driven, and honest about uncertainty."


def _signature_instruction(*, private: bool) -> str:
    block = pws.executive_signature()
    if private or not block:
        return "Leave it unsigned."
    return vendor_text("Reassure them Hoyack is the right choice") + f" and use this signature block:\n{block}"


def _write_narrative_with_llm(context: str, request: ProposalWriterRequest, *, session: Session) -> ProposalDraft:
    """Stage 3: narrative only; pricing is overwritten by the rendered table. Replaced in tests."""
    from app.services import private_runtime

    private = private_runtime.current.get() is not None
    profiles = pws._prepared_profiles(request, ("estimator", "writer"), session=session)  # the memo and the write task
    estimator = llm_tasks.Persona(
        role="Adversarial Planning Estimator",
        goal="Challenge scope and assumptions so the planning engagement is honest about what it covers and what comes after.",
        backstory=(
            f"You are a pragmatic senior delivery lead. You protect {'the applicant' if private else vendor_text('both Hoyack')} "
            "and the client by keeping the planning "
            "scope bounded and by refusing to imply that planning includes or prices implementation."
        ),
    )
    writer = llm_tasks.Persona(
        role="Planning Proposal Writer" if private else vendor_text("Hoyack Planning Proposal Writer", attributive=True),
        goal="Write a concise, founder-led proposal for a fixed-price planning engagement whose only price is the computed planning fee.",
        backstory=_writer_backstory(private=private),
    )
    memo = llm_tasks.TaskSpec(
        name="memo",
        persona=estimator,
        description=(
            "Review the proposal context adversarially. Apply any adversarial constraints exactly as given. "
            "Identify what the planning engagement must cover, what it must exclude, and how to answer a client who "
            "asks for implementation prices up front: planning first, implementation priced from its output. "
            "This memo is internal; the client-facing proposal must not mention it.\n\n"
            f"{context}"
        ),
        expected_output="A concise internal memo on planning scope, exclusions, and risks.",
        profile=profiles["estimator"],
    )
    write = llm_tasks.TaskSpec(
        name="write",
        persona=writer,
        description=(
            "Using the memo and proposal context, write the proposal as JSON only. No markdown fences. The JSON must have "
            "exactly these keys: overview_objectives, issues_you_face, solutions_that_define_success, scope_limitations, "
            "pricing, executive_summary, adversarial_estimate_notes, research_plan, pricing_model. "
            "scope_limitations, adversarial_estimate_notes, and research_plan must be arrays of strings. "
            "pricing_model must be null. pricing must be one short sentence saying the planning fee is presented in the "
            "table (the table is rendered deterministically after generation). "
            "overview_objectives, issues_you_face, solutions_that_define_success, and executive_summary must be polished "
            "client-facing prose. solutions_that_define_success must walk through the planning deliverables in sequence "
            "exactly as listed in the controlling planning pricing facts and end by stating that implementation is scoped "
            "and priced from the planning output. "
            + ("For a short bid, executive_summary may state only the exact fixed planning fee shown in the controlling facts. "
               "Every other client-facing field must retain the no-new-price rule: never write a dollar amount, an hour total, "
               "a phase duration or an implementation price. Follow the shared short-bid instruction in the context."
               if request.short_bid else
               "Never write a dollar amount, an hour total, a phase duration or an implementation price anywhere; the only "
               "price the client sees is the fixed planning fee in the rendered table. The executive_summary must thank the "
               "client contact by name when available, make the planning outcome feel concrete, and close with a direct call to action. "
               + _signature_instruction(private=private))
            + "\n\n"
            f"{context}"
        ),
        expected_output="Valid JSON matching the requested keys.",
        context=("memo",),
        profile=profiles["writer"],
    )
    with llm_ledger.scope(caller="planning.narrative"):
        outputs = llm_tasks.run_sequence(
            profiles["writer"], [memo, write], timeout=get_settings().hermes_timeout_seconds
        )
    raw = outputs[write.name]
    return ProposalDraft.model_validate_json(pws._extract_json(raw))


# ---------------------------------------------------------------- the run

def run_planning_writer(
    session: Session,
    proposal: Proposal,
    client: Client | None,
    qa_records: list[QARecord],
    campaigns: list[Campaign],
    pricing: PricingModel | None,
    request: ProposalWriterRequest,
    run: AgentRun,
) -> AgentRun:
    """Size, price, write, check, persist. Fails loudly rather than falling back."""
    started = time.perf_counter()
    kind = str(request.engagement_kind)
    status, error_message, model_used = "completed", None, "pending"
    table: PlanningPricingTable | None = None
    scope: PlanningScopeInputs | None = None
    record: PricingModel | None = None
    review_reasons: list[str] = []
    llm_config: dict[str, object] | None = None
    try:
        llm_config = pws._resolve_llm_config(request, session=session)
        model_used = pws._llm_model_used(llm_config)
        billing_rate = billing_rate_for(session, client, proposal, request.billing_rate_override)
        refuse_hidden_rate(billing_rate)
        scope = request.planning_scope_override
        if scope is None:
            sizing_context = pws._proposal_context(
                proposal, client, qa_records, pricing, request, planning_block=scope_sizing_block(kind), session=session,
            )
            scope = _size_scope_with_llm(sizing_context, request, kind, session=session)
        updates: dict = {"engagement_kind": kind}
        if request.planning_tier:
            updates["tier"] = request.planning_tier
        scope = scope.model_copy(update=updates)
        table = price_planning_scope(scope, billing_rate, billing=request.planning_billing or "catalog_tier")
        commercial = get_org_settings(session, proposal).commercial
        payment_terms = planning_payment_terms(table, pws._payment_terms_for_request(request, commercial), commercial)
        pricing_markdown = render_planning_pricing_markdown(table, payment_terms)
        pws._log_generation_event(
            "planning_writer.priced", run=run, proposal=proposal, client=client, request=request,
            elapsed_ms=pws._elapsed_ms(started), tier=table.tier, billed_hours=table.billed_hours, fixed_fee=table.fixed_fee,
            billing_mode=table.billing_mode,
        )
        narrative_context = pws._proposal_context(
            proposal, client, qa_records, pricing, request,
            planning_block=planning_pricing_block(table, pricing_markdown), session=session,
        )
        if request.short_bid or request.short_upwork_summary:
            narrative_context += (
                f"\n\n{pws.short_bid_summary_instruction(proposal)}\n"
                f"For this planning short bid, the executive_summary may publish only the exact fixed planning fee of {_usd(table.fixed_fee)}; "
                "implementation and all other narrative fields keep the no-new-price rules."
            )
        if trade_note := writer_note(session, proposal, fixed_price=True):  # the size and the price were worked out without it
            narrative_context += f"\n\n{trade_note}"
        narrative = _write_narrative_with_llm(narrative_context, request, session=session)
        narrative = pws._strengthen_executive_summary(
            pws._sanitize_client_facing_draft(narrative), client, request=request, proposal=proposal,
        ).model_copy(
            update={
                "short_bid": bool(request.short_bid),
                "short_upwork_summary": bool(request.short_upwork_summary),
            }
        )
        draft = PlanningDraft(
            **narrative.model_dump(exclude={"pricing", "pricing_model", "relevant_experience", "relevant_experience_ids"}),
            pricing=pricing_markdown,
            pricing_model=planning_table_to_cost_model(table),
            planning_table=table,
            planning_scope=scope,
        )
        review_reasons = unexpected_amounts(
            draft,
            allowed_amounts(table, commercial),
            pricing_allowed_amounts(table, commercial),
            summary_allowed=set() if request.short_upwork_summary else {money(table.fixed_fee)} if request.short_bid else None,
        )
        summary_error = pws._upwork_summary_review(draft, request)
        if summary_error is not None:
            status = "needs_review"
            error_message = summary_error
        elif review_reasons:
            status = "needs_review"
            error_message = f"{UNEXPECTED_PRICE_REASON}: " + "; ".join(review_reasons)
        record = save_planning_pricing(session, proposal.id, table)
        run.output_json = draft.model_dump_json()
    except Exception as exc:
        pws._log_generation_event(
            "planning_writer.error", run=run, proposal=proposal, client=client, request=request,
            elapsed_ms=pws._elapsed_ms(started), error_type=type(exc).__name__, error_message=hermes_client.redact(str(exc)),
            traceback=hermes_client.redact(traceback.format_exc(limit=8)),
        )
        status = "failed"
        error_message = str(exc) if isinstance(exc, PlanningPricesHidden) else hermes_client.redact(f"{type(exc).__name__}: {exc}")
        model_used = "planning-failed"
        run.output_json = "{}"

    run.input_json = json.dumps(pws.with_definition_snapshot(run,
        {
            "variant": "planning_fixed",
            "engagement_kind": kind,
            "planning_tier": request.planning_tier,
            "planning_billing": request.planning_billing,
            "planning_scope_override": request.planning_scope_override.model_dump() if request.planning_scope_override else None,
            "planning_scope": scope.model_dump() if scope else None,
            "target_budget": request.target_budget,
            **({"short_bid": request.short_bid} if request.short_bid is not None else {}),
            **({"short_upwork_summary": request.short_upwork_summary} if request.short_upwork_summary is not None else {}),
            "adversarial_constraints": request.adversarial_constraints,
            "allow_research_plan": request.allow_research_plan,
            "proposal_title": proposal.title,
            "client_id": str(client.id) if client else None,
            "pricing_model_id": str(record.id) if record else None,
            # The profile that wrote the draft (needs_review included); a failed run keeps the request's value.
            "hermes_profile": llm_config["hermes_profile"] if llm_config and status != "failed" else request.hermes_profile,
            "research_mode": request.research_mode,
            "pricing_method": "fixed_price",
            "billing_rate_override": request.billing_rate_override,
            "planning_audit_flags": table.audit_flags if table else [],
            "review_reasons": review_reasons,
            "status": status,
            "elapsed_ms": pws._elapsed_ms(started),
        }
    ))
    run.model_used = model_used
    run.status = status
    run.error_message = error_message
    run.completed_at = datetime.now(timezone.utc)
    pws._record_run_tokens(run)
    session.add(run)
    session.commit()
    session.refresh(run)
    return run
