"""Home's wheel (GET /dashboard/open-proposals): every open proposal with the price its quote shows, what it waits on
and the day its wait counts from. The price is the quote page's, a workspace reads only its own proposals, and a private
draft is its member's alone."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlmodel import Session, select

from app.core import db, tenancy
from app.models import AgentRun, Client, PricingModel, Proposal, ProposalSend, WriteJob
from app.schemas.pricing import TAndMPricingRequest
from app.services import open_proposals
from app.services.adversarial import answers
from app.services.pricing_service import create_t_and_m_pricing
from app.services.proposal_writer_service import _save_draft_run
from tests.quote_fixtures import draft_with, pricing_model
from tests.test_adversarial import env  # noqa: F401
from tests.test_dashboard import handed_off
from tests.test_msa_2026 import api  # noqa: F401
from tests.test_quote_api import seed_draft
from tests.test_review_answers import finished_panel, finished_pass, worker_on  # noqa: F401

OPEN = "/api/v1/dashboard/open-proposals"
MONTHLY = {"name": "Managed IT", "kind": "recurring_service", "billing": "monthly", "unit_price": 2500,
           "scope_ref": "The estate"}


def one(http) -> dict:
    rows = http.get(OPEN).json()["proposals"]
    assert len(rows) == 1
    return rows[0]


def stamp(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def days_ago(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


def test_a_slice_shows_the_contract_value_of_the_quote_page_with_and_without_an_offer(api):
    http, s, proposal = api
    quote = f"/api/v1/proposals/{proposal.id}/quote"
    seed_draft(s, proposal)  # hours-based price 1,950
    assert http.post(f"{quote}/lines", json=MONTHLY).status_code == 201  # 2,500 a month for 12 months
    shown = http.get(quote).json()
    row = one(http)
    assert row["price"] == shown["totals"]["contract_value"] == 31_950
    assert (row["status"], row["waits_on"], row["client"]) == ("draft", "ready", "Lighting Maintenance Inc.")
    # An offer the client still has is the price: 10% off the hours-based part, the monthly service at its price.
    assert http.put(f"{quote}/offer", json={"discount": {"value": "10"}}).status_code == 200
    assert one(http)["price"] == http.get(quote).json()["offers"]["totals"]["contract_value"] == 31_755


def test_quote_price_and_draft_work_move_the_last_change(api):
    http, s, proposal = api
    quote = f"/api/v1/proposals/{proposal.id}/quote"

    def aged() -> datetime:
        proposal.updated_at = days_ago(10)
        s.add(proposal)
        s.commit()
        return stamp(one(http)["waiting_since"])

    old = aged()
    line = http.post(f"{quote}/lines", json=MONTHLY).json()
    assert stamp(one(http)["updated_at"]) - old > timedelta(days=9)
    for change in (lambda: http.patch(f"{quote}/lines/{line['id']}", json={"quantity": 2}),
                   lambda: http.put(f"{quote}/terms", json={"term_months": 24, "renewal": "renew",
                                                            "deposit_basis": "labor_only", "deposit_period": None}),
                   lambda: create_t_and_m_pricing(s, proposal.id, TAndMPricingRequest(hourly_rate=100)),
                   lambda: _save_draft_run(s, proposal.id, draft_with(pricing_model()), {}, "edited", "owner"),
                   lambda: http.delete(f"{quote}/lines/{line['id']}")):
        old = aged()
        change()
        row = one(http)
        assert stamp(row["updated_at"]) - old > timedelta(days=9) and row["waiting_since"] == row["updated_at"]


def test_a_clients_wait_counts_from_the_day_it_was_marked_sent(api):
    http, s, proposal = api
    url = f"/api/v1/proposals/{proposal.id}"
    seed_draft(s, proposal)
    assert one(http)["sent_at"] is None
    assert http.patch(url, json={"status": "sent"}).status_code == 200
    sent = s.exec(select(ProposalSend)).one()
    assert sent.proposal_id == proposal.id and sent.quote_version == 1  # the copy frozen with the status
    sent.sent_at = days_ago(5)
    s.add(sent)
    s.commit()
    first = stamp(one(http)["sent_at"])
    # A note, and the move to Pending, are no new send: the wait goes on from the same day.
    assert http.patch(url, json={"notes": "Called them."}).status_code == 200
    assert http.patch(url, json={"status": "pending"}).status_code == 200
    row = one(http)
    assert (row["status"], row["waits_on"]) == ("pending", "pending")
    assert stamp(row["waiting_since"]) == stamp(row["sent_at"]) == first
    assert stamp(row["updated_at"]) - first > timedelta(days=4)
    # Marked Sent again: one more row, and the wait starts over.
    assert http.patch(url, json={"status": "draft"}).status_code == 200
    assert one(http)["sent_at"] is None and one(http)["waits_on"] == "ready"
    assert http.patch(url, json={"status": "sent"}).status_code == 200
    row = one(http)
    assert len(s.exec(select(ProposalSend)).all()) == 2
    assert stamp(row["waiting_since"]) - first > timedelta(days=4) and row["waits_on"] == "sent"


def test_a_proposal_sent_before_sent_days_were_saved_counts_from_its_last_change(api):
    http, s, proposal = api
    proposal.status, proposal.updated_at = "sent", days_ago(12)
    s.add(proposal)
    s.commit()
    row = one(http)
    assert row["sent_at"] is None and row["waiting_since"] == row["updated_at"]
    assert datetime.now(timezone.utc) - stamp(row["waiting_since"]) > timedelta(days=11)


def test_a_row_says_whether_a_discovery_link_started_the_proposal(api):
    http, s, proposal = api
    assert one(http)["from_link"] is False
    handed_off(s, proposal.id)
    s.commit()
    assert one(http)["from_link"] is True


def test_what_a_draft_waits_on(api):
    http, s, proposal = api
    assert (one(http)["waits_on"], one(http)["write_failed"]) == ("needs_draft", False)  # nothing written yet
    job = WriteJob(proposal_id=proposal.id, kind="write_proposal", status="queued")
    s.add(job)
    s.commit()
    assert one(http)["waits_on"] == "being_written"
    job.status = "failed"
    failed = AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status="failed", output_json="{}")
    s.add_all([job, failed])
    s.commit()
    row = one(http)  # a failed write needs a draft, never a price
    assert (row["waits_on"], row["write_failed"], row["price"]) == ("needs_draft", True, 0)
    s.delete(failed)
    s.commit()
    # A draft with no price needs one; a draft that leaves its prices out on purpose never does.
    free = dict(billing_rate=0, weekly_burn=0, total_budget=0,
                milestones=[dict(milestone="Discovery", scope="Map the estate", hours=10, estimate=0)])
    seed_draft(s, proposal, pricing_model(**free))
    assert (one(http)["waits_on"], one(http)["prices_hidden"]) == ("needs_price", False)
    seed_draft(s, proposal, pricing_model(**free, prices_hidden=True))
    row = one(http)
    assert (row["waits_on"], row["prices_hidden"], row["price"]) == ("ready", True, 0)
    # Typed prices are the quote items: none typed yet is no price, and the first item is the price.
    seed_draft(s, proposal, pricing_model(**{**free, "milestones": [], "total_hours": 0}, prices_hidden=True,
                                          prices_typed=True))
    assert (one(http)["waits_on"], one(http)["prices_hidden"]) == ("needs_price", False)
    assert http.post(f"/api/v1/proposals/{proposal.id}/quote/lines", json=MONTHLY).status_code == 201
    row = one(http)
    assert (row["waits_on"], row["price"]) == ("ready", 30_000)


def test_a_gov_proposal_shows_its_newest_saved_price(api):
    http, s, proposal = api
    proposal.proposal_template = "gov"
    s.add_all([proposal, PricingModel(proposal_id=proposal.id, model_type="fixed", total_project_budget=48_000)])
    s.commit()
    assert one(http)["price"] == 48_000


def test_an_open_review_question_needs_an_answer_until_it_is_applied(env):
    engine, pid = env
    with Session(engine) as s:
        panel = finished_panel(s, pid)

        def row():
            return open_proposals.list_open(s)[0]

        assert (row().waits_on, row().question, row().price) == ("needs_answer", "s", 15_000)
        proposal = s.get(Proposal, pid)
        proposal.updated_at = days_ago(10)
        s.add(proposal)
        s.commit()
        for key in ("c1", "c2"):
            answers.answer_cluster(s, panel, key, "Six weeks.")
        s.commit()
        assert row().waits_on == "needs_answer"  # answered, and not applied yet
        assert datetime.now(timezone.utc) - row().updated_at < timedelta(days=1)  # an answer is work
        answers.start_pass(s, pid, panel.id)
        assert row().waits_on == "being_written"
        s.delete(answers.latest_pass(s, panel))
        s.commit()
        finished_pass(s, panel, "completed", {"c1": "apply", "c2": "apply"})
        assert row().waits_on == "ready"


def test_a_draft_says_what_the_rule_for_its_next_step_asks(env, monkeypatch):
    from app.models import GeneratedDocument, ProposalVisualSlot
    from app.services import open_facts

    engine, pid = env
    with Session(engine) as s:
        facts = lambda: open_proposals.list_open(s)[0].facts  # noqa: E731
        proposal, panel = s.get(Proposal, pid), finished_panel(s, pid)
        run = s.exec(select(AgentRun)).one()
        first = facts()
        assert (first.draft_ids, first.review_questions, first.answers_to_apply, first.file) == ([run.id], 2, 0, "none")
        for key in ("c1", "c2"):
            answers.answer_cluster(s, panel, key, "Six weeks.")
        s.commit()
        assert (facts().review_questions, facts().answers_to_apply) == (0, 2)  # answered, and not in the draft yet
        # The cover: made by nobody, and then left out on purpose.
        monkeypatch.setattr(open_facts.get_settings(), "visuals_worker_enabled", True)
        assert facts().cover == "missing"
        monkeypatch.setattr(open_facts.get_settings(), "visuals_worker_enabled", False)
        assert facts().cover == "ok"  # none can be made
        monkeypatch.setattr(open_facts.get_settings(), "visuals_worker_enabled", True)
        s.add(ProposalVisualSlot(proposal_id=pid, slot="cover", skipped=True))
        run.completed_at = days_ago(2)
        report = {"format": "pdf", "prices": None, "cover": "none"}
        made = GeneratedDocument(proposal_id=pid, format="pdf", storage_key="a.pdf", filename="a.pdf", version="1", created_at=days_ago(1),
                                 check_report_json=json.dumps(report))
        s.add_all([run, made])
        s.commit()
        assert (facts().cover, facts().file) == ("ok", "ready")
        for changed, said in (({"cover": "another"}, "recovered"), ({"prices": "others"}, "repriced")):
            made.check_report_json = json.dumps(report | changed)
            s.add(made)
            s.commit()
            assert facts().file == said
        run.completed_at = days_ago(0)
        s.add(run)
        s.commit()
        assert facts().file == "old"
        proposal.status = "sent"
        s.add(proposal)
        s.commit()
        assert facts() is None


def _work(session, organization, title, status="draft", member=None):
    client = Client(organization_id=organization, membership_id=member, company_name=f"{title} Co")
    session.add(client)
    session.flush()
    proposal = Proposal(organization_id=organization, membership_id=member, client_id=client.id, title=title,
                        status=status)
    session.add(proposal)
    session.flush()
    session.add(PricingModel(proposal_id=proposal.id, model_type="fixed", total_project_budget=1_000))
    session.add(ProposalSend(proposal_id=proposal.id))
    return proposal


def test_a_workspace_reads_only_its_own_open_proposals_and_a_private_draft_is_its_members(db_session):
    acme, globex, ana, ben = uuid4(), uuid4(), uuid4(), uuid4()
    _work(db_session, acme, "Shared")
    _work(db_session, acme, "Sent", status="sent")
    _work(db_session, acme, "Accepted", status="accepted")  # decided: not open
    _work(db_session, acme, "Ana's draft", member=ana)
    _work(db_session, acme, "Ben's draft", member=ben)
    _work(db_session, globex, "Other workspace", status="pending")
    db_session.commit()
    for org, member, private_only, expected in (
        (acme, ana, False, {"Shared", "Sent", "Ana's draft"}),
        (acme, ana, True, {"Ana's draft"}),
        (acme, ben, False, {"Shared", "Sent", "Ben's draft"}),
        (acme, None, False, {"Shared", "Sent"}),
        (globex, None, False, {"Other workspace"}),
        (uuid4(), None, False, set()),
    ):
        with Session(db.engine) as session:
            tenancy.scope(session, org, member, private_only=private_only)
            rows = open_proposals.list_open(session)
            assert {row.title for row in rows} == expected
            # Sent days are read through the proposal: only a sent one of this workspace has one here.
            assert {row.title for row in rows if row.sent_at} == expected & {"Sent", "Other workspace"}


def test_a_proposal_whose_review_cannot_be_read_keeps_its_slice(monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.services import open_proposals

    def broken(*_):
        raise ValueError("an old review report")

    monkeypatch.setattr(open_proposals, "waits_on", broken)
    draft, sent = SimpleNamespace(id=uuid4(), status=None), SimpleNamespace(id=uuid4(), status="sent")
    assert open_proposals.readable_wait(None, draft, None, 0.0, False) == ("ready", None, False)
    assert open_proposals.readable_wait(None, sent, None, 0.0, False) == ("sent", None, False)

