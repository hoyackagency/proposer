"""Features by plan (phase 3, plan 09: D-04, BILL-12, T-03-29, T-03-30; OD-2 of phase 11).

Adversarial review and graphical covers are included in Founder Edition and refused to Sales Rep. MCP access is in both
plans since spine migration 0031 took ``mcp_access`` off Sales Rep (OD-2): a plan that sets it to 0 (Sales Rep as 0023
made it, kept here as ``STARTER``) and plan ``none`` are what refuse it now. One module, ``app.core.plan_features``,
answers whether a workspace's plan allows a feature, from the plan in force (app.core.auth.organization_entitlement)
and never from the request. A refusal is HTTP 403 ``feature_not_in_plan``, or
HTTP 402 ``payment_required`` when the plan is ``none`` because a payment failed. Editing and exporting check nothing.

The review has two conditions, in this order: the plan includes it, then the workspace's review configuration is
enabled (its own stored one, or the platform default by plan of plan 08, ``ADVERSARIAL_DEFAULT_PLANS``, which the
tests switch on inside the test only and which ships empty).

The MCP half (an API key stops authenticating when the workspace is no longer entitled) and the key routes are in
tests/test_api_key_routes.py.

Fixtures are the ones of tests/test_review_default.py (plan of every workspace, the setting, sign-in on) and of
tests/test_adversarial.py (a proposal with a draft and a panel configuration).
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

import inspect
import json
import logging
from datetime import timedelta
from types import SimpleNamespace

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core import auth, plan_features
from app.core.config import get_settings
from app.core.plan_features import FeatureNotInPlan
from app.models import AgentConfig, Client, Proposal
from app.models.adversarial import ReviewDispatch, ReviewPanel
from app.models.visual import ProposalVisualCandidate, ProposalVisualRequest
from app.schemas.adversarial import StartReview
from app.services.adversarial import dispatch, service
from app.services.visuals import automatic, service as visuals
from tests.settings_fixtures import ACME, CLIENT_ORG
from tests.test_adversarial import FakeTransport, env, process_panel, reset, result  # noqa: F401
from tests.test_review_default import (  # noqa: F401  (fixtures and helpers)
    _new_draft, _workspace_without_a_stored_row, default_plans, plan_of, session, signed_in)
from tests.visual_fixtures import visual_api, visual_db  # noqa: F401

REVIEW, COVERS, MCP = "adversarial_reviews", "graphical_covers", "mcp_access"
FEATURES = (REVIEW, COVERS, MCP)

# What migration 0023 gave each plan: Sales Rep had the three features at 0, Founder has none of the keys. The 0023
# Sales Rep stays the shape of a plan that leaves all three out (since 0031 no plan sold leaves MCP out: SALES_REP).
STARTER = dict(key="starter", name="Sales Rep", limits={
    "proposal_generations_per_month": 5, "concurrent_generations": 1, REVIEW: 0, COVERS: 0, MCP: 0})
# Sales Rep as spine migration 0031 leaves it (OD-2): review and covers at 0, no `mcp_access` key, so MCP is included.
SALES_REP = dict(key="starter", name="Sales Rep", limits={
    "proposal_generations_per_month": 5, "concurrent_generations": 1, REVIEW: 0, COVERS: 0})
FOUNDER = dict(key="founder", name="Founder", limits={
    "proposal_generations_per_day": 5, "concurrent_generations": 1, "queue_priority": 1})
# Two plans with similar names that are not the same: `founders` is the older lifetime plan (a few existing
# customers), `founder` is Founder Edition. Neither has a feature key, so both keep every feature.
FOUNDERS_LEGACY_LIFETIME = dict(key="founders", name="Founders", limits={"proposal_generations_per_month": 50})
FREE_LEGACY = dict(key="free", name="Free", limits={"proposals_per_month": 3, "revisions_per_proposal": 3})
ENTERPRISE = dict(key="enterprise", name="Enterprise", limits={})
INTERNAL = dict(key="internal", name="Internal", limits={})
NONE = dict(key="none", name="No plan", limits={})


# --- the module: one place that answers -----------------------------------------------------------------------------

def test_sales_rep_since_0031_has_mcp_access_but_neither_review_nor_covers(plan_of):
    """OD-2: Sales Rep includes MCP; review and covers stay Founder Edition's."""
    plan_of(**SALES_REP)
    assert plan_features.allows(CLIENT_ORG, MCP) is True
    plan_features.require(CLIENT_ORG, MCP)  # does not raise
    assert plan_features.allows(CLIENT_ORG, REVIEW) is False
    assert plan_features.allows(CLIENT_ORG, COVERS) is False


