"""What the one rule for a proposal's next step asks about a draft (the web app's next-step.ts), for a row of the open
proposals. The proposal's page reads the same from its own routes, so a list and the page name the same step. Each fact
comes from the function behind that route, and only the facts that matter for what the draft waits on are read."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlmodel import Session

from app.core import plan_features
from app.core.config import get_settings
from app.models import AgentRun, Proposal
from app.schemas.dashboard import OpenFacts
from app.services import quote

LOGGER = logging.getLogger(__name__)


def readable(session: Session, proposal: Proposal, run: AgentRun | None, need: str, priced: bool) -> OpenFacts | None:
    """The facts of a draft that waits on `need`, or None where they cannot be read: the list then says what it knows."""
    try:
        if need == "being_written":
            from app.services.adversarial.service import answers_running

            return OpenFacts(checking=bool(answers_running(session, proposal.id)))  # the automatic review is not waited for (17-54)
        if need == "needs_draft":
            return OpenFacts(has_brief=has_brief(session, proposal), open_questions=open_questions(session, proposal))
        questions, to_apply = review(session, run)
        standard = proposal.proposal_template == "default"  # a formal bid has no quote items, no cover and its own prices
        return OpenFacts(
            draft_ids=priced_alike(run) if standard else [], price=price(session, proposal, priced) if standard else "ok",
            items_to_check=items_to_check(proposal) if standard else 0, cover=cover(session, proposal) if standard else "ok",
            review_questions=questions, answers_to_apply=to_apply, file=file(session, proposal, run))
    except Exception:
        LOGGER.warning("open_facts.unreadable proposal=%s", proposal.id, exc_info=True)
        return None


def has_brief(session: Session, proposal: Proposal) -> bool:
    from app.services.proposal_sources import list_sources

    rows = list_sources(session, proposal.id)
    replaced = {row.supersedes_id for row in rows}
    return any(row.selected and not row.archived and row.id not in replaced for row in rows)


def open_questions(session: Session, proposal: Proposal) -> int:
    from app.services.industries import questions
    from app.services.industries.resolve import kind_of_work

    industry = kind_of_work(session, proposal).industry
    asked = questions.asked(session, proposal, industry) if industry is not None else []
    return sum(1 for item in asked if item.needed and not item.does_not_apply and not item.answer.strip())


def priced_alike(run: AgentRun) -> list:
    """The draft, and those it has the prices of: a review and its answers change the text, never the prices."""
    from app.services.proposal_writer_service import _loads_dict

    data = _loads_dict(run.input_json)
    before = [data.get("master_revision_of"), data.get("regenerated_from_run_id") if data.get("answers_pass_of") else None]
    return [run.id, *(each for each in before if each)]


def price(session: Session, proposal: Proposal, priced: bool) -> str:
    from app.services.estimates.choice import way_of

    way = way_of(session, proposal)[0]
    if way is None:
        return "unset"
    # A whole price given away is a price: the offer says so.
    if not (priced or way == "hidden" or quote.has_offer(proposal)):
        return "missing"
    from app.services.quote_view import bound_latest_draft

    # The brief can say how long, and only the draft knows that: it is read where nothing else has said it.
    return "term" if quote.terms_open(proposal, None) and quote.terms_open(proposal, bound_latest_draft(session, proposal)) else "ok"


def items_to_check(proposal: Proposal) -> int:
    from app.services.quote_quantity import check_quantity

    return sum(1 for line in proposal.quote_lines if check_quantity(line))


def cover(session: Session, proposal: Proposal) -> str:
    from app.services.visuals import service

    if not service.applies(session, proposal, service.standard_draft(session, proposal)):
        return "ok"
    status = service.statuses(session, proposal.id)[service.JUDGE_SLOT]
    if status in ("approved", "skipped"):
        return "ok"
    choice = service.latest_judgement(session, proposal.id, service.JUDGE_SLOT)
    if (status == "generating" or service.active_request(session, proposal.id) is not None
            or choice is not None and choice.status in ("pending", "running")):
        return "making"
    if status == "choose":
        return "choose"
    # Nobody is led to a button that does nothing.
    if not get_settings().visuals_worker_enabled or not plan_features.allows(proposal.organization_id, plan_features.COVERS):
        return "ok"
    return "failed" if status == "failed" else "missing"


def review(session: Session, run: AgentRun) -> tuple[int, int]:
    """(the questions of the review without an answer, the answers that can be applied now)."""
    from app.services.adversarial import answers, dispatch, service

    waiting = dispatch.open_owner_questions(session, run)
    unanswered = sum(1 for item in waiting if item["answer_status"] == "unanswered" and item.get("cluster_key"))
    if len(waiting) == unanswered:
        return unanswered, 0
    panel = service.panel_for_run(session, run)[0] or service.review_before_prices(session, run)
    read = answers.state(session, panel)
    return unanswered, len(answers.pending(session, panel, read)) if answers.blocker(session, panel, read) is None else 0


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def file(session: Session, proposal: Proposal, run: AgentRun) -> str:
    from app.services.quote_view import file_has_old_prices, newest_file
    from app.services.visuals.placement import file_has_old_cover

    newest = newest_file(session, proposal.id)
    if newest is None:
        return "none"
    if run.completed_at is not None and _utc(run.completed_at) > _utc(newest.created_at):
        return "old"
    if proposal.proposal_template != "default":
        return "ready"
    if file_has_old_prices(session, proposal):
        return "repriced"
    return "recovered" if file_has_old_cover(session, proposal) else "ready"
