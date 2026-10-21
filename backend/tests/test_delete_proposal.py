"""DELETE /proposals/{id} (WS15 Task 5): refuse while a review worker holds the proposal's evidence, then one
session.delete that the database cascades, one commit, and only then the files: the generated documents (never one
another proposal's row still names) and the visuals directory. The adversarial worker settles nothing for a panel
whose proposal vanished under it."""

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

import app.core.db as db
from app.core.config import get_settings
from app.main import app
from app.models import Client, GeneratedDocument, Proposal, ProposalVisualCandidate, ProposalVisualRequest
from app.models.adversarial import ReviewAnswerPass, ReviewPanel
from app.services import document_storage
from app.services.adversarial.service import guard_proposal_delete
from app.services.adversarial.worker import ProposalGone, process_panel, unchanged
from app.services.visuals import storage as visual_storage, worker as visual_worker
from test_adversarial import FakeTransport, env, launch, reset  # noqa: F401
from tests.full_proposal import CHILD_FKS, _count, build_full_proposal, child_counts, tree_ids

ACTIVE_PANEL = "Cancel the active adversarial review before deleting this proposal"
RUNNING_PASS = "Wait for the owner-answer pass to finish before deleting this proposal"


@pytest.fixture
def out(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "out"
    directory.mkdir()
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(directory))
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(tmp_path / "assets"))
    return directory


def http() -> TestClient:
    return TestClient(app)


def delete(proposal_id):
    return http().delete(f"/api/v1/proposals/{proposal_id}")


def write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(path.name)
    return path


def proposal(session: Session, title: str = "Acme build", client_id=None) -> Proposal:
    if client_id is None:
        client = Client(company_name="Acme")
        session.add(client)
        session.flush()
        client_id = client.id
    item = Proposal(client_id=client_id, title=title)
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


def document(session: Session, proposal_id, path: Path, fmt: str = "pdf", superseded_by=None) -> GeneratedDocument:
    row = GeneratedDocument(proposal_id=proposal_id, format=fmt, storage_key=path.name, filename=path.name,
                            superseded_by=superseded_by)
    session.add(row)
    session.commit()
    return row


def settle_reviews(session: Session, proposal_id) -> None:
    """build_full_proposal's panel and answer pass are queued (the model defaults); a settled review frees the delete."""
    for panel in session.exec(select(ReviewPanel).where(ReviewPanel.proposal_id == proposal_id)).all():
        panel.status = "completed"
        session.add(panel)
    for item in session.exec(select(ReviewAnswerPass).where(ReviewAnswerPass.proposal_id == proposal_id)).all():
        item.status = "completed"
        session.add(item)
    session.commit()


def test_delete_removes_rows_and_files_and_keeps_ledger(out) -> None:
    with Session(db.engine) as session:
        full = build_full_proposal(session)
        pid = full.id
        other_id = session.exec(select(Proposal.id).where(Proposal.id != pid)).one()
        settle_reviews(session, pid)
        pdf = write(out / "everything-1.0.pdf")
        by_products = [write(out / "everything-1.0.print.html"), write(out / "everything-1.0.md")]
        docx = write(out / "everything-1.0.docx")
        row = session.exec(select(GeneratedDocument).where(GeneratedDocument.proposal_id == pid)).one()
        row.storage_key, row.filename = pdf.name, pdf.name
        session.add(row)
        session.commit()
        document(session, pid, docx, "docx")
        kept = write(out / "left-alone-1.0.pdf")
        document(session, other_id, kept)
    visuals = write(visual_storage.proposal_dir(pid) / "c.preview.jpg").parent
    other_visuals = write(visual_storage.proposal_dir(other_id) / "c.preview.jpg").parent
    with db.engine.connect() as connection:
        ids = tree_ids(connection, pid)

    response = delete(pid)

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "deleted", "proposal_id": str(pid)}
    with db.engine.connect() as connection:
        assert child_counts(connection, ids) == {f"{t}.{c}": 0 for t, c in CHILD_FKS}
        assert _count(connection, "llm_call", "proposal_id", [pid]) == 2
        assert _count(connection, "agentrun", "proposal_id", [other_id]) == 1
        assert _count(connection, "generateddocument", "proposal_id", [other_id]) == 1
    with Session(db.engine) as session:
        assert session.get(Proposal, pid) is None and session.get(Proposal, other_id) is not None
    assert not pdf.exists() and not docx.exists() and not any(p.exists() for p in by_products)
    assert not visuals.exists()
    assert kept.exists() and other_visuals.exists()


def test_delete_of_a_missing_proposal_is_404(out) -> None:
    assert delete(uuid4()).status_code == 404


def test_delete_refuses_active_panel_409(out) -> None:
    with Session(db.engine) as session:
        pid = build_full_proposal(session).id
        settle_reviews(session, pid)
        panel = session.exec(select(ReviewPanel).where(ReviewPanel.proposal_id == pid)).one()
        panel.status = "running"
        session.add(panel)
        session.commit()
    response = delete(pid)
    assert response.status_code == 409 and response.json()["detail"] == ACTIVE_PANEL
    with Session(db.engine) as session:
        assert session.get(Proposal, pid) is not None


def test_delete_refuses_running_answer_pass_409(out) -> None:
    with Session(db.engine) as session:
        pid = build_full_proposal(session).id
        settle_reviews(session, pid)
        item = session.exec(select(ReviewAnswerPass).where(ReviewAnswerPass.proposal_id == pid)).one()
        item.status = "running"
        session.add(item)
        session.commit()
    response = delete(pid)
    assert response.status_code == 409 and response.json()["detail"] == RUNNING_PASS
    with Session(db.engine) as session:
        assert session.get(Proposal, pid) is not None


