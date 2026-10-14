"""Shared fixtures for WS5 visuals tests: an in-memory DB with a standard proposal and a real stored draft."""

import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.config import get_settings
from app.core.db import get_session
from app.main import app
from app.models import AgentRun, Client, Proposal
from app.schemas.proposal_writer import ProposalDraft

DRAFT = ProposalDraft(
    overview_objectives="LMI runs five service locations and wants routine follow-up off the CEO's desk.",
    issues_you_face="Completed work sits unbilled and new leads wait for an owner.",
    solutions_that_define_success="One customer record connects billing, fleet and intake.",
    scope_limitations=["Hosting is excluded."],
    pricing="| Milestone | Hours | Estimate |\n| --- | ---: | ---: |\n| M1 | 10 | $1,600 |",
    executive_summary="A connected operation for LMI.",
    adversarial_estimate_notes=[],
)


def make_engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    return engine


def seed_standard(session: Session, *, draft: ProposalDraft | None = DRAFT) -> Proposal:
    """A client, a standard proposal and (unless draft is None) a stored writer draft that never queues a review."""
    client = Client(company_name="Lighting Maintenance Inc.", legal_name="Lighting Maintenance, Inc.",
                    contact_name="Michael Yoder", website="https://www.lmi.com",
                    industry="Commercial electrical contracting", location="Maryland and Virginia")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="LMI Automation")
    session.add(proposal)
    session.commit()
    session.refresh(proposal)
    if draft is not None:
        session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer",
                             input_json=json.dumps({"source": "import"}), output_json=draft.model_dump_json()))
        session.commit()
    return proposal


@pytest.fixture
def visual_db(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(tmp_path / "assets"))
    monkeypatch.setattr(get_settings(), "generated_documents_dir", str(tmp_path / "out"))
    engine = make_engine()
    with Session(engine) as session:
        proposal = seed_standard(session)
        yield SimpleNamespace(engine=engine, session=session, proposal=proposal, tmp_path=tmp_path)


@pytest.fixture
def visual_api(visual_db):
    app.dependency_overrides[get_session] = lambda: visual_db.session
    try:
        yield SimpleNamespace(http=TestClient(app), **vars(visual_db))
    finally:
        app.dependency_overrides.clear()


def _png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def noise_png(width: int, height: int) -> bytes:
    """A busy image: no flat rows or columns, so nothing is trimmed (compresses badly; keep it small)."""
    return _png(Image.effect_noise((width, height), 80).convert("RGB"))


def gradient_png(width: int = 640, height: int = 272) -> bytes:
    """A smooth image that varies along both axes: nothing is trimmed and it compresses well."""
    horizontal = Image.linear_gradient("L").rotate(90, expand=True).resize((width, height))
    vertical = Image.linear_gradient("L").resize((width, height))
    return _png(Image.merge("RGB", (horizontal, vertical, Image.new("L", (width, height), 128))))