@pytest.mark.parametrize("feature", FEATURES)
@pytest.mark.parametrize("plan", [FOUNDER, FOUNDERS_LEGACY_LIFETIME, FREE_LEGACY, ENTERPRISE, INTERNAL],
                         ids=lambda plan: plan["key"])
def test_a_plan_with_no_feature_key_keeps_the_feature(plan_of, plan, feature):
    plan_of(**plan)
    assert plan_features.allows(CLIENT_ORG, feature) is True
    plan_features.require(CLIENT_ORG, feature)  # does not raise


@pytest.mark.parametrize("feature", FEATURES)
def test_a_key_present_with_the_value_zero_refuses_the_feature(plan_of, feature):
    plan_of(**STARTER)
    assert plan_features.allows(CLIENT_ORG, feature) is False
    with pytest.raises(FeatureNotInPlan) as refused:
        plan_features.require(CLIENT_ORG, feature)
    assert (refused.value.status_code, refused.value.code) == (403, "feature_not_in_plan")
    detail = refused.value.detail()
    assert (detail["code"], detail["feature"], detail["plan"], detail["plan_name"]) == (
        "feature_not_in_plan", feature, "starter", "Sales Rep")
    assert "Sales Rep" in detail["message"]


def test_a_key_present_with_a_positive_value_allows_the_feature(plan_of):
    plan_of("custom", "Custom", {REVIEW: 1, COVERS: 3, MCP: 1})
    assert all(plan_features.allows(CLIENT_ORG, feature) for feature in FEATURES)


@pytest.mark.parametrize("feature", FEATURES)
def test_plan_none_refuses_every_feature(plan_of, feature):
    plan_of(**NONE, status=None)
    with pytest.raises(FeatureNotInPlan) as refused:
        plan_features.require(CLIENT_ORG, feature)
    assert (refused.value.status_code, refused.value.code) == (403, "feature_not_in_plan")


@pytest.mark.parametrize("status", ["past_due", "unpaid"])
@pytest.mark.parametrize("feature", FEATURES)
def test_plan_none_because_a_payment_failed_is_payment_required(plan_of, feature, status):
    plan_of(**NONE, status=status)
    with pytest.raises(FeatureNotInPlan) as refused:
        plan_features.require(CLIENT_ORG, feature)
    assert (refused.value.status_code, refused.value.code) == (402, "payment_required")
    assert refused.value.detail()["code"] == "payment_required"
    assert "Billing" in refused.value.detail()["message"]


def test_a_canceled_workspace_is_plan_none_and_not_a_payment_failure(plan_of):
    plan_of(**NONE, status="canceled")
    with pytest.raises(FeatureNotInPlan) as refused:
        plan_features.require(CLIENT_ORG, MCP)
    assert (refused.value.status_code, refused.value.code) == (403, "feature_not_in_plan")


def test_an_internal_workspace_keeps_every_feature_even_without_a_plan(plan_of):
    plan_of(**NONE, status=None)
    assert all(plan_features.allows(ACME, feature) for feature in FEATURES)  # ACME is internal in the suite's kinds


def test_with_sign_in_off_every_feature_is_allowed(plan_of, monkeypatch):
    plan_of(**STARTER)
    monkeypatch.setattr(auth, "enabled", lambda: False)
    assert all(plan_features.allows(CLIENT_ORG, feature) for feature in FEATURES)


