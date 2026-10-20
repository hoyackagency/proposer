"""WS11 spec section 6: the review benchmark script, offline and as a dry-run master revision that saves nothing."""

from sqlalchemy import func
from sqlmodel import Session, SQLModel, select

from app.core import db
from app.models.adversarial import ReviewRound
from app.schemas.adversarial import FindingDecision, MasterRevision, RevisionEdit
from app.services.adversarial import revision as revision_module
from app.services.adversarial.worker import process_panel
from scripts import review_benchmark
from tests.test_adversarial import EXEC_CLAIM, FakeTransport, env, launch, no_commitments, reset  # noqa: F401 (fixtures)


def reviewed_round(env, monkeypatch):
    """A completed review round with the four MULTI findings (one reviewer), no master revision."""
    monkeypatch.setattr(db, "engine", env[0])
    FakeTransport.behavior = "multi"
    panel = launch(env, master_revision=False)
    process_panel(env[0], panel, FakeTransport)
    with Session(env[0]) as s:
        return s.exec(select(ReviewRound).where(ReviewRound.panel_id == panel)).one().id


def row_counts(engine) -> dict[str, int]:
    with Session(engine) as s:
        return {t.name: s.exec(select(func.count()).select_from(t)).one() for t in SQLModel.metadata.sorted_tables}


def test_offline_prints_findings_claims_and_sections(env, monkeypatch, capsys):
    round_id = reviewed_round(env, monkeypatch)
    assert review_benchmark.main([str(round_id)]) == 0
    out = capsys.readouterr().out.splitlines()
    # Four findings in four sections, one claim each; the two high ones are material.
    assert out[0] == "findings 4 → claims 4 (material 2)", out
    assert out[2:4] == ["| section | findings | claims | material |", "|---|---|---|---|"], out
    rows = [line.split(" | ") for line in out[4:]]
    assert len(rows) == 4 and sum(int(r[1]) for r in rows) == 4 and sum(int(r[3].rstrip(" |")) for r in rows) == 2, out


def test_unknown_round_exits_1(env, monkeypatch, capsys):
    monkeypatch.setattr(db, "engine", env[0])
    assert review_benchmark.main(["00000000-0000-0000-0000-000000000000"]) == 1
    assert "not found" in capsys.readouterr().err


def test_revise_is_a_dry_run(env, monkeypatch, capsys):
    round_id = reviewed_round(env, monkeypatch)
    calls = []

    def fake_writer(prepared):
        calls.append("writer")
        decisions = [FindingDecision(cluster_key=c["cluster_key"], decision="apply" if c["quote"] == EXEC_CLAIM else "owner_needed",
                                     rationale="Scripted.") for c in prepared.findings]
        keys = [c["cluster_key"] for c in prepared.findings if c["quote"] == EXEC_CLAIM]
        edit = RevisionEdit(section="executive_summary", content="Proposed approach with buyer acceptance.", cluster_keys=keys)
        return MasterRevision(decisions=decisions, edits=[edit], summary="Scripted dry run.")

    def fake_auditor(prepared, request):
        calls.append("auditor")
        return no_commitments(request.prompt)

    monkeypatch.setattr(revision_module, "call_writer", fake_writer)
    monkeypatch.setattr(revision_module, "call_auditor", fake_auditor)
    before = row_counts(env[0])
    assert review_benchmark.main([str(round_id), "--revise"]) == 0
    assert row_counts(env[0]) == before
    assert calls == ["writer", "auditor"]
    out = capsys.readouterr().out
    assert "decisions: applied 1, declined_outside_offer 0, owner_needed 3, not_sent 0" in out, out
    assert "share = (applied + declined_outside_offer) / material claims = 1/2 = 50%" in out, out


def test_revise_failure_exits_2(env, monkeypatch, capsys):
    round_id = reviewed_round(env, monkeypatch)

    def failing_writer(prepared):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(revision_module, "call_writer", failing_writer)
    before = row_counts(env[0])
    assert review_benchmark.main([str(round_id), "--revise"]) == 2
    assert row_counts(env[0]) == before
    assert "gateway down" in capsys.readouterr().err
