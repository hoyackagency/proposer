"""A firm is priced at its own hourly rate, never from the built-in cost plan (17-14 step 1, item 2).

In a client workspace an automatic run takes the rate the lookup finds: sent with the write, then the proposal's, the
client's, the workspace's. With no rate, or 0, there is no automatic price. The internal workspace keeps the older rule: only
a rate typed on the proposal is used. The plan here is 120 hours, which the engine bills as 141.7 with its allowance."""

import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlmodel import Session

import app.services.document_service as docs
from app.core import auth
from app.models import AgentRun, Campaign, Client, Proposal
from app.services import commercial, document_storage, hermes_client
from app.services.engine_pricing import engine_cost_model, engine_offer_view, offer_status
from app.services.engine_runs import service
from app.services.engine_runs.schemas import Commercial
from app.services.export_check.model import ExportBlocked
from app.services.offering_planning_chain import run_planning_chain
from app.services.planning_documents import engine_check
from app.services.planning_documents.schemas import JiraPlan
from tests.settings_fixtures import ACME, CLIENT_ORG, person, seed_hoyack_settings, signed_in, http, with_commercial  # noqa: F401
from tests.test_mixed_pipeline import mixed_input
from tests.test_offering_planning_chain import background_write, engine, engine_runs, recorded_chain, scripted, seed, writer  # noqa: F401
from tests.test_story_point_engine import jira_plan, reconcile_block_totals, reviewed_jira_version

HOURS = Decimal("141.7")  # the 120 hours of the plan with the run's own allowance
COST_PLAN_FEE = "24089.00"  # the same hours at the $170 of the built-in cost plan, a client workspace's settings
NO_RATE = "Enter an hourly rate first."


def plan_120() -> dict:
    """The reviewed plan at 4 hours a point: 40 + 20 + 40 + 20 hours."""
    content = jira_plan()
    for task in content["tasks"]:
        task["hours_per_story_point"] = "4"
    if content.get("delivery_blocks"):
        reconcile_block_totals(content)
    return content


@pytest.fixture(autouse=True)
def sign_in_on(monkeypatch):
    """With sign-in off every workspace counts as internal."""
    monkeypatch.setattr(auth, "enabled", lambda: True)


@pytest.fixture
def plan_replies(scripted, monkeypatch):  # noqa: F811
    real = hermes_client.chat_json

    def chat_json(profile, system, user, model_cls, **options):
        reply = real(profile, system, user, model_cls, **options)
        if json.loads(user)["document_kind"] != "jira_plan":
            return reply
        plan = model_cls.model_validate(plan_120())
        if options.get("check"):
            options["check"](plan)
        return plan

    monkeypatch.setattr(hermes_client, "chat_json", chat_json)
    return scripted


@pytest.fixture
def firm(engine, plan_replies, monkeypatch):  # noqa: F811
    """firm(workspace=.., client=.., proposal=.., org=..) -> a proposal of that workspace with those rates."""
    def workspace_at_zero():
        """The settings schema of this branch refuses a workspace rate of 0; the setup branch allows it."""
        real = commercial.get_org_settings

        def at_zero(*args, **kwargs):
            settings = real(*args, **kwargs)
            return settings.model_copy(update={"commercial": settings.commercial.model_copy(update={"default_billing_rate": 0})})

        monkeypatch.setattr(commercial, "get_org_settings", at_zero)

    def make(*, workspace=None, client=None, proposal=None, org=CLIENT_ORG) -> Proposal:
        row = seed(engine)
        with Session(engine, expire_on_commit=False) as session:
            seed_hoyack_settings(session, org)
            with_commercial(session, org, default_billing_rate=workspace or None)
            stored = session.get(Proposal, row.id)
            owner = session.get(Client, stored.client_id)
            service_offered = session.get(Campaign, stored.offering_id)
            stored.organization_id = owner.organization_id = service_offered.organization_id = org
            owner.billing_rate, stored.billing_rate_override = client, proposal
            session.commit()
        if workspace == 0:
            workspace_at_zero()
        return stored
    return make


def chain(engine, proposal, sent=None):  # noqa: F811
    with Session(engine) as session:
        return run_planning_chain(session, proposal.id, budget_seconds=900, billing_rate_override=sent)


