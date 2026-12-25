# backend/app/services/export_check/facts.py
"""Structured truth an export is checked against."""

from app.schemas.company_profile import CompanyProfile
from app.schemas.payment_terms import PaymentTerms, upwork_terms
from app.schemas.proposal_writer import ProposalDraft
from app.services.commercial import passed_date
from app.services.defaults_snapshot import snapshot_payment_terms
from app.services.export_check.model import ExportFacts


def resolve_terms(proposal, profile: CompanyProfile, draft=None) -> PaymentTerms | None:
    """Proposal terms, then resolved draft terms/text, then the proposal's defaults snapshot (the company default when it
    has none); Upwork-safe always means Upwork terms, converted once, last (as the writer resolves them)."""
    model = getattr(draft, "pricing_model", None)
    if proposal.payment_terms:
        terms = PaymentTerms.model_validate(proposal.payment_terms)
    elif getattr(model, "payment_terms", None) is not None:
        terms = model.payment_terms
    else:
        from app.services.engagement import (
            pricing_terms_paragraph,
            terms_from_pricing_text,
        )

        pricing = getattr(draft, "pricing", "") or ""
        if getattr(model, "pricing_method", None) and not getattr(draft, "engine_run_id", None) and pricing_terms_paragraph(pricing):
            # Newly finalised free-text terms are authoritative, including unparseable timing (no invoice table).
            # Older drafts and engine/Gov calls without a model keep the company-default precedence.
            terms = terms_from_pricing_text(pricing)
        else:
            terms = snapshot_payment_terms(proposal, profile.default_payment_terms)
    if terms is not None and proposal.upwork_safe:
        terms = upwork_terms(terms, _hourly_method(draft), getattr(model, "recommended_weekly_hours", None))
    from app.services.engagement import terms_under_price

    return terms_under_price(terms, model)


def _hourly_method(draft) -> str | None:
    """The pricing method that decides weekly hourly against milestone escrow: the finalised draft's own method. No draft
    (the engine and Gov engine paths), an engine-priced draft or a draft without a pricing model bills by milestone."""
    model = getattr(draft, "pricing_model", None)
    if draft is None or getattr(draft, "engine_run_id", None) or model is None:
        return None
    return getattr(model, "pricing_method", None)


def pricing_total(pricing, draft) -> float | None:
    model = getattr(draft, "pricing_model", None)
    if model is not None:
        if model.total_budget > 0:
            return float(model.total_budget)
        total = sum(milestone.estimate for milestone in model.milestones)
        return float(total) if total > 0 else None
    if draft is None and pricing is not None and pricing.total_project_budget > 0:
        return float(pricing.total_project_budget)
    return None


def _typed_amounts(proposal, draft) -> frozenset[float]:
    """Every amount the person typed as a quote item, what the app adds up from them, and those in the client's own words."""
    from app.services import quote
    from app.services.price_text import amount_number, amounts

    # With an offer the app prints both prices and what the client saves.
    known = {float(getattr(totals, name)) for totals in (quote.totals(proposal, draft), quote.totals(proposal, draft, offer=True))
             for name in ("one_time_total", "monthly_recurring", "annual_recurring", "first_year_total", "contract_value",
                          "due_at_signing")} | {float(quote.project_saving(proposal, draft))}
    for line in quote.stored_lines(proposal, quote.effective_terms(proposal, draft)):
        if quote.is_free(line) and not line.offer.show_value:
            continue  # the client is not told what this one is worth
        known |= {float(line.unit_price), float(line.amount), float(line.contract_value)}
    words = "\n".join([proposal.notes or "", *(record.answer or "" for record in proposal.qa_records)])
    known |= {number for start, end in amounts(words) if (number := amount_number(words[start:end])) is not None}
    return frozenset(known - {0.0})


