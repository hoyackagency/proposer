"""A proposal bound to an offering takes its planning settings and review gate."""

import json
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.main import app
from app.models import Campaign, Client, Proposal
from app.services.offering_binding import effective_review_gate



@pytest.fixture
def api():
    return TestClient(app)


@pytest.fixture
def client_id(api, db_session):
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    return str(owner.id)


def offering(api, key="greenfield", gate=True, active=True, **planning):
    plan = {"enabled": True, "document_profile": "software_development", "kinds": ["brd", "jira_plan"],
            "methodology": "story_points", "max_block_hours": 100}
    plan.update(planning)
    created = api.post("/api/v1/offerings", json={
        "name": key.title(), "profile": {"key": key, "planning": plan, "review_gate_default": gate}})
    assert created.status_code == 201, created.text
    if not active:
        from app.core import db
        with Session(db.engine) as session:
            row = session.get(Campaign, UUID(created.json()["id"]))
            row.is_active = False
            session.add(row)
            session.commit()
    return created.json()


def create(api, client_id, **extra):
    return api.post("/api/v1/proposals", json={"client_id": client_id, "title": "T", "msa_template": "none", **extra})


def test_create_with_offering_applies_planning(api, client_id):
    off = offering(api)
    res = create(api, client_id, offering_key="greenfield")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["document_profile"] == "software_development"
    assert body["planning_document_kinds"] == ["brd", "jira_plan"]
    assert body["bidding_methodology"] == "story_points"
    assert body["max_block_hours"] == 100
    assert body["offering_key"] == "greenfield" and body["offering_id"] == off["id"]
    assert off["id"] in json.loads(body["campaign_ids_json"])


def test_explicit_request_values_win(api, client_id):
    offering(api)
    body = create(api, client_id, offering_key="greenfield", max_block_hours=80).json()
    assert body["max_block_hours"] == 80
    assert body["bidding_methodology"] == "story_points"
    body = create(api, client_id, offering_key="greenfield", bidding_methodology="sfp").json()
    assert body["bidding_methodology"] == "sfp" and body["max_block_hours"] == 100


def test_unknown_or_inactive_offering_422_and_nothing_created(api, client_id, db_session):
    offering(api, key="retired", active=False)
    for key in ("nope_key", "retired"):
        assert create(api, client_id, offering_key=key).status_code == 422
    assert db_session.exec(select(Proposal)).first() is None
    assert api.get("/api/v1/proposals").json() == []


def test_bind_later_keeps_owner_edited_settings(api, client_id):
    offering(api)
    pid = create(api, client_id, max_block_hours=40).json()["id"]
    patched = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "greenfield"}).json()
    assert patched["offering_key"] == "greenfield"
    assert patched["max_block_hours"] == 40
    assert patched["document_profile"] == "general" and patched["planning_document_kinds"] == ["brd", "delivery_plan"]
    pid2 = create(api, client_id).json()["id"]
    api.patch(f"/api/v1/proposals/{pid2}", json={"bidding_methodology": "story_points"})
    kept = api.patch(f"/api/v1/proposals/{pid2}", json={"offering_key": "greenfield"}).json()
    assert kept["offering_key"] == "greenfield"
    assert kept["planning_document_kinds"] == ["brd", "delivery_plan"] and kept["max_block_hours"] is None
    assert api.patch(f"/api/v1/proposals/{pid2}", json={"offering_key": "nope_key"}).status_code == 422


def test_effective_review_gate_precedence(api, client_id, db_session):
    offering(api, gate=True)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    body = api.get(f"/api/v1/proposals/{pid}").json()
    assert body["review_gate"] is None and body["effective_review_gate"] is True
    patched = api.patch(f"/api/v1/proposals/{pid}", json={"review_gate": False}).json()
    assert patched["effective_review_gate"] is False
    proposal = db_session.get(Proposal, UUID(pid))
    assert effective_review_gate(db_session, proposal) is False
    proposal.review_gate = None
    assert effective_review_gate(db_session, proposal) is True


def test_no_offering_unchanged_defaults(api, client_id):
    body = create(api, client_id).json()
    assert body["offering_key"] is None and body["offering_id"] is None
    assert body["document_profile"] == "general" and body["bidding_methodology"] == "sfp"
    assert body["planning_document_kinds"] == ["brd", "delivery_plan"] and body["max_block_hours"] is None
    assert body["review_gate"] is None and body["effective_review_gate"] is False
    assert body["campaign_ids_json"] == "[]"