def offered(session, proposal_id) -> tuple:
    return offer_status(session, session.get(Proposal, proposal_id))


def set_rates(engine, proposal_id, **rates) -> None:  # noqa: F811
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        if "proposal" in rates:
            proposal.billing_rate_override = rates["proposal"]
        if "client" in rates:
            session.get(Client, proposal.client_id).billing_rate = rates["client"]
        session.commit()


# The automatic price

@pytest.mark.parametrize("rates, sent, fee", [
    ({"proposal": 100}, None, "14170.00"),
    ({"client": 100, "workspace": 125}, None, "14170.00"),
    ({"workspace": 100}, None, "14170.00"),
    ({}, 100, "14170.00"),                    # only sent with the write
    ({"workspace": 125, "client": 90}, 100, "14170.00"),
])
def test_the_automatic_price_uses_the_rate_the_lookup_finds(engine, firm, rates, sent, fee):  # noqa: F811
    proposal = firm(**rates)
    result = chain(engine, proposal, sent)
    assert result.status == "priced", result
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert reason is None, "a new price is never out of date at once"
        assert (view.approved_rate, view.row["fee"], view.row["billed_hours"]) == ("100", fee, str(HOURS))
        assert engine_cost_model(view, {}).total_budget == float(fee)


@pytest.mark.parametrize("rates, sent, reason", [
    ({}, None, "no_billing_rate"),
    ({"workspace": 0}, None, "prices_hidden"),
    ({"workspace": 100, "client": 0}, None, "prices_hidden"),
    ({"client": 100, "proposal": 0}, None, "prices_hidden"),
    ({"workspace": 100}, 0, "prices_hidden"),
])
def test_with_no_rate_or_zero_the_chain_stops_after_the_documents(engine, firm, rates, sent, reason):  # noqa: F811
    proposal = firm(**rates)
    result = chain(engine, proposal, sent)
    assert (result.status, result.reason) == ("fallback", reason)
    assert "jira_plan" in result.reviewed
    assert engine_runs(engine, proposal.id) == []
    with Session(engine) as session:
        assert session.get(Proposal, proposal.id).engine_offer is None


def test_a_rate_sent_against_another_typed_one_sets_no_automatic_price(engine, firm):  # noqa: F811
    """The write's 130 comes first, but an offer at 130 would be out of date at once beside the 100 typed on the proposal.
    The writer prices this draft at 130 itself."""
    proposal = firm(proposal=100)
    result = chain(engine, proposal, 130)
    assert (result.status, result.reason) == ("fallback", "sent_rate_differs")
    assert engine_runs(engine, proposal.id) == []


def test_the_rate_sent_with_a_queued_write_reaches_the_price(engine, firm, writer):  # noqa: F811
    proposal = firm(workspace=125)
    run_id = background_write(engine, proposal.id, {"input_text": "Scheduling portal notes.", "billing_rate_override": 100})
    assert recorded_chain(engine, run_id)["status"] == "priced"
    [run] = engine_runs(engine, proposal.id)
    assert run.inputs["commercial"]["approved_rate"] == "100"


# When a price is out of date: the table of cases

@pytest.fixture
def old_offer(engine, firm, monkeypatch):  # noqa: F811
    """An offer made before this rule: priced from the cost plan although the client's rate is 100."""
    def make(**rates):
        proposal = firm(**{"client": 100, **rates})
        with monkeypatch.context() as patch:  # runs were priced by the internal workspace's rule everywhere
            patch.setattr(service, "auth", SimpleNamespace(is_internal=lambda organization_id: True))
            assert chain(engine, proposal).status == "priced"
        return proposal
    return make


def test_an_old_cost_plan_offer_stays_as_it_is(engine, old_offer):  # noqa: F811
    proposal = old_offer()
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert reason is None and view.approved_rate is None
        assert view.row["fee"] == COST_PLAN_FEE and Decimal(view.row["billed_hours"]) == HOURS


def test_a_change_of_the_clients_rate_leaves_the_offer_at_the_old_rate(engine, firm):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    set_rates(engine, proposal.id, client=120)
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert (reason, view.row["fee"]) == (None, "14170.00")


