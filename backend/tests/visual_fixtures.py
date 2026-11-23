"""Shared fixtures for WS5 visuals tests: an in-memory DB with a standard proposal and a real stored draft."""

import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

import app.services.document_service as document_service
from app.core.config import get_settings
from app.core.db import get_session, make_engine as db_make_engine
from app.main import app
from app.models import AgentRun, Client, Proposal
from app.schemas.proposal_writer import ProposalDraft
from app.services.visuals.comfy import ComfyCreditsExhausted, ComfyError, map_status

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
    """SQLite with foreign keys on (app.core.db.make_engine), so deleting a proposal cascades as on Postgres."""
    engine = db_make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    return engine


def seed_standard(session: Session, *, draft: ProposalDraft | None = DRAFT) -> Proposal:
    """A client, a standard proposal and (unless draft is None) a stored writer draft that never queues a review."""
    client = Client(company_name="Lighting Maintenance Inc.", legal_name="Lighting Maintenance, Inc.",
                    contact_name="Michael Yoder", website="https://www.lmi.com",
                    industry="Commercial electrical contracting", location="Maryland and Virginia")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="LMI Automation", support_annual_percent=15.0)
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
    # The cover's Hoyack logo is the owner's brand file at <repo>/assets/logo-light.png (gitignored; Docker mounts it
    # read-only at /assets). A checkout without it exports a cover with no logo picture, so the cover-sizing test has
    # no inline shape to measure. A stand-in PNG keeps the export shaped as in production.
    logo = tmp_path / "logo-light.png"
    logo.write_bytes(gradient_png(520, 160))
    monkeypatch.setattr(document_service, "LOGO_PATH", logo)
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


def add_candidate(session, proposal_id, slot: str = "cover", status: str = "ready"):
    """A candidate row; a ready one gets real files under the patched client_assets_dir."""
    from app.models.visual import ProposalVisualCandidate
    from app.services.visuals import images, slots, storage

    candidate = ProposalVisualCandidate(proposal_id=proposal_id, slot=slot, scene="A calm scene " * 4, prompt="p",
                                        model="gemini-3-pro-image-preview", resolution="2K",
                                        aspect_ratio=slots.get(slot).aspect_ratio, seed=1, status=status)
    session.add(candidate)
    session.commit()
    session.refresh(candidate)
    if status == "ready":
        processed = images.process(gradient_png(640, 272), slots.get(slot).final_ratio)
        for name, value in storage.write_candidate(proposal_id, candidate.id, processed).items():
            setattr(candidate, name, value)
        candidate.width, candidate.height = processed.width, processed.height
        session.add(candidate)
        session.commit()
        session.refresh(candidate)
    return candidate


def place_all(session, proposal) -> None:
    """Approve a ready candidate in every active slot (the cover)."""
    from app.services.visuals import service, slots

    for key in slots.ACTIVE_KEYS:
        service.pick(session, proposal, key, add_candidate(session, proposal.id, key).id)


def place_legacy(session, proposal) -> None:
    """The rows a six-slot proposal left behind: a picked, ready candidate per retired key (concepts with captions).
    Written directly, because the service refuses picks and captions on retired keys."""
    from app.services.visuals import service, slots

    for key in slots.LEGACY_KEYS:
        row = service.slot_row(session, proposal.id, key)
        row.approved_candidate_id = add_candidate(session, proposal.id, key).id
        if key in slots.CONCEPT_KEYS:
            row.caption = f"Caption for {key}"
        session.add(row)
    session.commit()


class FakeComfy:
    def __init__(self) -> None:
        self.submitted: list[str] = []
        self.submit_calls = 0  # every submit offered to Comfy, refused ones included (submitted holds only the accepted)
        self.default = "success"
        self.fail_submit = 0
        self.credits_exhausted = False  # every submit is refused with HTTP 402
        self.image = gradient_png(320, 136)
        self.on_fetch = None

    def submit(self, prompt, *, model, seed, aspect_ratio, resolution):
        self.submit_calls += 1
        if self.credits_exhausted:  # the 2026-10-25 outage reply
            raise ComfyCreditsExhausted('Comfy Cloud returned HTTP 402: {"error":{"message":"Subscription or credits required '
                                        'to queue workflows","type":"PAYMENT_REQUIRED"}}')
        if self.fail_submit:
            self.fail_submit -= 1
            raise ComfyError("network down")
        self.submitted.append(prompt)
        return f"job-{len(self.submitted)}"

    def status(self, prompt_id):
        return map_status(self.default), self.default

    def fetch_image(self, prompt_id):
        if self.on_fetch:
            self.on_fetch()
        return self.image

    def close(self) -> None:
        pass