def test_a_workspace_nothing_sets_a_plan_for_keeps_the_feature(monkeypatch):
    monkeypatch.setattr(auth, "organization_entitlement", lambda organization_id: None)  # core older than plans
    assert plan_features.allows(CLIENT_ORG, REVIEW) is True


def test_no_workspace_is_the_unscoped_case_and_allows(plan_of):
    plan_of(**STARTER)
    assert plan_features.allows(None, REVIEW) is True


def test_a_malformed_limit_refuses_and_is_said_once_without_the_workspace(plan_of, caplog):
    plan_of("odd", "Odd", {REVIEW: "yes"})
    with caplog.at_level(logging.WARNING, logger="app.core.plan_features"):
        assert plan_features.allows(CLIENT_ORG, REVIEW) is False
        assert plan_features.allows(CLIENT_ORG, REVIEW) is False
    warnings = [record for record in caplog.records if "plan_features" in record.getMessage()]
    assert len(warnings) == 1 and str(CLIENT_ORG) not in warnings[0].getMessage()


def test_an_unknown_feature_is_a_programming_error_not_a_refusal(plan_of):
    plan_of(**STARTER)
    with pytest.raises(KeyError):
        plan_features.allows(CLIENT_ORG, "free_lunch")


def test_the_answer_takes_only_a_workspace_and_a_feature_never_a_request():
    """T-03-30: nothing a request carries can say what the plan includes."""
    assert list(inspect.signature(plan_features.allows).parameters) == ["organization_id", "feature"]
    assert list(inspect.signature(plan_features.require).parameters) == ["organization_id", "feature"]


# --- a workspace of the suite: its proposal and its panel configuration --------------------------------------------

def _into(engine, pid, organization, *, config: bool):
    """The env fixture's proposal, moved into ``organization``; its panel configuration row goes with it (``config``)
    or is removed (a workspace with no configuration of its own)."""
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        client = s.get(Client, proposal.client_id)
        client.organization_id = proposal.organization_id = organization
        for row in s.exec(select(AgentConfig)).all():
            if config:
                row.organization_id = organization
                s.add(row)
            else:
                s.delete(row)
        s.commit()


def _no_configuration_rows(engine) -> bool:
    with Session(engine) as s:
        return s.exec(select(AgentConfig)).all() == []


@pytest.fixture
def http(env):
    """The app on the env engine, with the caller dependency answered (sign-in is on for the plan, not for a token)."""
    from app.core.db import get_session
    from app.main import app

    engine, _ = env

    def sessions():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = sessions
    app.dependency_overrides[auth.require_caller] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.clear()


def _review_url(pid) -> str:
    return f"/api/v1/proposals/{pid}/adversarial-reviews"


# --- adversarial review: the manual start ---------------------------------------------------------------------------

def test_a_manual_review_on_a_sales_rep_workspace_is_refused_403_and_makes_no_panel(env, plan_of, http):
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)  # even an enabled configuration of its own does not help
    plan_of(**STARTER)

    refused = http.post(_review_url(pid), json={})

    assert refused.status_code == 403, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["feature"]) == ("feature_not_in_plan", REVIEW)
    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []


def test_a_manual_review_on_a_founder_workspace_is_admitted_under_the_existing_rules(env, plan_of, http):
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**FOUNDER)

    admitted = http.post(_review_url(pid), json={})

    assert admitted.status_code == 202, admitted.text
    again = http.post(_review_url(pid), json={})  # the existing rule: one review at a time
    assert again.status_code == 409 and isinstance(again.json()["detail"], str)


def test_a_failed_payment_refuses_a_manual_review_with_payment_required(env, plan_of, http):
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**NONE, status="past_due")

    refused = http.post(_review_url(pid), json={})

    assert refused.status_code == 402, refused.text
    assert refused.json()["detail"]["code"] == "payment_required"


