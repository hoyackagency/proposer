import sys

from app.schemas.proposal_writer import ProposalDraft
from scripts import sandbox_planning_documents as sandbox


def test_sandbox_planning_documents_refuses_the_live_port(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["sandbox_planning_documents.py", "--base-url", "http://localhost:8000/api/v1"])
    assert sandbox.main() == 2
    assert "refusing to run against port 8000" in capsys.readouterr().err


def test_short_draft_is_valid_and_bound_to_the_engine_run() -> None:
    run_id = "b5f319bd-2f0a-4d64-948d-a88f7aaef18c"
    draft = ProposalDraft.model_validate(sandbox.short_draft(run_id))
    assert draft.engine_run_id == run_id
    assert draft.pricing_model is None
    assert "synthetic" in draft.overview_objectives
    assert "no approval" in draft.executive_summary


def test_fixture_seeder_uses_uuid_ownership_and_marks_the_draft_synthetic(db_session) -> None:
    from sqlmodel import select

    from app.models import AgentRun, Client, PlanningDocument, Proposal, ProposalDefinitionSnapshot

    client = Client(company_name="Synthetic fixture client")
    db_session.add(client)
    db_session.commit()
    db_session.refresh(client)
    proposal = Proposal(client_id=client.id, title="Synthetic fixture proposal", msa_template="none")
    db_session.add(proposal)
    db_session.commit()
    db_session.refresh(proposal)
    snapshot = ProposalDefinitionSnapshot(
        proposal_id=proposal.id,
        text="Synthetic source",
        manifest_json="[]",
        definition_hash="fixture-hash",
    )
    db_session.add(snapshot)
    db_session.commit()
    db_session.refresh(snapshot)
    run_id = "b5f319bd-2f0a-4d64-948d-a88f7aaef18c"
    responses = sandbox.json.loads((sandbox.FIXTURES / "planning" / "responses.json").read_text(encoding="utf-8"))

    sandbox.seed_fixtures({
        "proposal_id": str(proposal.id),
        "definition_snapshot_id": str(snapshot.id),
        "documents": {"lean_canvas": responses["lean_canvas"]},
        "draft": sandbox.short_draft(run_id),
    })

    document = db_session.exec(select(PlanningDocument)).one()
    assert document.proposal_id == proposal.id
    assert document.current_version == 1
    assert document.versions[0].definition_snapshot_id == snapshot.id
    assert document.versions[0].agent_run_id is None
    writer = db_session.exec(select(AgentRun).where(AgentRun.agent_name == "proposal_writer")).one()
    assert writer.model_used == sandbox.MODEL_LABEL
    assert writer.tokens_used == 0
    assert sandbox.json.loads(writer.input_json)["model_calls"] == 0
    assert ProposalDraft.model_validate_json(writer.output_json).engine_run_id == run_id
