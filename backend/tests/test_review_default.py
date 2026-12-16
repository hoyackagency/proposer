"""The platform default review configuration by plan (phase 3, plan 08: D-04, BILL-12, research Pattern 8, A11).

Founder Edition includes adversarial reviews, but a review configuration is enabled only through an operator route that
customer workspaces cannot reach, and a workspace with no stored configuration is disabled. ``ADVERSARIAL_DEFAULT_PLANS``
(setting ``adversarial_default_plans``, a comma-separated list of plan keys, empty by default) is the route: a workspace
with no stored configuration, that is not internal, and whose plan in force is named in it and includes review, gets an
enabled default configuration (app.services.adversarial.store.config). Everything else is today's disabled default, and
a stored configuration always wins. The setting ships empty; nothing here switches review on anywhere.

The first test, written before any code changed, pins today's behavior with the setting empty.
"""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from __future__ import annotations

import json
import logging
from uuid import uuid4

import pytest
from sqlmodel import Session, select

from app.core import auth
from app.core.auth import EntitledPlan
from app.core.config import Settings, get_settings
from app.models import AgentConfig, AgentRun, Client, Proposal
from app.models.adversarial import ReviewDispatch, ReviewPanel
from app.schemas.adversarial import PanelConfig, StartReview
from app.services.adversarial import dispatch, service, store
from tests.settings_fixtures import ACME, CLIENT_ORG
from tests.test_adversarial import env, FakeTransport, reset, writer, WRITER_CALLS  # noqa: F401

FOUNDER = dict(key="founder", name="Founder",
               limits={"proposal_generations_per_day": 5, "concurrent_generations": 1, "queue_priority": 1})
STARTER = dict(key="starter", name="Sales Rep",
               limits={"proposal_generations_per_month": 5, "concurrent_generations": 1, "adversarial_reviews": 0})
FOUNDERS = dict(key="founders", name="Founders", limits={"proposal_generations_per_month": 50})  # the legacy lifetime plan
NONE = dict(key="none", name="No plan", limits={})


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    """Sign-in is on (app.core.auth.enabled), so ``is_internal`` reads the workspace's kind: tests.settings_fixtures.KINDS
    says ACME is internal and CLIENT_ORG a client, as the conftest fake of ``organization_kind`` answers."""
    monkeypatch.setattr(auth, "enabled", lambda: True)


@pytest.fixture
def plan_of(monkeypatch):
    """``plan_of(**plan)`` puts every workspace on that plan; the reader is app.core.auth.organization_entitlement."""
    def put(key: str, name: str, limits: dict, status: str | None = "active"):
        plan = EntitledPlan(key=key, name=name, limits=limits, status=status, subscription_status=status)
        monkeypatch.setattr(auth, "organization_entitlement", lambda organization_id: plan)
        return plan

    return put


@pytest.fixture
def default_plans(monkeypatch):
    """``default_plans("founder")`` sets the platform setting for the test."""
    def put(value: str) -> None:
        monkeypatch.setattr(get_settings(), "adversarial_default_plans", value)

    return put


@pytest.fixture
def session(isolated_global_engine):
    import app.core.db as db

    with Session(db.engine) as item:
        yield item


def _stored(session, organization, **settings) -> PanelConfig:
    cfg = PanelConfig(**settings)
    session.add(AgentConfig(name="Panel", agent_key="proposal_adversarial_panel", organization_id=organization,
                            settings_json=cfg.model_dump_json()))
    session.commit()
    return cfg


# --- today's behavior, written before any code changed ----------------------------------------------------------------

def test_with_the_setting_empty_a_founder_workspace_without_a_stored_row_is_disabled(session, plan_of):
    plan_of(**FOUNDER)
    cfg = store.config(session, CLIENT_ORG)
    assert cfg.enabled is False
    assert cfg == store.refresh_expected_models(PanelConfig())  # exactly today's default


def test_the_setting_ships_empty():
    assert Settings.model_fields["adversarial_default_plans"].default == ""


# --- the default by plan ----------------------------------------------------------------------------------------------