def test_a_request_cannot_say_what_its_plan_includes(env, plan_of, http):
    """T-03-30: a query, a header or a body field naming a plan or a feature changes nothing."""
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**STARTER)

    refused = http.post(
        _review_url(pid) + "?plan=founder&feature=adversarial_reviews&adversarial_reviews=1", json={},
        headers={"X-Plan": "founder", "X-Feature": REVIEW, "X-Organization-Id": str(ACME)})

    assert refused.status_code == 403
    assert refused.json()["detail"]["plan"] == "starter"


def test_the_plan_gate_comes_before_the_configuration(env, plan_of):
    """A Sales Rep workspace whose review is disabled is told its plan lacks review, not that it is disabled."""
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=False)
    plan_of(**STARTER)
    with Session(engine) as s, pytest.raises(FeatureNotInPlan):
        service.start(s, pid, StartReview())
    plan_of(**FOUNDER)
    with Session(engine) as s, pytest.raises(ValueError, match="Adversarial review is disabled"):
        service.start(s, pid, StartReview())


def test_private_drafts_are_still_refused_as_before(env, plan_of):
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**FOUNDER)
    member = uuid4()
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        client = s.get(Client, proposal.client_id)
        client.membership_id = proposal.membership_id = member
        s.add(client)
        s.add(proposal)
        s.commit()
    with Session(engine) as s, pytest.raises(ValueError, match="unavailable for private drafts"):
        service.start(s, pid, StartReview())


# --- adversarial review: the automatic path (D-04 enablement) -------------------------------------------------------

def test_enablement_a_new_draft_of_a_founder_workspace_with_no_configuration_is_queued_for_review(
        env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    default_plans("founder")
    assert _no_configuration_rows(engine)
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        [panel] = [p for p in s.exec(select(ReviewPanel)).all() if p.base_run_id == run_id]
        assert panel.proposal_id == pid and s.get(ReviewDispatch, run_id).status != "disabled"
    assert _no_configuration_rows(engine)  # the default is read, never stored


def test_enablement_a_manual_start_is_admitted_for_a_founder_workspace_with_no_configuration(
        env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    default_plans("founder")
    assert _no_configuration_rows(engine)

    with Session(engine) as s:
        assert service.start(s, pid, StartReview()) is not None

    assert _no_configuration_rows(engine)


def test_enablement_with_the_setting_empty_the_same_draft_is_settled_as_disabled(env, plan_of):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"
        with pytest.raises(ValueError, match="Adversarial review is disabled"):
            service.start(s, pid, StartReview())
    assert _no_configuration_rows(engine)


def test_a_starter_workspace_is_never_requested_a_review_whatever_the_setting_says(env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**STARTER)
    default_plans("founder,starter")
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"  # the status a disabled review gets (plan 08's test)
        with pytest.raises(FeatureNotInPlan):
            service.start(s, pid, StartReview())
    assert FakeTransport.calls == []  # no reviewer was called


def test_an_internal_workspace_is_unchanged_by_the_setting(env, plan_of, default_plans):
    """Internal: enabled only by its own stored configuration, never by the default."""
    engine, pid = env
    plan_of(**INTERNAL)
    default_plans("founder,internal")
    _into(engine, pid, ACME, config=False)
    run_id = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)
    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"  # no stored configuration: the default never applies

    from app.schemas.adversarial import PanelConfig

    with Session(engine) as s:
        s.add(AgentConfig(name="Panel", agent_key="proposal_adversarial_panel", organization_id=ACME,
                          settings_json=PanelConfig(enabled=True).model_dump_json()))
        s.commit()
    later = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)
    with Session(engine) as s:
        [panel] = s.exec(select(ReviewPanel)).all()
        assert panel.base_run_id == later  # its own configuration enabled it


def test_a_founder_workspace_that_had_the_default_and_is_downgraded_gets_no_review_for_its_next_draft(
        env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    default_plans("founder")
    first = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)
    with Session(engine) as s:
        assert [p.base_run_id for p in s.exec(select(ReviewPanel)).all()] == [first]

    plan_of(**STARTER)  # the plan changes
    second = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert [p.base_run_id for p in s.exec(select(ReviewPanel)).all()] == [first]  # none for the next draft
        assert s.get(ReviewDispatch, second).status == "disabled"


