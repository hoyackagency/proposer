import json
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.models.client import Client
from app.models.estimation_evidence import EstimateAuditEvent
from app.models.proposal import Proposal
from app.models.proposal_source import ProposalSource
from app.services.engine_pricing import ConflictError
from app.services.engine_runs.schemas import RequirementInput
from app.estimation.engine.schemas import Requirement
from app.services.estimation_evidence import baselines as baselines_mod
from app.services.estimation_evidence.baselines import (BaselineInput, create_baseline, freeze_baseline, get_baseline,
                                                        list_baselines, preview_hash, review_baseline,
                                                        supersede_baseline)
from app.services.proposal_definition import compose_definition, create_snapshot


def _proposal(session, title="P"):
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title=title)
    session.add(proposal)
    session.commit()
    session.add(ProposalSource(proposal_id=proposal.id, kind="notes", title="Notes", text="Build a thing.",
                               revision="a" * 64, selected=True, position=1))
    session.commit()
    return proposal


def _data(session, proposal, **kw):
    snap = create_snapshot(session, proposal.id, compose_definition(session, proposal.id).definition_hash)
    values = dict(purpose="budget", maturity="apd", validity_conditions="90 days", owner="Brandon", boundary="Web app",
                  exclusions=["hosting"], definition_snapshot_id=snap.id,
                  requirements=[RequirementInput(requirement=Requirement(r_id="R-001", provenance="client_stated"),
                                                 title="Login")])
    values.update(kw)
    return BaselineInput(**values)


@pytest.fixture
def s(db_session):
    return db_session