def test_listing_proposals_reads_each_offering_once(api, client_id):
    """The list loads the offerings its proposals use in one query, however many proposals share them. Each query is a
    round trip to a remote database, and the session's identity map is weak, so it does not keep them between rows."""
    from sqlalchemy import event

    from app.core import db

    offering(api, key="greenfield", gate=True)
    offering(api, key="adoption", gate=False)
    made = [create(api, client_id, offering_key=("greenfield" if i % 2 else "adoption")).json() for i in range(6)]
    gated = create(api, client_id, offering_key="adoption").json()
    assert api.patch(f"/api/v1/proposals/{gated['id']}", json={"review_gate": True}).status_code == 200
    plain = create(api, client_id).json()

    campaign_reads = []

    def watch(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM campaign" in statement:
            campaign_reads.append(statement)

    event.listen(db.engine, "before_cursor_execute", watch)
    try:
        listed = api.get("/api/v1/proposals")
    finally:
        event.remove(db.engine, "before_cursor_execute", watch)

    assert listed.status_code == 200, listed.text
    assert len(campaign_reads) <= 1, f"{len(campaign_reads)} campaign queries"
    by_id = {row["id"]: row for row in listed.json()}
    for i, row in enumerate(made):
        key = "greenfield" if i % 2 else "adoption"
        assert by_id[row["id"]]["offering_key"] == key
        assert by_id[row["id"]]["effective_review_gate"] is (key == "greenfield")
    assert by_id[gated["id"]]["offering_key"] == "adoption" and by_id[gated["id"]]["effective_review_gate"] is True
    assert by_id[plain["id"]]["offering_key"] is None and by_id[plain["id"]]["effective_review_gate"] is False


def _bound_proposal(db_session, *, key="greenfield", offering_method="auto", other_method="fixed_price", extra_ids=()):
    owner = Client(company_name="Co")
    bound = Campaign(name=key.title(), kind="offering", offering_key=key,
                     default_pricing_method=offering_method)
    other = Campaign(name="Retainer", default_pricing_method=other_method)
    db_session.add_all([owner, bound, other])
    db_session.commit()
    proposal = Proposal(client_id=owner.id, title="T", offering_id=bound.id,
                        campaign_ids_json=json.dumps([str(bound.id), *extra_ids, str(other.id)]))
    db_session.add(proposal)
    db_session.commit()
    db_session.refresh(proposal)
    return proposal, bound, other


def test_offering_auto_pricing_method_does_not_override_campaign(db_session):
    """R8: the bound offering is first in campaign_ids (voice, variant); its "auto" method yields to a co-attached
    campaign's explicit one, while an explicit offering method still wins and unbound proposals are unchanged."""
    from app.services import proposal_writer_service as pws

    proposal, bound, other = _bound_proposal(db_session)
    campaigns = pws._proposal_campaigns(proposal)
    assert [c.id for c in campaigns] == [bound.id, other.id]
    assert pws._campaign_pricing_method(campaigns, proposal.offering_id) == "fixed_price"
    assert pws.effective_pricing_method(None, proposal, campaigns) == "fixed_price"
    # without the binding the first campaign's method is read, exactly as before
    assert pws._campaign_pricing_method(campaigns) == "auto"
    assert pws._campaign_pricing_method([]) == "auto"
    assert pws._campaign_pricing_method([bound], proposal.offering_id) == "auto"

    explicit, _, _ = _bound_proposal(db_session, key="ai_governance", offering_method="value_pricing")
    assert pws.effective_pricing_method(None, explicit, pws._proposal_campaigns(explicit)) == "value_pricing"


def test_proposal_campaigns_accepts_str_ids_and_skips_junk(db_session):
    from app.services import proposal_writer_service as pws

    proposal, bound, other = _bound_proposal(db_session, extra_ids=("not-a-uuid", str(UUID(int=7))))
    assert [c.id for c in pws._proposal_campaigns(proposal)] == [bound.id, other.id]


def test_proposal_detail_skips_junk_campaign_id(api, db_session):
    proposal, bound, other = _bound_proposal(db_session, extra_ids=("not-a-uuid",))
    res = api.get(f"/api/v1/proposals/{proposal.id}")
    assert res.status_code == 200, res.text
    assert [c["id"] for c in res.json()["campaigns"]] == [str(bound.id), str(other.id)]


def test_offering_binding_fields_stay_out_of_the_writer_context_and_review_binding(db_session, monkeypatch):
    """offering_id and review_gate are workflow settings: the offering reaches the writer through its campaign text,
    and the gate only decides whether the chain waits for the owner. Neither is a fact for the writer or a reviewer."""
    from uuid import uuid4

    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import proposal_writer_service as pws
    from app.services.adversarial.packet import proposal_binding

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    owner = Client(company_name="Co")
    bound = Proposal(client_id=owner.id, title="Bound", offering_id=uuid4(), review_gate=True)
    dumped = bound.model_dump(mode="json")
    assert dumped["offering_id"] and dumped["review_gate"] is True
    binding = proposal_binding(bound)
    assert "offering_id" not in binding and "review_gate" not in binding
    for excerpt_chars in (None, 400):  # the write, and the master revision's excerpted context
        context = pws._proposal_context(bound, owner, [], None, ProposalWriterRequest(), excerpt_chars=excerpt_chars,
                                        session=db_session)
        assert "offering_id" not in context and "review_gate" not in context
        assert str(bound.offering_id) not in context


def _context(db_session, monkeypatch, proposal, **request):
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import proposal_writer_service as pws

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    return pws._proposal_context(proposal, db_session.get(Client, proposal.client_id), [], None,
                                 ProposalWriterRequest(**request), session=db_session)


def test_an_approved_rate_is_the_only_rate_the_writer_reads(db_session, monkeypatch):
    """The caller's approved rate (Updraft sends one per job, for example 250 for coaching) must not sit beside the
    offering's default rate in the prompt. Without an approved rate the campaign line reads as before."""
    proposal, _bound, _other = _bound_proposal(db_session)
    rate_line = "default billing rate: $125.00/hour"
    plain = _context(db_session, monkeypatch, proposal)
    assert rate_line in plain and "Default pricing method:" in plain

    approved = _context(db_session, monkeypatch, proposal, billing_rate_override=250)
    assert "default billing rate" not in approved and "Default pricing method:" in approved
    assert "Client blended billing rate: $250.00/hour" in approved

    proposal.billing_rate_override = 175  # the proposal's own approved rate counts the same way
    on_proposal = _context(db_session, monkeypatch, proposal)
    assert "default billing rate" not in on_proposal and "Client blended billing rate: $175.00/hour" in on_proposal


MSP = {"document_profile": "msp", "kinds": ["raci", "delivery_plan"], "methodology": "sfp", "max_block_hours": None}


def _planning(body):
    return (body["document_profile"], body["planning_document_kinds"], body["bidding_methodology"], body["max_block_hours"])


def test_another_service_replaces_what_the_one_before_put_there(api, client_id):
    offering(api)
    offering(api, key="care", **MSP)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    changed = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "care"}).json()
    assert changed["offering_key"] == "care" and _planning(changed) == ("msp", ["raci", "delivery_plan"], "sfp", None)
    back = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "greenfield"}).json()
    assert _planning(back) == ("software_development", ["brd", "jira_plan"], "story_points", 100)