def test_dispatch_settles_a_pending_review_of_a_workspace_that_is_no_longer_entitled(env, plan_of):
    """A workspace with a configuration of its own, queued while it was Founder, downgraded before the worker ran."""
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**FOUNDER)
    run_id = _new_draft(engine, pid)
    plan_of(**STARTER)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"
        assert s.get(ReviewDispatch, run_id).error == dispatch.DISABLED_NOTE


def test_the_read_model_of_a_sales_rep_workspace_says_review_is_off_for_it(env, plan_of):
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**STARTER)
    run_id = _new_draft(engine, pid)
    with Session(engine) as s:
        status = dispatch.automatic_result(s, pid, run_id)
    assert (status["status"], status["automatic_enabled"], status["manual_review_enabled"]) == ("disabled", False, False)
    plan_of(**FOUNDER)
    with Session(engine) as s:
        status = dispatch.automatic_result(s, pid, run_id)
    assert (status["status"], status["automatic_enabled"], status["manual_review_enabled"]) == ("queued", True, True)


@pytest.mark.parametrize("own_configuration", [True, False], ids=["own configuration", "platform default"])
def test_a_review_in_progress_completes_when_the_workspace_changes_plan(
        env, plan_of, default_plans, own_configuration):
    """BILL-12 adjacency: work already admitted finishes; the next request is judged by the new plan."""
    engine, pid = env
    if own_configuration:
        _into(engine, pid, CLIENT_ORG, config=True)
    else:
        _workspace_without_a_stored_row(engine, pid)
        default_plans("founder")
    plan_of(**FOUNDER)
    with Session(engine) as s:
        panel = service.start(s, pid, StartReview()).id

    plan_of(**STARTER)  # downgraded while the review waits for its worker
    process_panel(engine, panel, FakeTransport)

    data = result((engine, pid), panel)
    assert data["status"] == "completed", data.get("error")
    assert len(FakeTransport.calls) == 16
    with Session(engine) as s, pytest.raises(FeatureNotInPlan):  # and the next request is judged by the new plan
        service.start(s, pid, StartReview())


def test_a_stored_configuration_change_still_stops_a_panel_after_the_fix(env, plan_of):
    """The live check keeps its other job: an operator's change of a stored configuration stops a queued panel."""
    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    plan_of(**FOUNDER)
    with Session(engine) as s:
        panel = service.start(s, pid, StartReview()).id
        row = s.exec(select(AgentConfig)).first()
        row.settings_json = json.dumps({**json.loads(row.settings_json), "enabled": False})
        s.add(row)
        s.commit()
    process_panel(engine, panel, FakeTransport)
    assert result((engine, pid), panel)["status"] == "failed" and not FakeTransport.calls


def _second_workspace(engine, pid, organization):
    """A proposal of ``organization`` with a draft and an enabled configuration of its own, like the env fixture's."""
    from app.models import AgentRun
    from app.schemas.adversarial import PanelConfig

    with Session(engine) as s:
        old = s.exec(select(AgentRun).where(AgentRun.proposal_id == pid)).first()
        client = Client(company_name="Other (synthetic)", organization_id=organization)
        s.add(client)
        s.flush()
        proposal = Proposal(client_id=client.id, title="Other", msa_template="none", organization_id=organization)
        s.add(proposal)
        s.flush()
        s.add(AgentConfig(name="Panel", agent_key="proposal_adversarial_panel", organization_id=organization,
                          settings_json=PanelConfig(enabled=True).model_dump_json()))
        s.commit()
        return proposal.id, old.output_json