@pytest.mark.parametrize("typed", [130, 0])
@pytest.mark.parametrize("kind", ["new", "old"])
def test_a_rate_typed_afterwards_makes_the_offer_out_of_date(engine, firm, old_offer, kind, typed):  # noqa: F811
    if kind == "new":
        proposal = firm(client=100)
        chain(engine, proposal)
    else:
        proposal = old_offer()
    set_rates(engine, proposal.id, proposal=typed)
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert view is None
        assert "_" not in reason and "approved" not in reason
        assert ("is now $130 an hour" in reason) if typed else ("is now 0" in reason and "prices are not shown" in reason)


def test_the_same_rate_typed_afterwards_changes_nothing(engine, firm):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    set_rates(engine, proposal.id, proposal=100.0)
    with Session(engine) as session:
        assert offered(session, proposal.id)[1] is None


def test_a_typed_rate_removed_afterwards_leaves_the_offer_at_it(engine, firm):  # noqa: F811
    proposal = firm(client=100, proposal=130)
    chain(engine, proposal)
    set_rates(engine, proposal.id, proposal=None)
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert (reason, view.row["fee"]) == (None, "18421.00")


def test_another_changed_setting_still_makes_the_offer_out_of_date(engine, firm):  # noqa: F811
    proposal = firm(client=100)
    chain(engine, proposal)
    with Session(engine) as session:
        session.get(Proposal, proposal.id).upwork_safe = True
        session.commit()
        assert "upwork_safe" in offered(session, proposal.id)[1]


def test_the_release_before_reads_a_new_offer_as_out_of_date(engine, firm):  # noqa: F811
    """Going back a version: the older rule compared the rate typed on the proposal with the stamped one, so it
    stops the export of offers made since until the estimate is run again. Nothing in the stored run is unknown to it: the
    rate is under the key it already has."""
    proposal = firm(client=100)
    chain(engine, proposal)
    [run] = engine_runs(engine, proposal.id)
    assert set(run.inputs["commercial"]) == set(Commercial.model_fields)
    assert proposal.billing_rate_override is None and run.inputs["commercial"]["approved_rate"] == "100"


# Exports

def export(engine, proposal_id) -> str:  # noqa: F811
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        record = docs.generate_markdown(session, proposal.id)
        return document_storage.resolve(record.storage_key, proposal).read_text(encoding="utf-8")


@pytest.fixture
def drafted(engine, monkeypatch):  # noqa: F811
    """drafted(proposal) stores a draft written from the proposal's offer, with nothing else for the export check to stop."""
    from app.schemas.proposal_writer import ProposalDraft

    def store(proposal) -> None:
        with Session(engine) as session:
            row = session.get(Proposal, proposal.id)
            view = engine_offer_view(session, row)
            row.msa_template, row.include_charts, row.include_visuals = "none", False, False
            draft = ProposalDraft(
                overview_objectives="Scheduling for three clinics.", issues_you_face="Bookings are made by phone.",
                solutions_that_define_success="Patients book online.", scope_limitations=["Hosting is excluded."],
                pricing="Priced from the plan.", executive_summary="A scheduling portal.", adversarial_estimate_notes=[],
                engine_run_id=view.run_id, milestone_scope={m["id"]: "The agreed work." for m in view.milestones})
            session.add(AgentRun(proposal_id=row.id, agent_name="proposal_writer", status="completed", input_json="{}",
                                 output_json=draft.model_dump_json()))
            session.commit()
    monkeypatch.setattr(docs.get_settings(), "storage_bucket", "")
    return store


def stale_ids(caught) -> list[str]:
    return [f.message for f in caught.value.report.blocking if f.id == "engine_stale"]


def test_an_old_offer_exports_unchanged_until_a_rate_is_typed(engine, old_offer, drafted):  # noqa: F811
    proposal = old_offer()
    drafted(proposal)
    assert "$24,089.00" in export(engine, proposal.id)
    set_rates(engine, proposal.id, client=120)
    assert "$24,089.00" in export(engine, proposal.id)
    for typed in (130, 0):
        set_rates(engine, proposal.id, proposal=typed)
        with pytest.raises(ExportBlocked) as caught:
            export(engine, proposal.id)
        assert stale_ids(caught), typed