def test_guard_proposal_delete_passes_a_settled_review(out) -> None:
    with Session(db.engine) as session:
        pid = build_full_proposal(session).id
        with pytest.raises(ValueError, match=ACTIVE_PANEL):
            guard_proposal_delete(session, pid)  # the panel is queued
        settle_reviews(session, pid)
        assert guard_proposal_delete(session, pid) is None


def test_delete_keeps_file_named_by_another_proposal(out) -> None:
    shared = write(out / "acme-build-1.0.pdf")
    with Session(db.engine) as session:
        first = proposal(session)
        second = proposal(session, client_id=first.client_id)
        first_id, second_id = first.id, second.id
        # Before WS15 the second export wrote over the first's file: the first row is superseded by the second.
        document(session, first_id, shared, superseded_by=document(session, second_id, shared).id)
    assert delete(first_id).status_code == 200
    assert shared.exists()
    assert delete(second_id).status_code == 200
    assert not shared.exists()


def test_delete_with_many_rows_on_one_file_removes_it_once(out) -> None:
    pdf = write(out / "acme-build-1.0.pdf")
    with Session(db.engine) as session:
        pid = proposal(session).id
        live = document(session, pid, pdf).id
        for _ in range(4):
            document(session, pid, pdf, superseded_by=live)
    response = delete(pid)
    assert response.status_code == 200, response.text
    assert not pdf.exists()
    with Session(db.engine) as session:
        assert session.exec(select(GeneratedDocument)).all() == []


def test_delete_during_running_visuals_request(out) -> None:
    with Session(db.engine) as session:
        pid = proposal(session).id
        session.add(ProposalVisualRequest(proposal_id=pid, status="writing"))
        candidate = ProposalVisualCandidate(proposal_id=pid, slot="cover", scene="s", prompt="p", model="m",
                                            resolution="1K", aspect_ratio="16:9", seed=1, status="submitted")
        session.add(candidate)
        session.commit()
        candidate_id = candidate.id
    assert delete(pid).status_code == 200
    # The worker's late result for the vanished candidate: the ready update finds nothing and writes nothing.
    names = {field: f"{candidate_id}{suffix}" for field, suffix in visual_storage.SUFFIXES.items()}
    assert visual_worker._update(db.engine, candidate_id, status="ready", completed_at=None, width=1, height=1,
                                 **names) is False
    assert not visual_storage.proposal_dir(pid).exists()
    # The worker had already written the files (mkdir recreates the directory after the delete's rmtree): they go, and so does the directory.
    visual_storage.write_candidate(pid, candidate_id, SimpleNamespace(print_jpeg=b"p", preview_jpeg=b"v"))
    assert visual_storage.proposal_dir(pid).exists()
    visual_storage.delete_candidate_files(pid, candidate_id)
    visual_storage.remove_empty_proposal_dir(pid)
    assert not visual_storage.proposal_dir(pid).exists()


def test_files_to_remove_names_the_files_and_unlinks_nothing(out) -> None:
    pdf = write(out / "acme-build-1.0.pdf")
    by_products = [write(out / "acme-build-1.0.print.html"), write(out / "acme-build-1.0.md")]
    with Session(db.engine) as session:
        row = document(session, proposal(session).id, pdf)
        paths = document_storage.files_to_remove(session, row)
    assert paths == [pdf.resolve(), *(p.resolve() for p in by_products)]
    assert pdf.exists() and all(p.exists() for p in by_products)
    document_storage.remove(paths + paths)  # a path removed twice is not an error
    assert not pdf.exists() and not any(p.exists() for p in by_products)


def test_resolve_and_root(out) -> None:
    assert document_storage.root() == out.resolve()
    assert document_storage.resolve("acme.pdf") == out.resolve() / "acme.pdf"
    assert document_storage.resolve(str(out / "x.pdf")) == out.resolve() / "x.pdf"
    assert document_storage.resolve("/app/generated_documents/x.pdf") == out.resolve() / "x.pdf"  # a pre-0006 key
    assert document_storage.resolve("generated_documents/x.pdf") == out.resolve() / "x.pdf"


def test_worker_skips_vanished_panel(env) -> None:
    engine, pid = env
    panel_id = launch(env)
    with Session(engine) as session:
        session.delete(session.get(Proposal, pid))
        session.commit()
    process_panel(engine, panel_id, FakeTransport)
    with Session(engine) as session:
        assert session.get(ReviewPanel, panel_id) is None


def test_worker_stops_quietly_when_the_proposal_vanishes_mid_step(env) -> None:
    engine, pid = env
    panel_id = launch(env)

    def vanishing(cfg):
        # The proposal goes after the panel was claimed: the next write finds no panel row to settle.
        with Session(engine) as session:
            session.delete(session.get(Proposal, pid))
            session.commit()
        return FakeTransport(cfg)

    process_panel(engine, panel_id, vanishing)
    with Session(engine) as session:
        assert session.get(ReviewPanel, panel_id) is None
    assert FakeTransport.calls == []


def test_unchanged_raises_proposal_gone(env) -> None:
    engine, _ = env
    with Session(engine) as session:
        panel = ReviewPanel(proposal_id=uuid4(), base_run_id=uuid4(), config_json="{}", request_json="{}",
                            baseline_hash="h")
        with pytest.raises(ProposalGone):
            unchanged(session, panel)