def test_another_service_keeps_what_a_person_changed(api, client_id):
    offering(api)
    offering(api, key="care", **MSP)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    api.patch(f"/api/v1/proposals/{pid}", json={"max_block_hours": 60})
    changed = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "care"}).json()
    assert changed["offering_key"] == "care"
    assert _planning(changed) == ("software_development", ["brd", "jira_plan"], "story_points", 60)


@pytest.mark.parametrize("change", [
    {"bidding_methodology": "sfp"}, {"max_block_hours": None}, {"planning_document_kinds": []}, {"document_profile": "general"}])
def test_a_change_back_to_our_default_is_a_choice_too(api, client_id, change):
    offering(api)
    offering(api, key="care", **MSP)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    chosen = api.patch(f"/api/v1/proposals/{pid}", json=change).json()
    assert _planning(chosen) != ("software_development", ["brd", "jira_plan"], "story_points", 100)
    changed = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "care"}).json()
    assert changed["offering_key"] == "care" and _planning(changed) == _planning(chosen)


def test_a_service_without_planning_takes_back_what_the_one_before_put_there(api, client_id):
    offering(api)
    offering(api, key="plain", enabled=False)
    without = _planning(create(api, client_id).json())
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    assert _planning(api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "plain"}).json()) == without
    kept = create(api, client_id, offering_key="greenfield").json()["id"]
    api.patch(f"/api/v1/proposals/{kept}", json={"max_block_hours": 60})
    changed = api.patch(f"/api/v1/proposals/{kept}", json={"offering_key": "plain"}).json()
    assert _planning(changed) == ("software_development", ["brd", "jira_plan"], "story_points", 60)


def test_another_service_changes_nothing_once_there_are_planning_documents(api, client_id, db_session):
    from app.models import PlanningDocument

    offering(api)
    offering(api, key="care", **MSP)
    pid = create(api, client_id, offering_key="greenfield").json()["id"]
    db_session.add(PlanningDocument(proposal_id=UUID(pid), kind="brd", title="BRD"))
    db_session.commit()
    changed = api.patch(f"/api/v1/proposals/{pid}", json={"offering_key": "care"}).json()
    assert changed["offering_key"] == "care"
    assert _planning(changed) == ("software_development", ["brd", "jira_plan"], "story_points", 100)