def test_a_refused_draft_takes_no_place_in_the_review_queue(env, plan_of, monkeypatch):
    """BILL-12 ordering: the plan is judged before a review is queued, so a Sales Rep draft between two Founder
    drafts is settled and the Founder ones keep their order."""
    from app.models import AgentRun

    engine, pid = env
    _into(engine, pid, CLIENT_ORG, config=True)
    sales_rep = uuid4()  # an organization the suite's kinds do not know: not internal
    other_pid, output = _second_workspace(engine, pid, sales_rep)
    plans = {CLIENT_ORG: FOUNDER, sales_rep: STARTER}
    from app.core.auth import EntitledPlan

    monkeypatch.setattr(auth, "organization_entitlement", lambda organization_id: EntitledPlan(
        status="active", subscription_status="active", **plans[organization_id]))
    with Session(engine) as s:
        refused = AgentRun(proposal_id=other_pid, agent_name="proposal_writer", output_json=output)
        s.add(refused)
        s.commit()
        refused_id = refused.id
    founder_draft = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        panels = s.exec(select(ReviewPanel)).all()
        assert [(p.proposal_id, p.base_run_id) for p in panels] == [(pid, founder_draft)]
        assert s.get(ReviewDispatch, refused_id).status == "disabled"


# --- graphical covers -------------------------------------------------------------------------------------------------

SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."


@pytest.fixture
def covers(visual_api, plan_of):
    """The visuals fixture's standard proposal, in a client workspace, with the caller dependency answered."""
    from app.main import app

    session, proposal = visual_api.session, visual_api.proposal
    client = session.get(Client, proposal.client_id)
    client.organization_id = proposal.organization_id = CLIENT_ORG
    session.add(client)
    session.add(proposal)
    session.commit()
    app.dependency_overrides[auth.require_caller] = lambda: None  # cleared with the others by visual_api
    return visual_api


def _nothing_queued(covers) -> bool:
    return (covers.session.exec(select(ProposalVisualRequest)).all() == []
            and covers.session.exec(select(ProposalVisualCandidate)).all() == [])


@pytest.mark.parametrize("path, body", [("generate", None), ("cover/regenerate", {"scene": SCENE}),
                                        ("cover/retry", {"scene": SCENE})])
def test_cover_generation_on_a_sales_rep_workspace_is_refused_403_and_queues_nothing(covers, plan_of, path, body):
    plan_of(**STARTER)

    refused = covers.http.post(f"/api/v1/proposals/{covers.proposal.id}/visuals/{path}", json=body)

    assert refused.status_code == 403, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["feature"]) == ("feature_not_in_plan", COVERS)
    covers.session.rollback()
    assert _nothing_queued(covers)


def test_cover_generation_on_a_founder_workspace_is_admitted(covers, plan_of):
    plan_of(**FOUNDER)
    base = f"/api/v1/proposals/{covers.proposal.id}/visuals"
    assert covers.http.post(base + "/generate").status_code == 200


def test_cover_regeneration_on_a_founder_workspace_is_admitted_under_the_existing_rules(covers, plan_of):
    plan_of(**FOUNDER)
    base = f"/api/v1/proposals/{covers.proposal.id}/visuals"
    assert covers.http.post(base + "/cover/regenerate", json={"scene": SCENE}).status_code == 200
    assert covers.session.exec(select(ProposalVisualCandidate)).all()
    retried = covers.http.post(base + "/cover/retry", json={"scene": SCENE})
    assert retried.status_code == 409 and isinstance(retried.json()["detail"], str)  # the batch in flight, not the plan


def test_a_payment_failure_refuses_cover_generation_with_payment_required(covers, plan_of):
    plan_of(**NONE, status="past_due")
    refused = covers.http.post(f"/api/v1/proposals/{covers.proposal.id}/visuals/generate")
    assert refused.status_code == 402 and refused.json()["detail"]["code"] == "payment_required"


@pytest.mark.parametrize("plan", [FOUNDERS_LEGACY_LIFETIME, INTERNAL, FREE_LEGACY, ENTERPRISE], ids=lambda p: p["key"])
def test_a_legacy_or_internal_workspace_keeps_covers(covers, plan_of, plan):
    plan_of(**plan)
    assert covers.http.post(f"/api/v1/proposals/{covers.proposal.id}/visuals/generate").status_code == 200


