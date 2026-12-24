"""Optional ongoing support priced as a yearly percentage of the total project price, paid monthly."""

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

from app.models import Proposal
from app.schemas.proposal_writer import PlanningDraft, ProposalDraft

CENT = Decimal("0.01")


@dataclass(frozen=True)
class SupportTerms:
    percent: Decimal
    total: Decimal
    annual: Decimal
    monthly: Decimal
    final_monthly: Decimal


def support_terms(proposal: Proposal | None, draft: ProposalDraft | None) -> SupportTerms | None:
    """None when the proposal has no support rate or the draft has no project total (planning drafts excluded)."""
    percent = proposal.support_annual_percent if proposal else None
    if not percent or draft is None or isinstance(draft, PlanningDraft) or draft.pricing_model is None:
        return None
    # The Pricing table shows the total in whole dollars ({:,.0f}, round half to even); price support on that figure.
    total = Decimal(str(draft.pricing_model.total_budget)).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    if total <= 0:
        return None
    rate = Decimal(str(percent))
    annual = (total * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    monthly = (annual / 12).quantize(CENT, rounding=ROUND_HALF_UP)
    return SupportTerms(rate, total, annual, monthly, annual - monthly * 11)


def _usd(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def _percent(rate: Decimal) -> str:
    return f"{rate.normalize():f}%"


def support_line(proposal: Proposal | None, *, hidden: bool = False) -> str:
    """The writer's support fact. `hidden`: the proposal shows no prices, so the percentage is left out."""
    percent = proposal.support_annual_percent if proposal else None
    if not percent:
        return "Ongoing support: not offered"
    if hidden:
        return "Ongoing support: offered as an option; the application states that its price will be agreed in writing"
    return f"Ongoing support: offered at {_percent(Decimal(str(percent)))} of the project price per year, as an option"


def _installments(terms: SupportTerms) -> str:
    text = f"paid in 12 monthly installments of {_usd(terms.monthly)}"
    if terms.final_monthly != terms.monthly:
        text += f" (the final installment is {_usd(terms.final_monthly)})"
    return text


def pricing_paragraph(terms: SupportTerms) -> str:
    from app.services.identity import in_export_voice

    return in_export_voice(
        f"Ongoing support (optional): Hoyack provides ongoing support and maintenance at "
        f"{_percent(terms.percent)} of the total project price per year: {_usd(terms.annual)} per year, {_installments(terms)}. "
        "Support is not included in the milestone prices and starts only when elected in writing."
    )


def sow_sentence(terms: SupportTerms) -> str:
    return (
        f"Client may elect ongoing support and maintenance at {_percent(terms.percent)} of the "
        f"total project price per year: {_usd(terms.annual)} per year, {_installments(terms)}. Support is provided under a "
        "separate support agreement as Section 2.3 requires and is not included in the milestone prices."
    )
