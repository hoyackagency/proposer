import json

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.canonical import canonical_json
from app.estimation.engine.schemas import ElementaryProcess, Requirement
from app.estimation.engine.sizing import _normalise_ws
from app.models import Client, Proposal
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services.proposal_definition import definition_digest
from app.services.engine_runs import service
from app.services.engine_runs.schemas import RequirementInput
from app.services.estimation_evidence.baselines import BaselineInput, create_baseline, freeze_baseline, preview_hash
from tests.engine_run_fixtures import synthetic_input
from tests.test_estimation_canonical import FIXTURE


def snapshot_for(data) -> str:
    quotes = []
    for item in data.runs[0].items():
        quotes.append(item.quote)
        if isinstance(item, ElementaryProcess):
            quotes.extend(item.flag_quotes.values())
    return "\n\n".join(quotes)


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        yield session, proposal


def _snapshot(session, proposal, text):
    snap = ProposalDefinitionSnapshot(proposal_id=proposal.id, text=text, manifest_json="[]",
                                      definition_hash=definition_digest(text, []))
    session.add(snap)
    session.commit()
    session.refresh(snap)
    return snap


def _baseline(session, proposal, data, snapshot_text, freeze=True, currency="USD"):
    snap = _snapshot(session, proposal, snapshot_text)
    b = create_baseline(session, proposal.id, BaselineInput(
        purpose="budget", maturity="apd", validity_conditions="90 days", owner="Brandon", boundary="Web app",
        currency=currency, definition_snapshot_id=snap.id, requirements=data.requirements), "mcp")
    if freeze:
        b = freeze_baseline(session, proposal.id, b.id, preview_hash(b), "mcp")
    return b, snap


def test_bound_run_completes_and_records_locators(db):
    session, proposal = db
    data = synthetic_input()
    text = snapshot_for(data)
    b, snap = _baseline(session, proposal, data, text)
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))
    assert run.status == "complete" and run.baseline_id == b.id
    locators = json.loads(run.artifacts_json)["quote_locators"]
    norm = _normalise_ws(text)
    items = {i.item_id: i for i in data.runs[0].items()}
    assert set(locators) == set(items)
    for item_id, loc in locators.items():
        assert loc["snapshot_id"] == str(snap.id)
        assert norm[loc["offset"]:loc["offset"] + loc["length"]] == _normalise_ws(items[item_id].quote)


def test_bound_run_with_unquoted_item_needs_review(db):
    session, proposal = db
    data = synthetic_input()
    b, _ = _baseline(session, proposal, data, snapshot_for(data))
    first = data.runs[0]
    ep = first.elementary_processes[0].model_copy(update={"quote": "A sentence nobody wrote."})
    altered = first.model_copy(update={"elementary_processes": [ep, *first.elementary_processes[1:]]})
    data = data.model_copy(update={"runs": [altered, *data.runs[1:]]})
    run = service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))
    assert run.status == "needs_review"
    codes = {i["rule"] for e in run.outputs["validate"] for i in e["blocking"]}
    assert "quote_not_in_snapshot" in codes


def test_run_with_other_proposals_baseline_is_rejected(db):
    session, proposal = db
    data = synthetic_input()
    other = Proposal(client_id=proposal.client_id, title="Other")
    session.add(other)
    session.commit()
    b, _ = _baseline(session, other, data, snapshot_for(data))
    with pytest.raises(LookupError):
        service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))


def test_run_with_working_baseline_is_rejected(db):
    session, proposal = db
    data = synthetic_input()
    b, _ = _baseline(session, proposal, data, snapshot_for(data), freeze=False)
    with pytest.raises(ValueError, match="bind a frozen baseline"):
        service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))


def test_run_requirements_must_match_baseline(db):
    session, proposal = db
    data = synthetic_input()
    b, _ = _baseline(session, proposal, data, snapshot_for(data))
    changed = [data.requirements[0].model_copy(update={"title": "Different title"}), *data.requirements[1:]]
    with pytest.raises(ValueError, match="differ from baseline revision 1"):
        service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id, "requirements": changed}))


def test_deleted_snapshot_blocks(db):
    session, proposal = db
    data = synthetic_input()
    b, snap = _baseline(session, proposal, data, snapshot_for(data))
    session.delete(session.get(ProposalDefinitionSnapshot, snap.id))
    session.commit()
    with pytest.raises(ValueError, match="source snapshot is missing"):
        service.create_run(session, proposal.id, data.model_copy(update={"baseline_id": b.id}))


def test_unbound_run_is_unchanged(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    assert run.baseline_id is None
    assert canonical_json(run.outputs) == FIXTURE.read_text(encoding="utf-8")