def price_choice_facts(proposal, pricing, draft) -> dict:
    """Whether this document hides its prices (the draft's own choice; the live one when there is no draft), and where
    the rate is now 0 while the draft still shows a price worked out from hours. A price from an engine offer is never
    hidden, and a draft with no total (free or unpriced work) shows no price to hide. A planning engagement's fee
    cannot be hidden, so its check asks for a rate instead."""
    from app.services import proposal_writer_service as pws
    from app.services.commercial import draft_hides_prices, draft_types_prices, estimate_hides_prices, hides_prices_now
    from app.services.msa_template_service import library_session
    from app.services.quote_view import hide_source

    if draft_types_prices(draft):
        return {"prices_hidden": True, "typed_amounts": _typed_amounts(proposal, draft)}
    if draft_hides_prices(draft):
        return {"prices_hidden": True, "known_amounts": _typed_amounts(proposal, draft)}
    if draft is None and estimate_hides_prices(pricing):
        return {"prices_hidden": True}
    if draft is not None and (getattr(draft, "engine_run_id", None) or pricing_total(pricing, draft) is None):
        return {}
    session = library_session(proposal)
    latest = pws._latest_writer_run(session, proposal.id) if draft is not None and session is not None else None
    if pws.is_planning_run(latest):
        sent = pws.write_shows_prices(session, proposal, latest)  # a rate sent with the write itself priced it
        return {"price_choice": None if sent else hides_prices_now(session, proposal), "planning_fee": True}
    source = hide_source(session, proposal) if session is not None else None
    return {"prices_hidden": source is not None} if draft is None else {"price_choice": source}


def _msa_gaps(proposal, client, draft) -> tuple[list[str], list[str]]:
    """(keys with no value at all, client keys printed as generic words) for the attached MSA; both empty when hidden."""
    from app.services import file_store
    from app.services.document_service import _msa_hidden
    from app.services.msa_fields import fill_msa, msa_values_and_gaps, used_keys
    from app.services.msa_template_service import (
        library_session,
        library_text,
        read_msa_template,
        resolve_msa_path,
    )

    if _msa_hidden(proposal):
        return [], []
    template = library_text(proposal.msa_template, proposal.organization_id, library_session(proposal))
    if template is not None:
        template = template.strip()  # a library contract: no bucket call
    elif not file_store.materialize(resolve_msa_path(proposal.msa_template, proposal.organization_id)):
        return [], []
    else:
        template = read_msa_template(proposal.msa_template, proposal.organization_id)
    if "{{" not in template:
        return [], []
    values, gaps = msa_values_and_gaps(proposal, client, draft if isinstance(draft, ProposalDraft) else None)
    used = used_keys(template)
    return fill_msa(template, values)[1], [key for key in gaps if key in used]


def priced_delivery_block_facts(session, proposal, draft) -> dict:
    if proposal.max_block_hours is None:
        return {}
    from app.services.engine_pricing import engine_offer_view, offer_applies

    if not offer_applies(session, proposal, draft):
        return {}
    view = engine_offer_view(session, proposal)
    if view is None:
        return {}
    blocks = view.delivery_blocks if view.delivery_blocks is not None else _milestone_blocks(session, view)
    if not blocks:
        return {}
    return {"delivery_block_cap_hours": proposal.max_block_hours, "delivery_blocks": blocks}


def _milestone_blocks(session, view) -> list[dict]:
    """A non-story run's milestones on the hours basis the engine enforces the cap on: base hours, read from the run's
    internal estimate milestones. The client milestones carry priced (P70) hours, which can exceed a cap the engine
    accepted. A run recorded before base hours were stored (or without a cap) keeps the priced hours: stricter, never
    silent, and re-running the engines records base hours."""
    from uuid import UUID

    from app.models.engine_run import EngineRun

    run = session.get(EngineRun, UUID(view.run_id))
    stored = ((run.outputs.get("estimate") or {}).get("milestones") or []) if run is not None else []
    base = {m.get("id"): m.get("base_hours") for m in stored}
    if not view.milestones or any(base.get(m["id"]) is None for m in view.milestones):
        return view.milestones
    return [{"id": m["id"], "hours": base[m["id"]]} for m in view.milestones]


