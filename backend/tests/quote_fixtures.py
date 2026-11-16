"""In-memory quote fixture shared by the quote math, render and export-check tests (no database)."""
from decimal import Decimal
from uuid import uuid4

from app.models.proposal import Proposal
from app.models.quote import QuoteLine
from app.schemas.payment_terms import PaymentTerms
from app.schemas.proposal_writer import PricingCostModel, ProposalDraft
from app.schemas.quote import QuoteTerms
from app.services import engagement


def quote_line(position: int, name: str, kind: str, billing: str, quantity: str, unit_price: str, *, proposal_id=None,
               unit: str = "each", **fields) -> QuoteLine:
    return QuoteLine(proposal_id=proposal_id or uuid4(), position=position, name=name, kind=kind, billing=billing,
                     unit=unit, quantity=Decimal(quantity), unit_price=Decimal(unit_price),
                     scope_ref=fields.pop("scope_ref", f"Scope of {name}"), **fields)


def all_keys(value) -> set[str]:
    """Every dict key anywhere in a parsed JSON structure (for "this key never appears" checks)."""
    if isinstance(value, dict):
        return set(value) | set().union(*(all_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(all_keys(v) for v in value))
    return set()


MONEY_FIELDS = ("quantity", "unit_price", "amount", "contract_value")


def pricing_model(**fields) -> PricingCostModel:
    base = dict(
        billing_rate=125, recommended_weekly_hours=15, weekly_burn=1875, timeline_weeks=2, total_hours=15.5, total_budget=1950,
        payment_terms=PaymentTerms(type="deposit_monthly", advance_percent=20),
        milestones=[dict(milestone="Discovery", scope="Map the estate", hours=10, estimate=1250),
                    dict(milestone="Build", scope="Build the platform", hours=5.5, estimate=700)],
    )
    return PricingCostModel(**{**base, **fields})


def draft_with(model: PricingCostModel | None, **fields) -> ProposalDraft:
    base = dict(overview_objectives="o", issues_you_face="i", solutions_that_define_success="s",
                scope_limitations=["Hosting is excluded."], pricing="p", executive_summary="e",
                adversarial_estimate_notes=[], pricing_model=model)
    return ProposalDraft(**{**base, **fields})


def bind_schedule(draft: ProposalDraft) -> ProposalDraft:
    """The draft with its real engagement schedule, as engagement_binding.bind leaves it."""
    schedule = engagement.from_pricing_model(draft.pricing_model, draft.pricing_model.payment_terms)
    return draft.model_copy(update={"engagement": {"schedule": schedule, "terms_text": ""}})


def mixed_quote(basis: str = "labor_only", period: str | None = None, bound: bool = True):
    """(proposal, draft): labor 1,950 at rate 125, deposit_monthly 20%, four stored lines and 12-month renewing terms."""
    proposal = Proposal(client_id=uuid4(), title="Mixed quote")
    lines = [
        quote_line(0, "Managed DevOps", "recurring_service", "monthly", "1", "2500.00", proposal_id=proposal.id),
        quote_line(1, "Firewall appliance", "physical_good", "one_time", "3", "499.99", proposal_id=proposal.id),
        quote_line(2, "Extended monitoring", "recurring_service", "monthly", "1", "300.00", proposal_id=proposal.id, optional=True),
        quote_line(3, "Log storage", "usage", "usage", "50", "0.40", proposal_id=proposal.id, unit="GB"),
    ]
    proposal.quote_lines = lines
    proposal.quote_terms_json = QuoteTerms(term_months=12, renewal="renew", deposit_basis=basis, deposit_period=period).model_dump_json()
    draft = draft_with(pricing_model())
    return proposal, bind_schedule(draft) if bound else draft
