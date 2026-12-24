"""Home requests the same scoped totals as the Proposer dashboard, without loading individual records."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session

from app.api.routes.dashboard import dashboard_summary
from app.core import db, tenancy
from app.main import app
from app.models import Client, GeneratedDocument, PricingModel, Proposal

SUMMARY = "/api/v1/dashboard/summary"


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
        {"label": "sent", "value": 15_000.50, "count": 2},
        {"label": "draft", "value": 4_500, "count": 2},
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
            loaded = []
            event.listen(session, "loaded_as_persistent", lambda _, obj: loaded.append(obj))
            compact = dashboard_summary(session, totals_only=True)
            assert not loaded
            full = dashboard_summary(session)
            assert compact == {"totals": full["totals"], "pipeline": full["pipeline"]}
            totals = compact["totals"]
            assert totals["pipeline_value"] == expected_value
            assert totals["proposal_count"] == totals["client_count"] == totals["generated_proposal_count"] == proposals
            assert totals["generated_document_count"] == documents


def test_an_offer_counts_at_the_price_the_client_pays(db_session):
    import json
    from datetime import date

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