def test_create_and_freeze_records_purpose_and_hash(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    assert (b.status, b.revision, b.version) == ("working", 1, 1)
    frozen = freeze_baseline(s, p.id, b.id, preview_hash(b), "ui")
    assert frozen.status == "frozen" and frozen.canonical_sha256 == preview_hash(frozen) and frozen.frozen_at
    events = s.exec(select(EstimateAuditEvent).where(EstimateAuditEvent.proposal_id == p.id)
                    .order_by(EstimateAuditEvent.created_at)).all()
    assert [e.action for e in events] == ["create", "freeze"]
    assert events[1].channel == "ui" and not events[1].actor_verified
    assert json.loads(events[1].detail_json)["canonical_sha256"] == frozen.canonical_sha256


def test_freeze_with_stale_hash_conflicts(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    with pytest.raises(ConflictError, match=preview_hash(b)):
        freeze_baseline(s, p.id, b.id, "0" * 64, "mcp")
    assert get_baseline(s, p.id, b.id).status == "working"


def test_snapshot_from_another_proposal_is_rejected(s):
    a, other = _proposal(s, "A"), _proposal(s, "B")
    data = _data(s, other)
    with pytest.raises(LookupError):
        create_baseline(s, a.id, data, "mcp")


def test_review_with_stale_version_conflicts(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    with pytest.raises(ConflictError, match="current_version is 1"):
        review_baseline(s, p.id, b.id, 7, "mcp")
    reviewed = review_baseline(s, p.id, b.id, 1, "mcp")
    assert (reviewed.status, reviewed.version) == ("reviewed", 2)
    freeze_baseline(s, p.id, b.id, preview_hash(reviewed), "mcp")


def test_supersede_keeps_the_old_baseline_readable(s):
    p = _proposal(s)
    b1 = create_baseline(s, p.id, _data(s, p), "mcp")
    freeze_baseline(s, p.id, b1.id, preview_hash(b1), "mcp")
    before = (b1.purpose, b1.canonical_sha256, b1.requirements_json)
    b2 = supersede_baseline(s, p.id, b1.id, _data(s, p, purpose="commitment"), "mcp")
    assert (b2.revision, b2.status, b2.supersedes_id) == (2, "working", b1.id)
    old = get_baseline(s, p.id, b1.id)
    assert old.status == "superseded" and (old.purpose, old.canonical_sha256, old.requirements_json) == before
    assert [x.revision for x in list_baselines(s, p.id)] == [1, 2]


def test_cannot_supersede_a_working_baseline(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    with pytest.raises(ConflictError):
        supersede_baseline(s, p.id, b.id, _data(s, p), "mcp")


def test_baseline_of_another_proposal_is_not_found(s):
    a, other = _proposal(s, "A"), _proposal(s, "B")
    b = create_baseline(s, a.id, _data(s, a), "mcp")
    with pytest.raises(LookupError):
        get_baseline(s, other.id, b.id)
    with pytest.raises(LookupError):
        get_baseline(s, a.id, uuid4())


def test_input_validation():
    base = dict(purpose="budget", maturity="apd", validity_conditions="x", owner="o", boundary="b",
                definition_snapshot_id=uuid4())
    req = RequirementInput(requirement=Requirement(r_id="R-001", provenance="client_stated"), title="t")
    with pytest.raises(ValueError):
        BaselineInput(**base, requirements=[req, req])
    with pytest.raises(ValueError):
        BaselineInput(**base, requirements=[req], currency="usd")
    with pytest.raises(ValueError):
        BaselineInput(**base, requirements=[])


def _events(s, p):
    return s.exec(select(EstimateAuditEvent).where(EstimateAuditEvent.proposal_id == p.id)).all()


def _failing_record_event(monkeypatch):
    real = baselines_mod.record_event

    def boom(*args, **kwargs):
        real(*args, **kwargs)  # the event row is added and flushed, then the transaction fails
        raise RuntimeError("audit insert failed")

    monkeypatch.setattr(baselines_mod, "record_event", boom)


def test_failed_audit_rolls_back_create(s, monkeypatch):
    p = _proposal(s)
    data = _data(s, p)
    _failing_record_event(monkeypatch)
    with pytest.raises(RuntimeError):
        create_baseline(s, p.id, data, "mcp")
    assert list_baselines(s, p.id) == [] and _events(s, p) == []


def test_failed_audit_rolls_back_review_freeze_and_supersede(s, monkeypatch):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    data = _data(s, p)
    h = preview_hash(b)
    _failing_record_event(monkeypatch)
    with pytest.raises(RuntimeError):
        review_baseline(s, p.id, b.id, 1, "mcp")
    with pytest.raises(RuntimeError):
        freeze_baseline(s, p.id, b.id, h, "mcp")
    cur = get_baseline(s, p.id, b.id)
    assert (cur.status, cur.version, cur.canonical_sha256, cur.frozen_at) == ("working", 1, None, None)
    monkeypatch.undo()
    freeze_baseline(s, p.id, b.id, h, "mcp")
    events_before = len(_events(s, p))
    _failing_record_event(monkeypatch)
    with pytest.raises(RuntimeError):
        supersede_baseline(s, p.id, b.id, data, "mcp")
    assert get_baseline(s, p.id, b.id).status == "frozen"
    assert [x.revision for x in list_baselines(s, p.id)] == [1] and len(_events(s, p)) == events_before


def test_conflicting_mutations_write_no_audit_event(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    assert len(_events(s, p)) == 1
    with pytest.raises(ConflictError):
        review_baseline(s, p.id, b.id, 9, "mcp")
    with pytest.raises(ConflictError):
        freeze_baseline(s, p.id, b.id, "0" * 64, "mcp")
    with pytest.raises(ConflictError):
        supersede_baseline(s, p.id, b.id, _data(s, p), "mcp")
    assert len(_events(s, p)) == 1


def test_transition_is_compare_and_set(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    with pytest.raises(ConflictError, match="current_version is 1"):
        baselines_mod._transition(s, b, 5, ("working",), status="reviewed")
    assert get_baseline(s, p.id, b.id).status == "working"
    with pytest.raises(ConflictError):  # right version, wrong state
        baselines_mod._transition(s, b, 1, ("frozen",), status="superseded")


def test_revision_is_unique_per_proposal(s):
    p = _proposal(s)
    b = create_baseline(s, p.id, _data(s, p), "mcp")
    s.add(baselines_mod.EstimateBaseline(proposal_id=p.id, revision=b.revision, maturity="apd"))
    with pytest.raises(IntegrityError):
        s.commit()
    s.rollback()


def test_maturity_must_be_an_engine_state():
    req = RequirementInput(requirement=Requirement(r_id="R-001", provenance="client_stated"), title="t")
    with pytest.raises(ValueError):
        BaselineInput(purpose="budget", maturity="nonsense", validity_conditions="x", owner="o", boundary="b",
                      definition_snapshot_id=uuid4(), requirements=[req])
