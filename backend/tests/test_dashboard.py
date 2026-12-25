"""Home requests the same scoped totals as the Proposer dashboard. Every value is the contract value the proposal's quote
shows (open_proposals.value_of, the price of Home's wheel): the hours-based price of its draft and its quote items, with
the offer the client has."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlmodel import Session

from app.api.routes.dashboard import dashboard_summary
from app.core import db, tenancy
from app.main import app
from app.models import AgentRun, Client, GeneratedDocument, PricingModel, Proposal, SalesFunnelHandoff, WriteJob
from app.services import open_proposals
from tests.quote_fixtures import draft_with, pricing_model
from tests.test_msa_2026 import api  # noqa: F401
from tests.test_quote_api import seed_draft

SUMMARY = "/api/v1/dashboard/summary"


def handed_off(session, proposal_id, organization=None):
    """The row a signed brief of a discovery link leaves for the proposal it started."""
    job = WriteJob(proposal_id=proposal_id, kind="write_from_input", status="completed")
    session.add(job)
    session.flush()
    session.add(SalesFunnelHandoff(idempotency_key=str(uuid4()), source_id=str(uuid4()), organization_id=str(organization),
                                   submission_revision=1, proposal_id=proposal_id, write_job_id=job.id, brief_json="{}"))


def _draft(budget: float) -> str:
    """A written draft whose hours-based price is `budget`, at $125 an hour; 0 is a draft with no price yet."""
    free = dict(billing_rate=0, weekly_burn=0) if not budget else {}
    model = pricing_model(**free, total_budget=budget, total_hours=budget / 125 or 10, milestones=[
        dict(milestone="Work", scope="All of it", hours=budget / 125 or 10, estimate=budget)])
    return draft_with(model).model_dump_json()


def _work(session, organization, title, status, budgets, documents, member=None):
    client = Client(organization_id=organization, membership_id=member, company_name=f"{title} Co")
    session.add(client)
    session.flush()
    proposal = Proposal(organization_id=organization, membership_id=member, client_id=client.id,
                        title=title, status=status)
    session.add(proposal)
    session.flush()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, budget in enumerate(budgets):
        session.add(PricingModel(proposal_id=proposal.id, model_type="fixed", total_project_budget=budget,
                                 created_at=start + timedelta(days=i)))
    if budgets:  # the draft the quote reads; its price is the newest saved one
        session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json="{}",
                             output_json=_draft(budgets[-1])))
    for i in range(documents):
        filename = f"{title}-{i}.pdf"
        session.add(GeneratedDocument(proposal_id=proposal.id, format="pdf", filename=filename, storage_key=filename))


def test_dashboard_summary_defaults_to_details_and_can_return_only_totals(db_session):
    client = TestClient(app)
    empty = client.get(SUMMARY + "?totals_only=true").json()
    assert empty["pipeline"] == [] and set(empty["totals"].values()) == {0}

    _work(db_session, None, "First", "sent", [100_000, 15_000.50], 2)
    _work(db_session, None, "Second", "draft", [4_500], 1)
    _work(db_session, None, "Third", "", [], 0)
    _work(db_session, None, "Fourth", "sent", [250, 0], 0)
    db_session.add(Client(company_name="No proposal"))
    db_session.commit()

    full = client.get(SUMMARY).json()
    assert set(full) == {"totals", "pipeline", "pricing_methods", "recent_proposals", "top_clients"}
    assert client.get(SUMMARY + "?totals_only=false").json() == full
    compact = client.get(SUMMARY + "?totals_only=true").json()
    assert compact == {"totals": full["totals"], "pipeline": full["pipeline"]}
    assert compact["totals"] == {
        "pipeline_value": 19_500.50, "proposal_count": 4, "priced_proposal_count": 2, "client_count": 5,
        "generated_document_count": 3, "generated_proposal_count": 2, "average_priced_value": 9_750.25,
    }
    assert compact["pipeline"] == [
        {"label": "sent", "value": 15_000.50, "count": 2, "from_link": {"value": 0, "count": 0}},
        {"label": "draft", "value": 4_500, "count": 2, "from_link": {"value": 0, "count": 0}},
    ]


def test_dashboard_aggregates_respect_organization_and_member_visibility(db_session):
    acme, globex, ana, ben = uuid4(), uuid4(), uuid4(), uuid4()
    _work(db_session, acme, "Shared", "draft", [1_000], 1)
    _work(db_session, acme, "Ana", "sent", [4_000, 2_000], 2, member=ana)
    _work(db_session, acme, "Ben", "signed", [8_000], 3, member=ben)
    _work(db_session, globex, "Other org", "won", [16_000], 4)
    _work(db_session, None, "Legacy", "archived", [32_000], 5)
    db_session.commit()

    for org, member, private_only, expected_value, proposals, documents in (
        (acme, ana, False, 3_000, 2, 3),
        (acme, ana, True, 2_000, 1, 2),
        (acme, ben, False, 9_000, 2, 4),
        (acme, None, False, 1_000, 1, 1),
        (globex, None, False, 16_000, 1, 4),
        (uuid4(), None, False, 0, 0, 0),
    ):
        with Session(db.engine) as session:
            tenancy.scope(session, org, member, private_only=private_only)
            compact = dashboard_summary(session, totals_only=True)
            full = dashboard_summary(session)
            assert compact == {"totals": full["totals"], "pipeline": full["pipeline"]}
            totals = compact["totals"]
            assert totals["pipeline_value"] == expected_value
            assert totals["proposal_count"] == totals["client_count"] == totals["generated_proposal_count"] == proposals
            assert totals["generated_document_count"] == documents


def test_the_totals_say_how_much_of_each_status_came_from_a_link(db_session):
    from sqlmodel import select

    _work(db_session, None, "Linked", "accepted", [3_000], 0)
    _work(db_session, None, "Own", "accepted", [2_000], 0)
    _work(db_session, None, "Linked no", "declined", [1_000], 0)
    linked = [row.id for row in db_session.exec(select(Proposal)).all() if row.title.startswith("Linked")]
    for proposal_id in linked:
        handed_off(db_session, proposal_id)
    db_session.commit()
    rows = {row["label"]: row for row in TestClient(app).get(SUMMARY + "?totals_only=true").json()["pipeline"]}
    assert rows["accepted"] == {"label": "accepted", "value": 5_000, "count": 2, "from_link": {"value": 3_000, "count": 1}}
    assert rows["declined"] == {"label": "declined", "value": 1_000, "count": 1, "from_link": {"value": 1_000, "count": 1}}


def test_an_offer_counts_at_the_price_the_client_pays(db_session):
    import json

    from sqlmodel import select

    client = TestClient(app)
    for title in ("Open", "Ended", "Accepted at the regular price"):
        _work(db_session, None, title, "draft", [2_200], 0)
    offered = {row.title: row for row in db_session.exec(select(Proposal)).all()}
    for title, days in (("Open", 5), ("Ended", -5), ("Accepted at the regular price", 5)):
        offered[title].offer_json = json.dumps({"discount": {"value": "10"}, "granted_by": "A person", "granted_at": "2026-12-01T00:00:00Z", "ends_on": str(date.today() + timedelta(days=days))})
    offered["Accepted at the regular price"].acceptance_json = json.dumps({"accepted_on": str(date.today()), "price": "regular"})
    db_session.commit()
    full = client.get(SUMMARY).json()
    assert {row["title"]: row["value"] for row in full["recent_proposals"]} == {
        "Open": 1_980, "Ended": 2_200, "Accepted at the regular price": 2_200}
    assert full["totals"]["pipeline_value"] == 6_380
    assert client.get(SUMMARY + "?totals_only=true").json() == {"totals": full["totals"], "pipeline": full["pipeline"]}


def test_a_saved_price_without_a_draft_counts_nothing_as_on_the_quote(db_session):
    """The quote of a standard proposal has no hours-based price until a draft is written; a formal bid has no quote
    items, so its newest saved price counts."""
    client = Client(company_name="Calculator Co")
    db_session.add(client)
    db_session.flush()
    for title, template in (("Standard", "default"), ("Bid", "gov")):
        proposal = Proposal(client_id=client.id, title=title, proposal_template=template)
        db_session.add(proposal)
        db_session.flush()
        db_session.add(PricingModel(proposal_id=proposal.id, model_type="fixed", total_project_budget=9_000))
    db_session.commit()
    full = TestClient(app).get(SUMMARY).json()
    assert {row["title"]: row["value"] for row in full["recent_proposals"]} == {"Standard": 0, "Bid": 9_000}
    assert (full["totals"]["pipeline_value"], full["totals"]["priced_proposal_count"]) == (9_000, 1)


def test_every_total_counts_the_contract_value_of_the_quote(api):
    """The walk of 2026-12-25, must 4: an accepted by-the-hour proposal counted only its hours-based work after the
    discount, $22,680, while its quote said $48,375.00; the typed-prices one counted in full."""
    http, s, hourly = api
    url = f"/api/v1/proposals/{hourly.id}"
    seed_draft(s, hourly, pricing_model(
        billing_rate=140, recommended_weekly_hours=30, weekly_burn=4_200, timeline_weeks=6, total_hours=180,
        total_budget=25_200, milestones=[dict(milestone=name, scope=name, hours=hours, estimate=hours * 140)
                                         for name, hours in (("Intake", 78), ("Scheduling", 72), ("Launch", 30))]))
    s.add(PricingModel(proposal_id=hourly.id, model_type="t_and_m", total_project_budget=25_200))  # as a write saves it
    typed = Proposal(client_id=hourly.client_id, title="Typed prices", status="declined")
    s.add(typed)
    s.commit()
    seed_draft(s, typed, pricing_model(billing_rate=0, weekly_burn=0, total_budget=0, total_hours=0, milestones=[],
                                       prices_hidden=True, prices_typed=True))
    s.add(PricingModel(proposal_id=typed.id, model_type="typed_prices", total_project_budget=0))
    s.commit()

    def item(proposal, name, billing, quantity, price):
        kind = "recurring_service" if billing == "monthly" else "physical_good"
        made = http.post(f"/api/v1/proposals/{proposal.id}/quote/lines", json={
            "name": name, "kind": kind, "billing": billing, "quantity": quantity, "unit_price": price, "scope_ref": name})
        assert made.status_code == 201, made.text

    item(hourly, "Managed IT support", "monthly", 24, 85)  # 2,040 a month, 24,480 a year
    item(hourly, "Tablets", "one_time", 3, 450)            # 1,350
    item(typed, "Managed IT support", "monthly", 18, 85)   # 18,360 a year
    item(typed, "Setup", "one_time", 1, 650)
    last_day = str(date.today() + timedelta(days=20))
    assert http.put(f"{url}/quote/offer", json={"discount": {"value": "10"}, "ends_on": last_day}).status_code == 200
    assert http.patch(url, json={"status": "accepted"}).json()["acceptance"]["price"] == "offer"
    quote = http.get(f"{url}/quote").json()
    # By hand: 25,200 and 1,350 less 10% are 22,680 and 1,215; with 24,480 that is 48,375.
    assert (quote["totals"]["contract_value"], quote["offers"]["totals"]["contract_value"]) == (51_030, 48_375)
    assert http.get(f"/api/v1/proposals/{typed.id}/quote").json()["totals"]["contract_value"] == 19_010

    full = http.get(SUMMARY).json()
    assert {row["title"]: row["value"] for row in full["recent_proposals"]} == {"LMI": 48_375, "Typed prices": 19_010}
    assert [(row["label"], row["value"], row["count"]) for row in full["pipeline"]] == [
        ("accepted", 48_375, 1), ("declined", 19_010, 1)]
    assert full["totals"]["pipeline_value"] == 67_385 and full["totals"]["priced_proposal_count"] == 2
    assert full["top_clients"][0]["value"] == full["pricing_methods"][0]["value"] == 67_385
    assert http.get(SUMMARY + "?totals_only=true").json() == {"totals": full["totals"], "pipeline": full["pipeline"]}
    # One function for all: the wheel's price of each proposal is the same number.
    s.expire_all()
    assert [open_proposals.value_of(s, s.get(Proposal, row.id)) for row in (hourly, typed)] == [48_375, 19_010]
