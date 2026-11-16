"""The quote of a proposal as the API reads it, and the stored-line edits behind the quote routes.

Reading binds the latest draft the way exports and the review packet do (bind_standard, then engagement_binding.bind
with charts=False), so the labor total and the deposit here match what a rendered document shows. Editing touches only
quote_line rows and the proposal's stored terms: nothing here reaches the draft, the review machinery or engine pricing.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlmodel import Session, func, select

from app.models import Campaign
from app.models.proposal import Proposal
from app.models.quote import QuoteLine
from app.schemas.quote import (
    QUOTE_PRESETS,
    QuoteLineCreate,
    QuoteLineOut,
    QuoteLineUpdate,
    QuoteRead,
    QuoteTerms,
    QuoteTotalsOut,
    check_kind_billing,
)
from app.services import catalog, quote
from app.services.quote import ZERO, QuoteLineView, QuoteTotals

STANDARD_ONLY = "quote lines are available on standard proposals"


class NotStandardProposal(ValueError):
    """The proposal is not a standard (default template) proposal, so it has no quote lines."""


def bound_latest_draft(session: Session, proposal: Proposal):
    """The latest standard draft bound for quote purposes, or None when there is none to price from.

    The quote math reads draft.engagement["schedule"] as an object, which only a draft that has been through
    bind_standard and engagement_binding.bind carries (the rule quote.totals states). Reused by every consumer of the
    quote that needs the labor total or the deposit.
    """
    from app.schemas.proposal_writer import ProposalDraft
    from app.services import document_service, engagement_binding
    from app.services.engine_pricing import bind_standard

    if proposal.proposal_template != "default":
        return None
    draft = document_service.latest_proposal_draft(session, proposal.id)
    if not isinstance(draft, ProposalDraft):
        return None
    return engagement_binding.bind(session, proposal, bind_standard(session, proposal, draft), charts=False)


def _f(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _line_out(view: QuoteLineView, unit_cost: Decimal | None) -> QuoteLineOut:
    return QuoteLineOut(
        id=UUID(view.id) if view.id is not None else None, kind=view.kind, name=view.name, description=view.description,
        unit=view.unit, billing=view.billing, quantity=float(view.quantity), unit_price=float(view.unit_price),
        unit_cost=_f(unit_cost), amount=float(view.amount), term_months=view.term_months, periods=view.periods,
        contract_value=float(view.contract_value), taxable=view.taxable, deposit_included=view.deposit_included,
        optional=view.optional, quantity_basis=view.quantity_basis, scope_ref=view.scope_ref, clin=view.clin)


def _totals_out(t: QuoteTotals) -> QuoteTotalsOut:
    return QuoteTotalsOut(
        labor_total=float(t.labor_total), one_time_lines=float(t.one_time_lines), one_time_total=float(t.one_time_total),
        monthly_recurring=float(t.monthly_recurring), annual_recurring=float(t.annual_recurring),
        first_year_total=float(t.first_year_total), contract_value=float(t.contract_value), term_months=t.term_months,
        labor_deposit=float(t.labor_deposit), lines_deposit=float(t.lines_deposit), due_at_signing=float(t.due_at_signing),
        advance_percent=float(t.advance_percent), has_taxable=t.has_taxable)


_EMPTY_TOTALS = QuoteTotals(
    labor_total=ZERO, one_time_lines=ZERO, one_time_total=ZERO, monthly_recurring=ZERO, annual_recurring=ZERO,
    first_year_total=ZERO, contract_value=ZERO, term_months=QuoteTerms().term_months, labor_deposit=ZERO,
    lines_deposit=ZERO, due_at_signing=ZERO, advance_percent=Decimal(0), has_taxable=False)


def read_quote(session: Session, proposal: Proposal) -> QuoteRead:
    if proposal.proposal_template != "default":
        return QuoteRead(lines=[], terms=QuoteTerms(), totals=_totals_out(_EMPTY_TOTALS), presets=list(QUOTE_PRESETS))
    draft = bound_latest_draft(session, proposal)
    terms = quote.effective_terms(proposal, draft)
    costs = {str(line.id): line.unit_cost for line in proposal.quote_lines}
    lines = [_line_out(v, None) for v in quote.labor_lines(draft)]
    lines += [_line_out(v, costs[v.id]) for v in quote.stored_lines(proposal, terms)]
    return QuoteRead(lines=lines, terms=terms, totals=_totals_out(quote.totals(proposal, draft)),
                     presets=list(QUOTE_PRESETS))


def review_document(proposal: Proposal, draft) -> dict:
    """The quote as the review packet's calculator document: lines (labor then stored), terms and totals, no unit_cost.

    `draft` must be bound (bound_latest_draft, or the bound draft build_packet already holds).
    """
    terms = quote.effective_terms(proposal, draft)
    views = quote.labor_lines(draft) + quote.stored_lines(proposal, terms)
    return {
        "lines": [_line_out(v, None).model_dump(mode="json", exclude={"unit_cost"}) for v in views],
        "terms": terms.model_dump(mode="json"),
        "totals": _totals_out(quote.totals(proposal, draft)).model_dump(mode="json"),
    }


def require_standard(proposal: Proposal) -> None:
    if proposal.proposal_template != "default":
        raise NotStandardProposal(STANDARD_ONLY)


def _get_line(session: Session, proposal: Proposal, line_id: UUID) -> QuoteLine:
    line = session.get(QuoteLine, line_id)
    if line is None or line.proposal_id != proposal.id:
        raise LookupError(f"Quote line {line_id} not found")
    return line


def _now() -> datetime:
    return datetime.now(timezone.utc)


def add_line(session: Session, proposal: Proposal, data: QuoteLineCreate) -> QuoteLine:
    """Snapshot the catalog item (when given), apply the request's overrides on top, and append at the end."""
    fields: dict = {"description": "", "unit": "each", "taxable": False, "deposit_included": True,
                    "unit_cost": None, "term_months": None}
    if data.item_id is not None:
        item = catalog.get_item(session, data.item_id)
        fields.update(
            name=item.name, description=item.description, kind=item.kind, unit=item.unit, billing=item.billing,
            unit_price=item.unit_price, unit_cost=item.unit_cost, taxable=item.taxable,
            term_months=item.default_term_months, deposit_included=item.deposit_included)
    for name in ("name", "description", "kind", "unit", "billing", "unit_price", "unit_cost", "taxable", "term_months",
                 "deposit_included"):
        value = getattr(data, name)
        if value is not None:
            fields[name] = value
    check_kind_billing(fields["kind"], fields["billing"])
    position = data.position
    if position is None:
        last = session.exec(select(func.max(QuoteLine.position)).where(QuoteLine.proposal_id == proposal.id)).one()
        position = 0 if last is None else last + 1
    fields["unit_price"] = catalog._money(fields["unit_price"])
    fields["unit_cost"] = catalog._money(fields["unit_cost"])
    line = QuoteLine(
        proposal_id=proposal.id, item_id=data.item_id, position=position, quantity=catalog._quantity(data.quantity),
        optional=data.optional, quantity_basis=data.quantity_basis, scope_ref=data.scope_ref, clin=data.clin, **fields)
    session.add(line)
    session.commit()
    session.refresh(line)
    return line