def test_with_the_setting_naming_founder_a_founder_workspace_without_a_stored_row_is_enabled(session, plan_of,
                                                                                            default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")

    cfg = store.config(session, CLIENT_ORG)

    assert cfg.enabled is True and cfg.auto_review_on_draft is True
    assert cfg == store.refresh_expected_models(PanelConfig(enabled=True))  # the default reviewers, from the manifest
    assert len(cfg.reviewers) == 16


def test_reading_the_default_never_stores_a_row(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")

    store.config(session, CLIENT_ORG)
    store.config(session, CLIENT_ORG)

    assert session.exec(select(AgentConfig)).all() == []


def test_a_stored_row_that_disables_review_wins_over_the_default(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")
    _stored(session, CLIENT_ORG, enabled=False)

    assert store.config(session, CLIENT_ORG).enabled is False


def test_a_stored_enabled_row_is_returned_unchanged(session, plan_of, default_plans):
    plan_of(**STARTER)  # whatever the plan says: the workspace's own configuration is its own
    default_plans("founder")
    stored = _stored(session, CLIENT_ORG, enabled=True, auto_review_on_draft=False, token_budget=2000000)

    cfg = store.config(session, CLIENT_ORG)

    assert (cfg.enabled, cfg.auto_review_on_draft, cfg.token_budget) == (True, False, 2000000)
    assert cfg == store.refresh_expected_models(stored)
    assert len(session.exec(select(AgentConfig)).all()) == 1  # not rewritten


def test_the_default_does_not_reach_a_workspace_with_a_stored_row_of_another_workspace(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")
    _stored(session, uuid4(), enabled=False)  # somebody else's row says nothing about this workspace

    assert store.config(session, CLIENT_ORG).enabled is True


@pytest.mark.parametrize("setting, plan, why", [
    ("founder", FOUNDERS, "the legacy lifetime plan `founders` is not `founder`"),
    ("founder", STARTER, "a plan not named in the setting"),
    ("starter", STARTER, "named, but its adversarial_reviews limit is 0"),
    ("founder,starter", STARTER, "named among others, adversarial_reviews 0"),
    ("founder", NONE, "the plan none"),
    ("none,founder", NONE, "the plan none, even when the setting names it"),
    ("founder", dict(key="Founder", name="Founder", limits={}), "an exact match, not a case-folded one"),
    ("found", FOUNDER, "a prefix is not a match"),
])
def test_the_default_is_matched_on_the_exact_plan_key_and_its_review_limit(session, plan_of, default_plans, setting, plan,
                                                                            why):
    plan_of(**plan)
    default_plans(setting)

    assert store.config(session, CLIENT_ORG).enabled is False, why


@pytest.mark.parametrize("status", ["past_due", "unpaid", None])
def test_a_workspace_whose_plan_in_force_is_none_stays_disabled_whatever_the_setting_says(session, plan_of, default_plans,
                                                                                         status):
    plan_of("none", "No plan", {}, status)  # no subscription, or a failed payment: core.organization_entitlement says none
    default_plans("none,founder,starter,founders")

    assert store.config(session, CLIENT_ORG).enabled is False


def test_a_founder_plan_that_names_review_with_a_positive_limit_is_enabled(session, plan_of, default_plans):
    plan_of("founder", "Founder", {**FOUNDER["limits"], "adversarial_reviews": 20})
    default_plans("founder")

    assert store.config(session, CLIENT_ORG).enabled is True


def test_an_internal_workspace_never_gets_the_default(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")

    assert store.config(session, ACME).enabled is False  # internal: no stored row, no default
    _stored(session, ACME, enabled=True)
    assert store.config(session, ACME).enabled is True  # its own row, as before


def test_a_workspace_of_unknown_kind_is_not_given_the_default_unless_the_plan_says_so(session, plan_of, default_plans):
    """The kind is not what grants it: an unknown workspace on the Founder plan is a customer workspace."""
    plan_of(**FOUNDER)
    default_plans("founder")

    assert store.config(session, uuid4()).enabled is True


def test_a_call_without_a_workspace_behaves_as_today(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("founder")

    assert store.config(session).enabled is False  # the operator routes
    assert store.config(session, None).enabled is False


def test_with_sign_in_off_nothing_is_enabled_by_default(session, plan_of, default_plans, monkeypatch):
    monkeypatch.setattr(auth, "enabled", lambda: False)
    plan_of(**FOUNDER)
    default_plans("founder")

    assert store.config(session, CLIENT_ORG).enabled is False


# --- the setting ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value, expected", [
    ("", frozenset()),
    ("   ", frozenset()),
    ("founder", frozenset({"founder"})),
    (" founder , ,pro,, ", frozenset({"founder", "pro"})),
    (",,,", frozenset()),
])
def test_the_setting_is_split_on_commas_stripped_with_blanks_dropped(default_plans, value, expected):
    from app.core.config import adversarial_default_plans

    default_plans(value)
    assert adversarial_default_plans() == expected


def test_unknown_plan_keys_in_the_setting_are_harmless(session, plan_of, default_plans):
    plan_of(**FOUNDER)
    default_plans("no-such-plan, another")

    assert store.config(session, CLIENT_ORG).enabled is False


def test_a_failed_plan_read_falls_back_to_disabled_and_is_said_once_without_the_workspace(session, default_plans,
                                                                                         monkeypatch, caplog):
    def broken(organization_id):
        raise RuntimeError("core is down")

    monkeypatch.setattr(auth, "organization_entitlement", broken)
    monkeypatch.setattr(store, "_default_failure_logged", False)
    default_plans("founder")

    with caplog.at_level(logging.WARNING, logger=store.__name__):
        first = store.config(session, CLIENT_ORG)
        second = store.config(session, CLIENT_ORG)

    assert (first.enabled, second.enabled) == (False, False)  # never fails open
    warnings = [record for record in caplog.records if "adversarial.default_unavailable" in record.getMessage()]
    assert len(warnings) == 1
    assert str(CLIENT_ORG) not in caplog.text and "core is down" not in caplog.text


def test_a_malformed_plan_limit_falls_back_to_disabled(session, plan_of, default_plans, monkeypatch):
    plan_of("founder", "Founder", {"adversarial_reviews": "many"})  # Plan.limit raises ValueError for it
    monkeypatch.setattr(store, "_default_failure_logged", True)  # said already; this test only checks the answer
    default_plans("founder")

    assert store.config(session, CLIENT_ORG).enabled is False


# --- the review itself: dispatch, start, and no burst -----------------------------------------------------------------

def _workspace_without_a_stored_row(engine, pid, organization=CLIENT_ORG):
    """The env fixture's proposal, moved into ``organization``, with the panel configuration row removed."""
    with Session(engine) as s:
        proposal = s.get(Proposal, pid)
        client = s.get(Client, proposal.client_id)
        client.organization_id = proposal.organization_id = organization
        for row in s.exec(select(AgentConfig)).all():
            s.delete(row)
        s.commit()


def _new_draft(engine, pid):
    with Session(engine) as s:
        old = s.exec(select(AgentRun).where(AgentRun.proposal_id == pid)).first()
        fresh = AgentRun(proposal_id=pid, agent_name="proposal_writer", output_json=old.output_json)
        s.add(fresh)
        s.commit()
        return fresh.id


def test_dispatch_queues_a_review_for_a_new_draft_of_a_founder_workspace_when_the_setting_names_it(
        env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    default_plans("founder")
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        [panel] = [p for p in s.exec(select(ReviewPanel)).all() if p.base_run_id == run_id]
        assert s.get(ReviewDispatch, run_id).status != "disabled"
        assert panel.proposal_id == pid


def test_with_the_setting_empty_the_same_draft_is_settled_as_disabled(env, plan_of):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"


def test_start_refuses_while_the_default_is_off_and_no_longer_when_it_names_the_plan(env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)

    with Session(engine) as s, pytest.raises(ValueError, match="Adversarial review is disabled"):
        service.start(s, pid, StartReview())

    default_plans("founder")
    with Session(engine) as s:
        assert service.start(s, pid, StartReview()) is not None


def test_turning_the_setting_on_never_starts_a_burst(env, plan_of, default_plans):
    """A draft settled as disabled while the setting was empty stays settled; a draft written afterwards is queued."""
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**FOUNDER)
    settled = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)  # the worker settles the backlog while the setting is empty
    with Session(engine) as s:
        assert s.get(ReviewDispatch, settled).status == "disabled"

    default_plans("founder")
    dispatch.dispatch_pending(engine)
    dispatch.dispatch_pending(engine)
    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []  # nothing from before was reviewed
        assert s.get(ReviewDispatch, settled).status == "disabled"

    later = _new_draft(engine, pid)
    dispatch.dispatch_pending(engine)
    with Session(engine) as s:
        [panel] = s.exec(select(ReviewPanel)).all()
        assert panel.base_run_id == later  # the fresh draft, and only it


def test_a_starter_workspace_is_never_dispatched_a_review_by_the_default(env, plan_of, default_plans):
    engine, pid = env
    _workspace_without_a_stored_row(engine, pid)
    plan_of(**STARTER)
    default_plans("founder,starter")
    run_id = _new_draft(engine, pid)

    dispatch.dispatch_pending(engine)

    with Session(engine) as s:
        assert s.exec(select(ReviewPanel)).all() == []
        assert s.get(ReviewDispatch, run_id).status == "disabled"


def test_the_operator_routes_are_still_the_only_way_to_write_a_configuration(session, plan_of, default_plans):
    """The default is read-only: it adds no route and writes no row; the configuration routes are the operator's."""
    plan_of(**FOUNDER)
    default_plans("founder")
    from app.main import app

    paths = {(route.path, tuple(sorted(route.methods or ()))) for route in app.routes if "adversarial" in route.path}
    assert ("/api/v1/adversarial/config", ("GET",)) in paths and ("/api/v1/adversarial/config", ("PUT",)) in paths
    assert not any("default" in path for path, _ in paths)  # no customer-facing route for it
    store.config(session, CLIENT_ORG)
    assert session.exec(select(AgentConfig)).all() == []
