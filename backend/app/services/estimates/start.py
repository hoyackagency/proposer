"""The method a workspace starts with, and the copy of it that a plan is made with (17-14 sections 2, 5 and 6).

A new plan takes the firm's own hours a point, hours a week and allowance where the marked method sizes work in story
points. The copy is kept on the generation that wrote the plan, so a later change in Settings touches no plan that exists;
a plan without a copy was made with the server's hours a point and the run's own allowance, and keeps them."""

import json
from decimal import Decimal

from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from app.models import AgentRun, PlanningDocument, Proposal
from app.schemas.estimation_method import EstimationMethod
from app.schemas.org_settings import EstimationSettings

COPY = "estimation_method"  # in the input of the generation


def marked(estimation: EstimationSettings) -> EstimationMethod | None:
    """The method a person marked as the one to start with; None: nobody did, or the prices are typed."""
    return next((m for m in estimation.methods if m.key == estimation.default and not m.archived), None)


def marked_points(estimation: EstimationSettings) -> EstimationMethod | None:
    """The marked method where a plan can use it by itself: story points, with the hours a point filled in."""
    method = marked(estimation)
    if method is None or method.based_on != "story_points" or method.gives != "hours":
        return None
    return method if method.lines[0].rule == "each" and method.lines[0].value else None


def hours_a_point(method: EstimationMethod) -> Decimal:
    return method.lines[0].value


def for_new_plan(session: Session, proposal: Proposal) -> EstimationMethod | None:
    """The copy a plan is generated with. A proposal that has a plan already keeps the numbers of that plan. An AI speed-up
    is a person's choice on one proposal, so the copy leaves it out."""
    from app.services.settings_store import get_org_settings

    document = session.exec(select(PlanningDocument).where(PlanningDocument.proposal_id == proposal.id,
                                                           PlanningDocument.kind == "jira_plan")).first()
    if document is not None and document.versions:
        return of_plan(document)
    method = marked_points(get_org_settings(session, proposal).estimation)
    if method is None or method.ai is None or method.ai.included:
        return method
    return method.model_copy(update={"ai": None})


def of_plan(document: PlanningDocument | None) -> EstimationMethod | None:
    """The copy the plan was generated with, through every edit since; None: it was made without one."""
    session = object_session(document) if document is not None else None
    if session is None:
        return None
    for version in sorted(document.versions, key=lambda version: version.version, reverse=True):
        run = session.get(AgentRun, version.agent_run_id) if version.agent_run_id else None
        if run is not None:
            stored = json.loads(run.input_json or "{}").get(COPY)
            return EstimationMethod.model_validate(stored) if stored else None
    return None