def standard_facts(proposal, client, pricing, draft, fmt: str, profile: CompanyProfile, engine_stale: str | None = None,
                   engine_run_changed: bool = False, chart_omissions=(), visual_pending=(), visual_ready=None,
                   delivery_block_cap_hours=None, delivery_blocks=()) -> ExportFacts:
    from app.services import proposal_writer_service as pws
    from app.services import quote

    model = getattr(draft, "pricing_model", None)
    from app.services.document_service import _included
    from app.services.msa_fields import msa_values_and_gaps
    from app.services.proposal_contracts import fields_for

    contract_gaps = []
    if entries := _included(proposal):
        values, gaps = msa_values_and_gaps(proposal, client, draft if isinstance(draft, ProposalDraft) else None)
        for entry in entries:
            fields = fields_for(entry.body, values, gaps)
            contract_gaps.append((entry.title, fields["missing"], fields["placeholders"]))
        msa_missing, msa_placeholders = [], []
    else:
        msa_missing, msa_placeholders = _msa_gaps(proposal, client, draft)
    return ExportFacts(
        format=fmt,
        expired_on=passed_date(proposal),
        client_budget=model.client_budget if model else None,
        client_monthly_budget=model.client_monthly_budget if model else None,
        budget_over=pws.budget_over(model, model.pricing_method or "") if model else False,
        monthly_figure=pws.monthly_figure(model, model.pricing_method or "") if model else None,
        upwork_safe=bool(proposal.upwork_safe),
        pricing_total=pricing_total(pricing, draft),
        payment_terms=resolve_terms(proposal, profile, draft),
        contract_gaps=contract_gaps,
        contract_titles=[title for title, _, _ in contract_gaps],
        msa_missing=msa_missing,
        msa_placeholders=msa_placeholders,
        client_address=client.address if client else None,
        engine_stale=engine_stale,
        engine_run_changed=engine_run_changed,
        chart_omissions=list(chart_omissions),
        delivery_block_cap_hours=delivery_block_cap_hours,
        delivery_blocks=list(delivery_blocks),
        visual_pending=list(visual_pending),
        visual_ready=dict(visual_ready or {}),
        # Rule R10: `draft` is the one the export path bound; totals() reads its schedule and nothing is re-bound here.
        quote_totals=quote.totals(proposal, draft) if quote.has_client_quote(proposal) else None,
        quote_summary=quote.summary(proposal, draft) if quote.has_offer(proposal) else None,
        unsaid_quantities=tuple((line.name, line.unit) for line in proposal.quote_lines if line.check_quantity),
        **price_choice_facts(proposal, pricing, draft),
    )


def gov_facts(proposal, client, fmt: str, pricing_total: float | None = None, engine_stale: str | None = None,
              payment_terms: PaymentTerms | None = None, engine_run_changed: bool = False, chart_omissions=(),
              msa_placeholders=(), attachments=(), delivery_block_cap_hours=None, delivery_blocks=(),
              own_validity: bool = False) -> ExportFacts:
    """`own_validity`: the draft prints the bid's own offer validity, not our date."""
    return ExportFacts(format=fmt, upwork_safe=bool(proposal.upwork_safe), is_gov=True,
                       expired_on=None if own_validity else passed_date(proposal),
                       pricing_total=pricing_total,
                       payment_terms=payment_terms, advance_wording_wide=payment_terms is not None, client_address=client.address if client else None,
                       engine_stale=engine_stale, engine_run_changed=engine_run_changed, chart_omissions=list(chart_omissions),
                       contract_titles=[f"Contract Attachment: {item.title}" for item in attachments],
                       contract_gaps=[(item.title, item.missing, item.placeholders) for item in attachments],
                       msa_placeholders=list(msa_placeholders), delivery_block_cap_hours=delivery_block_cap_hours,
                       delivery_blocks=list(delivery_blocks))