def update_line(session: Session, proposal: Proposal, line_id: UUID, data: QuoteLineUpdate) -> QuoteLine:
    line = _get_line(session, proposal, line_id)
    changes = data.model_dump(exclude_unset=True)
    check_kind_billing(changes.get("kind", line.kind), changes.get("billing", line.billing))
    for name in ("unit_price", "unit_cost"):
        if name in changes:
            changes[name] = catalog._money(changes[name])
    if "quantity" in changes:
        changes["quantity"] = catalog._quantity(changes["quantity"])
    for name, value in changes.items():
        setattr(line, name, value)
    line.updated_at = _now()
    session.add(line)
    session.commit()
    session.refresh(line)
    return line


def delete_line(session: Session, proposal: Proposal, line_id: UUID) -> None:
    session.delete(_get_line(session, proposal, line_id))
    session.commit()


def reorder(session: Session, proposal: Proposal, line_ids: list[UUID]) -> None:
    lines = {line.id: line for line in proposal.quote_lines}
    if len(line_ids) != len(set(line_ids)) or set(line_ids) != set(lines):
        raise ValueError("line_ids must name exactly this proposal's lines, each once")
    for position, line_id in enumerate(line_ids):
        lines[line_id].position = position
        session.add(lines[line_id])
    session.commit()


def set_terms(session: Session, proposal: Proposal, terms: QuoteTerms) -> None:
    proposal.quote_terms_json = terms.model_dump_json()
    session.add(proposal)
    session.commit()


def apply_offering(session: Session, proposal: Proposal) -> None:
    offering = session.get(Campaign, proposal.offering_id) if proposal.offering_id else None
    if offering is None:
        raise LookupError("This proposal has no offering")
    catalog.apply_offering_items(session, proposal, offering)
    session.commit()