def test_the_service_entry_points_refuse_before_queueing_anything(covers, plan_of):
    plan_of(**STARTER)
    with pytest.raises(FeatureNotInPlan):
        visuals.start_generation(covers.session, covers.proposal)
    with pytest.raises(FeatureNotInPlan):
        visuals.regenerate(covers.session, covers.proposal, "cover", SCENE)
    with pytest.raises(FeatureNotInPlan):
        visuals.retry_cover(covers.session, covers.proposal, scene=SCENE)
    covers.session.rollback()
    assert _nothing_queued(covers)


def test_picking_and_editing_a_cover_stay_open_on_a_sales_rep_workspace(covers, plan_of):
    """Only paid image generation is a Founder feature; reading and choosing among what exists are not."""
    plan_of(**STARTER)
    base = f"/api/v1/proposals/{covers.proposal.id}/visuals"
    assert covers.http.get(base).status_code == 200
    assert covers.http.put(base + "/cover", json={"skipped": True}).status_code == 200


def test_the_automatic_cover_queue_skips_a_sales_rep_workspace_and_its_export_is_not_held(covers, plan_of, monkeypatch):
    plan_of(**STARTER)
    monkeypatch.setattr(get_settings(), "visuals_auto_cover_since", covers.proposal.created_at - timedelta(seconds=1))
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", True)
    monkeypatch.setattr(visuals, "judge_eligible", lambda *args: True)

    automatic.queue_one(covers.engine)

    covers.session.rollback()
    assert _nothing_queued(covers)  # no cover was queued, and the loop did not stop on a refusal
    assert automatic.export_hold(covers.session, covers.proposal) is None  # exporting works on both plans

    plan_of(**FOUNDER)
    assert automatic.export_hold(covers.session, covers.proposal) == "cover generation pending"
    automatic.queue_one(covers.engine)
    assert len(covers.session.exec(select(ProposalVisualRequest)).all()) == 1


def test_the_automatic_cover_queue_asks_the_plan_once_per_workspace_and_pass(covers, plan_of, monkeypatch):
    plan_of(**STARTER)
    monkeypatch.setattr(get_settings(), "visuals_auto_cover_since", covers.proposal.created_at - timedelta(seconds=1))
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", True)
    monkeypatch.setattr(visuals, "judge_eligible", lambda *args: True)
    from tests.visual_fixtures import seed_standard

    for _ in range(3):  # three more proposals of the same workspace
        other = seed_standard(covers.session)
        client = covers.session.get(Client, other.client_id)
        client.organization_id = other.organization_id = CLIENT_ORG
        covers.session.add(client)
        covers.session.add(other)
    covers.session.commit()
    asked = []
    original = plan_features.allows
    monkeypatch.setattr(plan_features, "allows", lambda organization_id, feature: asked.append(organization_id)
                        or original(organization_id, feature))

    automatic.queue_one(covers.engine)

    assert asked.count(CLIENT_ORG) == 1


# --- editing and exporting check no plan feature ---------------------------------------------------------------------

def test_editing_and_exporting_work_on_a_sales_rep_workspace_with_no_plan_check(covers, plan_of, monkeypatch):
    plan_of(**STARTER)
    calls = []
    monkeypatch.setattr(plan_features, "allows", lambda *args: calls.append(args) or True)
    monkeypatch.setattr(plan_features, "require", lambda *args: calls.append(args))
    pid = covers.proposal.id

    edited = covers.http.patch(f"/api/v1/proposals/{pid}/agents/draft", json={"executive_summary": "Owner edit."})
    exported = covers.http.post(f"/api/v1/proposals/{pid}/documents/markdown")

    assert edited.status_code == 200, edited.text
    assert exported.status_code == 200, exported.text
    assert calls == []  # neither route asked what the plan includes


def test_the_routes_that_edit_and_export_do_not_import_the_feature_check():
    import app.api.routes.documents as documents
    import app.api.routes.proposals as proposals

    for module in (documents, proposals):
        assert "plan_features" not in inspect.getsource(module), module.__name__