def test_a_new_offer_exports_at_the_firms_rate(engine, firm, drafted):  # noqa: F811
    proposal = firm(workspace=100)
    chain(engine, proposal)
    drafted(proposal)
    text = export(engine, proposal.id)
    assert "$14,170.00" in text and "$100.00/hour" in text and "24,089" not in text
    set_rates(engine, proposal.id, proposal=0)
    with pytest.raises(ExportBlocked) as caught:
        export(engine, proposal.id)
    assert stale_ids(caught)


# A run made by hand, and the trial check

@pytest.mark.parametrize("rates", [{}, {"workspace": 0}, {"workspace": 100, "proposal": 0}])
def test_a_run_made_by_hand_without_a_rate_asks_for_one(engine, firm, rates):  # noqa: F811
    proposal = firm(**rates)
    with Session(engine) as session, pytest.raises(ValueError, match=f"^{NO_RATE}$"):
        service.create_run(session, proposal.id, mixed_input())
    assert engine_runs(engine, proposal.id) == []


def test_the_route_answers_a_missing_rate_in_plain_words(signed_in, db_session):  # noqa: F811
    from tests.settings_fixtures import make_proposal

    seed_hoyack_settings(db_session, CLIENT_ORG)
    with_commercial(db_session, CLIENT_ORG, default_billing_rate=None)
    proposal = make_proposal(db_session, CLIENT_ORG)
    http_client = signed_in(person("owner", CLIENT_ORG))
    answer = http_client.post(f"/api/v1/proposals/{proposal.id}/engine-runs", json=mixed_input().model_dump(mode="json"))
    assert (answer.status_code, answer.json()["detail"]) == (409, NO_RATE)


def test_a_run_made_by_hand_uses_the_firms_rate_for_any_kind_of_work(engine, firm):  # noqa: F811
    proposal = firm(workspace=100)
    with Session(engine) as session:
        session.get(Proposal, proposal.id).max_block_hours = None
        run = service.create_run(session, proposal.id, mixed_input())
        priced = [row for row in run.outputs["client"]["menu"] if row["priced"]]
        assert run.inputs["commercial"]["approved_rate"] == "100"
        assert priced and {row["unit"] for row in priced} == {"100"}


@pytest.mark.parametrize("rates, sent, expected", [({"workspace": 100}, None, "100"), ({}, 90, "90"), ({}, None, None), ({"client": 0}, None, None)])
def test_the_trial_check_is_priced_at_the_rate_of_the_run(engine, firm, monkeypatch, rates, sent, expected):  # noqa: F811
    """And with no rate it still checks the plan: its price is thrown away, so it asks nobody for one."""
    from app.services.engine_runs import pipeline

    proposal, seen, real = firm(**rates), [], pipeline.run_engines
    monkeypatch.setattr(pipeline, "run_engines", lambda inputs, *a, **k: seen.append(inputs.commercial.approved_rate) or real(inputs, *a, **k))
    with Session(engine) as session:
        engine_check.dry_run(session, session.get(Proposal, proposal.id), JiraPlan.model_validate(plan_120()), sent)
    assert [None if rate is None else str(rate) for rate in seen] == [expected]


# The internal workspace

@pytest.mark.parametrize("rates, sent, stamped, fee", [
    ({"workspace": 100, "client": 90}, None, None, "24797.50"),
    ({"workspace": 100}, 90, None, "24797.50"),
    ({}, None, None, "24797.50"),
    ({"proposal": 100}, 130, "100", "14170.00"),
])
def test_the_internal_workspace_keeps_its_rule(engine, firm, rates, sent, stamped, fee):  # noqa: F811
    proposal = firm(**rates, org=ACME)
    assert chain(engine, proposal, sent).status == "priced"
    [run] = engine_runs(engine, proposal.id)
    assert run.inputs["commercial"].get("approved_rate") == stamped
    with Session(engine) as session:
        view, reason = offered(session, proposal.id)
        assert (reason, view.row["fee"]) == (None, fee)


def test_the_internal_workspace_still_compares_the_typed_rate_as_before(engine, firm):  # noqa: F811
    proposal = firm(proposal=130, org=ACME)
    chain(engine, proposal)
    set_rates(engine, proposal.id, proposal=None)
    with Session(engine) as session:
        assert offered(session, proposal.id)[1] == "the engine run was priced with outdated approved_rate; re-run the engines"
