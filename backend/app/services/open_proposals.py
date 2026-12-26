"""The open proposals of a workspace as Home's wheel reads them (GET /dashboard/open-proposals), and the one price of a
proposal that the wheel, the dashboard and Home's totals all count (``price_of``, ``value_of``).

Open is Draft, Sent or Pending. Each row carries

* the price its quote page shows: ``quote.totals`` on the bound latest draft, with the offer while the client still has
  it, or the price that was accepted. Typed prices are the quote items, and a draft that hides its prices shows only the
  items with a price of their own. A Gov proposal has no quote items: its newest saved price counts;
* what it waits on: one rule (``waits_on``), so every screen gives the same answer;
* the day its wait counts from: a draft's last change, or the last time it was marked Sent (``proposal_send``). Without
  a saved sent day (a proposal sent before the table existed) the last change counts;
* for a draft, what the rule for its next step asks (``open_facts``), so a list names the same step as its page;
* whether a discovery link started it (``started_by_links``: ``sales_funnel_handoff`` has a row for each such proposal).

Nothing here filters by organization: the request's session does (app.core.tenancy), so another organization's
proposals, and another member's private drafts, are never read.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlmodel import Session, func, select

from app.models import Client, PricingModel, Proposal, ProposalSend, SalesFunnelHandoff
from app.schemas.dashboard import OpenProposal
from app.services import open_facts, quote
from app.services.commercial import (draft_hides_prices, draft_types_prices, earliest_open_day,
                                     estimate_hides_prices)
from app.services.estimates.store import TYPED_PRICE_TYPE, prices

LOGGER = logging.getLogger(__name__)

OPEN_STATUSES = ("draft", "sent", "pending")
# A writer run in one of these saved no draft (defaults_snapshot.UNDRAFTED_STATUSES).
_RUNNING, _FAILED = "running", "failed"


def offered(session: Session, proposal: Proposal) -> bool:
    """Whether the offer is what the client pays: the price that was accepted, else an offer that has not ended."""
    if not quote.has_offer(proposal):
        return False
    if proposal.acceptance is not None:
        return proposal.acceptance.price == "offer"
    ends_on = proposal.offer.ends_on if proposal.offer is not None else None
    return ends_on is None or ends_on >= earliest_open_day(session, proposal)


def worth(session: Session, proposal: Proposal, model_type: str, budget: float) -> float:
    """A saved price as the client pays it: the quote items where the person types the prices, and less the offer."""
    with_offer = offered(session, proposal)
    if model_type == TYPED_PRICE_TYPE:
        return float(quote.totals(proposal, None, offer=with_offer).contract_value)
    percent = quote.discount_percent(proposal, None) if with_offer else None
    return float(budget) if percent is None else float(quote.less(Decimal(str(budget)), percent))


def price_of(session: Session, proposal: Proposal, run=None) -> tuple[float, bool]:
    """(the contract value the proposal's quote page shows, whether its draft leaves prices out on purpose). `run` is
    the proposal's latest writer run, when the caller has it."""
    if proposal.proposal_template != "default":
        pricing = session.exec(prices(select(PricingModel).where(PricingModel.proposal_id == proposal.id))
                               .order_by(PricingModel.created_at.desc(), PricingModel.id.desc())).first()
        if pricing is None:
            return 0.0, False
        return (worth(session, proposal, pricing.model_type, pricing.total_project_budget),
                estimate_hides_prices(pricing))
    from app.services.proposal_writer_service import _latest_writer_run
    from app.services.quote_view import bound_latest_draft  # deferred: it reaches the writer and the engines

    run = run or _latest_writer_run(session, proposal.id)
    # A run that saved no draft has none to bind: the quote page reads it as no draft too, after a warning in the log.
    draft = bound_latest_draft(session, proposal) if run is not None and run.status not in (_RUNNING, _FAILED) else None
    value = quote.totals(proposal, draft, offer=offered(session, proposal)).contract_value
    # Typed prices are saved as hidden ones too, and they are no hidden price: the items are the price.
    return float(value), draft_hides_prices(draft) and not draft_types_prices(draft)


def readable_price(session: Session, proposal: Proposal, run=None) -> tuple[float, bool]:
    """price_of, or (0, False) for a proposal whose quote cannot be read: one such proposal must not take a page away."""
    try:
        return price_of(session, proposal, run)
    except Exception:
        LOGGER.warning("open_proposals.price_unreadable proposal=%s", proposal.id, exc_info=True)
        return 0.0, False


def value_of(session: Session, proposal: Proposal) -> float:
    """What a proposal counts for in every total and list, whatever its status: the contract value its quote shows, to
    the cent. The dashboard and Home's totals read it here, so they agree with the wheel and with the quote."""
    return round(readable_price(session, proposal)[0], 2)


def waits_on(session: Session, proposal: Proposal, run, price: float, left_out: bool) -> tuple[str, str | None, bool]:
    """(what the proposal waits on, the open question with needs_answer, whether the last write failed with
    needs_draft). `run` is the proposal's latest writer run. A sent or pending proposal waits on its status. For a draft
    the first that fits:

    1. being_written: a write job, a review or an answer pass is queued or running;
    2. needs_draft: there is no finished draft, or the last write failed;
    3. needs_price: the price is 0 and the draft does not leave prices out on purpose;
    4. needs_answer: the finished review left a question that is not answered, or answered and not applied;
    5. ready.
    """
    status = proposal.status or "draft"
    if status != "draft":
        return status, None, False
    from app.services import write_jobs
    from app.services.adversarial import dispatch, service as review

    if (write_jobs.job_active(session, proposal.id) or (run is not None and run.status == _RUNNING)
            or review.answers_running(session, proposal.id)):  # not the automatic review: nobody waits for it (17-54)
        return "being_written", None, False
    if run is None or run.status == _FAILED:
        return "needs_draft", None, run is not None
    if price <= 0 and not left_out:
        return "needs_price", None, False
    questions = dispatch.open_owner_questions(session, run)
    if questions:
        return "needs_answer", questions[0].get("summary") or None, False
    return "ready", None, False


def readable_wait(session: Session, proposal: Proposal, run, price: float, left_out: bool) -> tuple[str, str | None, bool]:
    """waits_on, or the plain status for a proposal whose review report or jobs cannot be read (an old record): one
    such proposal must not take the wheel away from every other one."""
    try:
        return waits_on(session, proposal, run, price, left_out)
    except Exception:
        LOGGER.warning("open_proposals.wait_unreadable proposal=%s", proposal.id, exc_info=True)
        status = proposal.status or "draft"
        return ("ready" if status == "draft" else status), None, False


def started_by_links(session: Session, proposals: list[Proposal]) -> set[UUID]:
    """Which of `proposals` a brief from a discovery link started. The handoffs are not scoped by the session, so only
    the proposals the session has already read are asked about."""
    if not proposals:
        return set()
    return set(session.exec(select(SalesFunnelHandoff.proposal_id)
                            .where(SalesFunnelHandoff.proposal_id.in_([proposal.id for proposal in proposals]))).all())


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _row(session: Session, proposal: Proposal, client: str, sent_at: datetime | None, from_link: bool) -> OpenProposal:
    from app.services.proposal_writer_service import _latest_writer_run

    run = _latest_writer_run(session, proposal.id)
    price, left_out = readable_price(session, proposal, run)
    status = proposal.status or "draft"
    need, question, failed = readable_wait(session, proposal, run, price, left_out)
    changed = _utc(proposal.updated_at)
    sent_at = _utc(sent_at) if sent_at is not None and status != "draft" else None
    return OpenProposal(
        id=proposal.id, client=client, title=proposal.title, project_name=proposal.project_name, status=status,
        waits_on=need, question=question, write_failed=failed, price=round(price, 2), prices_hidden=left_out,
        updated_at=changed, sent_at=sent_at, waiting_since=sent_at or changed, from_link=from_link,
        facts=open_facts.readable(session, proposal, run, need, price > 0 or left_out) if status == "draft" else None)


def list_open(session: Session) -> list[OpenProposal]:
    """Every open proposal the session can read, the last changed first."""
    status = func.coalesce(func.nullif(Proposal.status, ""), "draft")
    proposals = list(session.exec(select(Proposal).where(status.in_(OPEN_STATUSES))
                                  .order_by(Proposal.updated_at.desc(), Proposal.id)).all())
    if not proposals:
        return []
    names = dict(session.exec(select(Client.id, Client.company_name)
                              .where(Client.id.in_({proposal.client_id for proposal in proposals}))).all())
    sent: dict[UUID, datetime] = dict(session.exec(
        select(ProposalSend.proposal_id, func.max(ProposalSend.sent_at))
        .where(ProposalSend.proposal_id.in_([proposal.id for proposal in proposals]))
        .group_by(ProposalSend.proposal_id)).all())
    linked = started_by_links(session, proposals)
    return [_row(session, proposal, names.get(proposal.client_id) or "Unknown", sent.get(proposal.id), proposal.id in linked)
            for proposal in proposals]
