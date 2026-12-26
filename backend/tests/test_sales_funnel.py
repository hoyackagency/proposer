"""Signed Sales-Funnel-Hub handoffs create one queued proposal and publish its status."""

import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from threading import Barrier
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from app.core.config import get_settings
from app.models import (Campaign, CatalogItem, Client, GeneratedDocument, OfferingItem, Proposal, QuoteLine,
                        SalesFunnelHandoff, WriteJob)
from app.services import sales_funnel
from app.services.commercial import validity_sentence
from app.services.export_check.model import CheckReport, ExportBlocked
from app.services.offers import OfferRefused
from tests.settings_fixtures import OWNERS, PEOPLE

SECRET = "sales-funnel-test-secret"
SOURCE_ID = uuid.uuid4()
ORGANIZATION_ID = uuid.uuid4()
# Its owner membership, as core.organization_owner would answer (the conftest's _organization_owners fake).
OWNERS[ORGANIZATION_ID] = SALES_OWNER = uuid.uuid4()


def rated(engine, organization_id=ORGANIZATION_ID, rate=140.0) -> None:
    """The workspace has a default billing rate: a handoff with no rate for its prospect is refused
    (tests/test_billing_rate_resolver.py), so the tests of an accepted handoff give their workspace one."""
    from tests.settings_fixtures import with_commercial

    with Session(engine) as session:
        with_commercial(session, organization_id, default_billing_rate=rate)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    import app.core.db as db

    item = db.make_engine(f"sqlite:///{tmp_path / 'sales-funnel.db'}")
    SQLModel.metadata.create_all(item)
    rated(item)
    monkeypatch.setattr(db, "engine", item)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", SECRET)
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_organization_id", ORGANIZATION_ID)
    yield item
    item.dispose()


@pytest.fixture
def api(engine):
    from app.api.deps import get_session
    from app.main import app

    def session():
        with Session(engine) as item:
            yield item

    app.dependency_overrides[get_session] = session
    yield TestClient(app)
    app.dependency_overrides.pop(get_session, None)


def brief(*, name="Acme Homes", revision=1, source_id=SOURCE_ID, organization_id=ORGANIZATION_ID,
          handed_off_by=None, offering_id=None) -> bytes:
    value = {
        "briefVersion": 1 if handed_off_by is None else 2,
        "sourceSystem": "sales-funnel-hub",
        "sourceId": str(source_id),
        "organizationId": str(organization_id),
        **({} if handed_off_by is None else {"handedOffBy": str(handed_off_by)}),
        **({} if offering_id is None else {"offeringId": str(offering_id)}),
        "presentationVersionId": str(uuid.uuid4()),
        "presentationVersion": "1",
        "submissionRevision": revision,
        "status": "submitted",
        "prospectName": name,
        "label": "New website",
        "submittedAt": "2031-06-01T12:00:00.000Z",
        "updatedAt": "2031-06-01T12:00:00.000Z",
        "sections": [
            {
                "key": "big_picture",
                "title": "The big picture",
                "answers": [
                    {
                        "key": "goal",
                        "question": "What do you need to accomplish?",
                        "answer": "Replace duplicate spreadsheet entry with one workflow.",
                        "selectedLabel": None,
                    }
                ],
            }
        ],
        "discovery": {},
        "qualificationFlags": [],
        "contentHash": "",
    }
    hashed = {key: item for key, item in value.items() if key not in {"contentHash", "updatedAt"}}
    value["contentHash"] = hashlib.sha256(
        json.dumps(hashed, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def headers(
    body: bytes,
    *,
    method="POST",
    path="/api/v1/integrations/sales-funnel-hub/handoffs",
    idempotency=True,
    idempotency_key=None,
    organization_id=ORGANIZATION_ID,
    secret=SECRET,
) -> dict:
    timestamp = str(int(time.time()))
    key = (
        (f"sales-funnel-hub:{SOURCE_ID}:1:abc" if idempotency_key is None else idempotency_key)
        if idempotency
        else ""
    )
    material = f"v1\n{timestamp}\n{method}\n{path}\n{organization_id}\n{key}\n".encode() + body
    signature = hmac.new(secret.encode(), material, hashlib.sha256).hexdigest()
    return {
        "content-type": "application/json",
        "x-sales-funnel-organization-id": str(organization_id),
        "x-sales-funnel-timestamp": timestamp,
        "x-sales-funnel-signature": f"sha256={signature}",
        **({"idempotency-key": key} if idempotency else {}),
    }


def receive(api, body: bytes, **kwargs):
    return api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=body,
        headers=headers(body, **kwargs),
    )


def test_handoff_binds_an_active_offering_in_the_signed_workspace(api, engine):
    with Session(engine) as session:
        own = Campaign(name="Consulting", kind="offering", offering_key="consulting", organization_id=ORGANIZATION_ID)
        other = Campaign(name="Another workspace", kind="offering", offering_key="consulting", organization_id=uuid.uuid4())
        session.add_all([own, other])
        session.flush()
        own_id, other_id = own.id, other.id
        session.commit()
    base = "/api/v1/integrations/sales-funnel-hub/handoffs/offerings"
    path = f"{base}/{own_id}"
    unsigned = {"X-Sales-Funnel-Organization-Id": str(ORGANIZATION_ID)}
    assert api.get(path, headers=unsigned).status_code == 400
    for identifier, status in ((own_id, 200), (other_id, 404)):
        path = f"{base}/{identifier}"
        assert api.get(path, headers=headers(b"", method="GET", path=path, idempotency=False)).status_code == status
    assert receive(api, brief(offering_id=other_id)).status_code == 404
    accepted = receive(api, brief(offering_id=own_id))
    assert accepted.status_code == 202
    with Session(engine) as session:
        proposal = session.get(Proposal, uuid.UUID(accepted.json()["proposalId"]))
        assert proposal.offering_id == own_id
        assert json.loads(proposal.campaign_ids_json) == [str(own_id)]


def status(api, handoff_id: str):
    path = f"/api/v1/integrations/sales-funnel-hub/handoffs/{handoff_id}"
    return api.get(
        path,
        headers=headers(b"", method="GET", path=path, idempotency=False),
    )


def test_signed_handoff_creates_one_client_proposal_and_job(api, engine):
    body = brief()
    created = receive(api, body)
    assert created.status_code == 202, created.text
    first = created.json()
    assert first["handoffId"] and first["proposalId"] and first["writeJobId"]
    assert first["statusPath"].endswith(f"/handoffs/{first['handoffId']}")

    repeated = receive(api, body)
    assert repeated.status_code == 202
    assert repeated.json() == first
    with Session(engine) as session:
        assert len(session.exec(select(SalesFunnelHandoff)).all()) == 1
        assert len(session.exec(select(Proposal)).all()) == 1
        assert len(session.exec(select(Client)).all()) == 1
        job = session.get(WriteJob, uuid.UUID(first["writeJobId"]))
        assert job.status == "queued"
        assert "Replace duplicate spreadsheet entry" in job.payload_json
        proposal = session.get(Proposal, uuid.UUID(first["proposalId"]))
        assert proposal.input_mode == "sales-funnel-hub"
        client = session.get(Client, proposal.client_id)
        assert (client.company_name, client.source_id) == ("Acme Homes", str(SOURCE_ID))
        # The signed organization owns what the handoff made (app/core/tenancy.py).
        assert proposal.organization_id == client.organization_id == ORGANIZATION_ID

    changed = receive(api, brief(name="A different brief"))
    assert changed.status_code == 409
    with Session(engine) as session:
        assert len(session.exec(select(Proposal)).all()) == 1


def test_signature_content_hash_and_configuration_are_checked_before_writes(api, engine, monkeypatch):
    body = brief()
    assert receive(api, body, secret="wrong").status_code == 401
    value = json.loads(body)
    value["contentHash"] = "0" * 64
    bad_hash = json.dumps(value, separators=(",", ":")).encode()
    assert receive(api, bad_hash).status_code == 400
    assert api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=body,
        headers=headers(body, idempotency=False),
    ).status_code == 400
    with Session(engine) as session:
        assert session.exec(select(SalesFunnelHandoff)).all() == []

    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signing_secret", None)
    assert receive(api, body).status_code == 503


def test_signature_contract_matches_the_sender_vector():
    sales_funnel.verify_signature(
        b'{"x":1}',
        "1700000000",
        "sha256=73f23b07c5e4f9ddffdcf974b19172172350cc06a94f31c93c39e37e8f598b2c",
        "shared-secret",
        method="POST",
        target="/api/v1/integrations/sales-funnel-hub/handoffs",
        organization_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        idempotency_key="key-1",
        now=1700000000,
    )


def test_signature_cannot_replay_across_method_path_body_or_idempotency_key(api):
    body = brief()
    signed = headers(body)
    status_path = f"/api/v1/integrations/sales-funnel-hub/handoffs/{uuid.uuid4()}"
    wrong_method = headers(body, path=status_path)
    assert api.get(status_path, headers=wrong_method).status_code == 401
    assert api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs?replay=1",
        content=body,
        headers=signed,
    ).status_code == 401
    assert api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=brief(name="changed"),
        headers=signed,
    ).status_code == 401
    assert api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=body,
        headers={**signed, "idempotency-key": "different"},
    ).status_code == 401


def test_idempotency_key_is_nonblank_ascii_and_bounded(api, engine):
    body = brief()
    for key in ("", "has space", "x" * 256):
        response = api.post(
            "/api/v1/integrations/sales-funnel-hub/handoffs",
            content=body,
            headers=headers(body, idempotency_key=key),
        )
        assert response.status_code == 400, (key, response.text)
    accepted = api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=body,
        headers=headers(body, idempotency_key="x" * 255),
    )
    assert accepted.status_code == 202, accepted.text
    with Session(engine) as session:
        assert len(session.exec(select(SalesFunnelHandoff)).all()) == 1


def test_organization_scopes_keys_sources_and_resource_reads(api, engine, tmp_path, monkeypatch):
    other_organization = uuid.uuid4()
    monkeypatch.setitem(OWNERS, other_organization, uuid.uuid4())
    rated(engine, other_organization)
    (tmp_path / str(ORGANIZATION_ID)).write_text(SECRET)
    (tmp_path / str(other_organization)).write_text("second-test-signer")
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signers_dir", tmp_path)
    first = receive(api, brief())
    assert first.status_code == 202
    same_key = f"sales-funnel-hub:{SOURCE_ID}:1:abc"
    other_body = brief(organization_id=other_organization)
    second = api.post(
        "/api/v1/integrations/sales-funnel-hub/handoffs",
        content=other_body,
        headers=headers(
            other_body,
            idempotency_key=same_key,
            organization_id=other_organization, secret="second-test-signer",
        ),
    )
    assert second.status_code == 202, second.text
    handoff_id = first.json()["handoffId"]
    path = f"/api/v1/integrations/sales-funnel-hub/handoffs/{handoff_id}"
    hidden = api.get(
        path,
        headers=headers(
            b"", method="GET", path=path, idempotency=False, organization_id=other_organization, secret="second-test-signer"
        ),
    )
    assert hidden.status_code == 404
    with Session(engine) as session:
        assert len(session.exec(select(SalesFunnelHandoff)).all()) == 2
        assert len(session.exec(select(Client)).all()) == 2


def test_concurrent_duplicate_delivery_is_atomic(api, engine, monkeypatch):
    body = brief()
    rendezvous = Barrier(2)
    receive_original = sales_funnel.receive

    def together(*args, **kwargs):
        rendezvous.wait(timeout=5)
        return receive_original(*args, **kwargs)

    monkeypatch.setattr(sales_funnel, "receive", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: receive(api, body), range(2)))

    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json() == responses[1].json()
    with Session(engine) as session:
        assert len(session.exec(select(Client)).all()) == 1
        assert len(session.exec(select(Proposal)).all()) == 1
        assert len(session.exec(select(WriteJob)).all()) == 1
        assert len(session.exec(select(SalesFunnelHandoff)).all()) == 1


def test_concurrent_conflicting_revision_returns_202_and_409(api, engine, monkeypatch):
    bodies = [brief(), brief(name="conflicting delivery")]
    rendezvous = Barrier(2)
    receive_original = sales_funnel.receive

    def together(*args, **kwargs):
        rendezvous.wait(timeout=5)
        return receive_original(*args, **kwargs)

    monkeypatch.setattr(sales_funnel, "receive", together)

    def post(position):
        body = bodies[position]
        return api.post(
            "/api/v1/integrations/sales-funnel-hub/handoffs",
            content=body,
            headers=headers(body, idempotency_key=f"conflict-{position}"),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(post, range(2)))
    assert sorted(response.status_code for response in responses) == [202, 409]
    with Session(engine) as session:
        assert len(session.exec(select(Client)).all()) == 1
        assert len(session.exec(select(Proposal)).all()) == 1
        assert len(session.exec(select(WriteJob)).all()) == 1
        assert len(session.exec(select(SalesFunnelHandoff)).all()) == 1


def test_status_moves_from_generating_to_ready_and_serves_the_document(
    api, engine, monkeypatch, tmp_path
):
    created = receive(api, brief()).json()
    generating = status(api, created["handoffId"])
    assert generating.status_code == 200
    assert generating.json()["status"] == "generating"

    markdown = Path(get_settings().generated_documents_dir) / "proposal.md"
    markdown.parent.mkdir(parents=True, exist_ok=True)
    markdown.write_text("# Acme proposal\n\nOne workflow.", encoding="utf-8")

    def generate(session, proposal_id):
        document = GeneratedDocument(
            proposal_id=proposal_id,
            format="md",
            storage_key="proposal.md",
            filename="acme-proposal.md",
        )
        session.add(document)
        session.commit()
        session.refresh(document)
        return document

    monkeypatch.setattr(sales_funnel, "generate_markdown", generate)
    fonts_asked = []

    def cached_preview(session, proposal_id, fonts="url"):
        fonts_asked.append(fonts)
        return "<html><h1>Acme proposal</h1></html>", '"etag"', "miss"

    monkeypatch.setattr(sales_funnel, "preview_html", cached_preview)
    monkeypatch.setattr(sales_funnel, "resolve", lambda key, proposal=None: markdown)
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(created["writeJobId"]))
        job.status = "completed"
        session.add(job)
        session.commit()

    published = status(api, created["handoffId"])
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "ready"
    assert published.json()["title"] == "Acme Homes — Sales Proposal"
    assert "One workflow" in published.json()["markdown"]
    assert published.json()["html"] == "<html><h1>Acme proposal</h1></html>"
    assert fonts_asked == ["url"]  # FB-32: the funnel reads the cached preview with URL fonts, as before
    document = published.json()["documents"][0]
    assert document["format"] == "md"

    document_url = f"/api/v1/integrations/sales-funnel-hub/handoffs/{created['handoffId']}/documents/{document['id']}"
    assert api.get(document_url).status_code == 400
    downloaded = api.get(
        document_url,
        headers=headers(b"", method="GET", path=document_url, idempotency=False),
    )
    assert downloaded.status_code == 200
    assert downloaded.content == markdown.read_bytes()


@pytest.mark.parametrize("block", [ExportBlocked(CheckReport(format="md")), OfferRefused("proposal_expired", "x")])
def test_a_block_a_person_can_clear_keeps_the_room_waiting(api, engine, monkeypatch, block):
    created = receive(api, brief()).json()
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(created["writeJobId"]))
        job.status = "completed"
        session.add(job)
        session.commit()

    def blocked(session, proposal_id):
        raise block

    monkeypatch.setattr(sales_funnel, "generate_markdown", blocked)
    answer = status(api, created["handoffId"]).json()
    assert (answer["status"], answer["error"]) == ("generating", None)

    def broken(session, proposal_id):
        raise RuntimeError("renderer")

    monkeypatch.setattr(sales_funnel, "generate_markdown", broken)
    assert status(api, created["handoffId"]).json()["status"] == "failed"  # a real fault still fails


@pytest.mark.parametrize("saved", ["Pricing. This proposal is valid until December 10, 2020.", "Pricing."])
def test_a_room_with_a_saved_file_waits_on_a_passed_date_and_then_states_the_new_one(api, engine, monkeypatch, tmp_path, saved):
    """The proposal's date is December 10, 2020; the saved file states it, or is from before there was one. Nothing is served while that date has passed; after a new date the file
    is written again, so the text and the page name the same day."""
    created = receive(api, brief()).json()
    text = {"old.md": saved}
    generated: list[str] = []

    def save(session, proposal_id, name):
        document = GeneratedDocument(proposal_id=proposal_id, format="md", storage_key=name, filename=name)
        session.add(document)
        session.commit()
        session.refresh(document)
        return document

    def generate(session, proposal_id):
        generated.append("new.md")
        text["new.md"] = f"Pricing. {validity_sentence(session.get(Proposal, proposal_id))}"
        return save(session, proposal_id, "new.md")

    def resolved(key, proposal=None):
        path = tmp_path / key
        path.write_text(text[key], encoding="utf-8")
        return path

    monkeypatch.setattr(sales_funnel, "generate_markdown", generate)
    monkeypatch.setattr(sales_funnel, "resolve", resolved)
    monkeypatch.setattr(sales_funnel, "preview_html", lambda *args: ("<html></html>", '"etag"', "miss"))
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(created["writeJobId"]))
        job.status = "completed"
        proposal = session.get(Proposal, uuid.UUID(created["proposalId"]))
        proposal.validity_mode, proposal.valid_until = "date", date(2020, 12, 10)
        session.add_all([job, proposal])
        session.commit()
        save(session, proposal.id, "old.md")
    waiting = status(api, created["handoffId"]).json()
    assert (waiting["status"], waiting["error"]) == ("generating", None) and "markdown" not in waiting
    with Session(engine) as session:
        proposal = session.get(Proposal, uuid.UUID(created["proposalId"]))
        proposal.valid_until, proposal.updated_at = date(2099, 2, 1), datetime.now(timezone.utc)
        session.add(proposal)
        session.commit()
    for _ in range(2):  # written again once, not at every question
        ready = status(api, created["handoffId"]).json()
        assert ready["status"] == "ready" and "valid until February 1, 2099" in ready["markdown"]
    assert generated == ["new.md"]


def test_a_room_file_goes_by_what_was_saved_while_it_waited_for_the_draft_lock(api, engine, monkeypatch, tmp_path):
    """Between the room's first read and the draft lock another request may save. A file saved in that moment is the
    room's file, and no second one is made; a date changed in that moment is the date the new file states; and while
    an owner's answers are being written into the draft in that moment, the room waits and no file is made."""
    created = receive(api, brief()).json()
    pid = uuid.UUID(created["proposalId"])
    text: dict[str, str] = {}
    generated: list[str] = []
    lock, meanwhile = sales_funnel.lock_proposal_drafts, []

    def save(session, name):
        session.add(GeneratedDocument(proposal_id=pid, format="md", storage_key=name, filename=name))
        session.commit()

    def generate(session, proposal_id):
        generated.append("new.md")
        text["new.md"] = f"Pricing. {validity_sentence(session.get(Proposal, proposal_id))}"
        save(session, "new.md")
        return session.exec(select(GeneratedDocument).where(GeneratedDocument.storage_key == "new.md")).one()

    def locked(session, proposal_id):  # another request's save lands after this one's first read, before its lock
        if meanwhile:
            with Session(engine) as other:
                meanwhile.pop()(other, other.get(Proposal, proposal_id))
                other.commit()
        lock(session, proposal_id)

    def resolved(key, proposal=None):
        path = tmp_path / key
        path.write_text(text[key], encoding="utf-8")
        return path

    def until(day):
        def change(other, proposal):
            proposal.validity_mode, proposal.valid_until, proposal.updated_at = "date", day, datetime.now(timezone.utc)
            other.add(proposal)
        return change

    monkeypatch.setattr(sales_funnel, "lock_proposal_drafts", locked)
    monkeypatch.setattr(sales_funnel, "generate_markdown", generate)
    monkeypatch.setattr(sales_funnel, "resolve", resolved)
    monkeypatch.setattr(sales_funnel, "preview_html", lambda *args: ("<html></html>", '"etag"', "miss"))
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(created["writeJobId"]))
        job.status = "completed"
        session.add(job)
        until(date(2099, 1, 1))(session, session.get(Proposal, pid))
        session.commit()
        text["other.md"] = f"Pricing. {validity_sentence(session.get(Proposal, pid))}"

    meanwhile.append(lambda other, proposal: save(other, "other.md"))  # no file at the first read, one at the lock
    ready = status(api, created["handoffId"]).json()
    assert ready["status"] == "ready" and "valid until January 1, 2099" in ready["markdown"] and generated == [], ready

    with Session(engine) as session:  # the file now states a date the proposal no longer has: it is written again
        until(date(2099, 3, 1))(session, session.get(Proposal, pid))
        session.commit()
    meanwhile.append(until(date(2099, 4, 1)))  # and the date changes once more before the lock
    ready = status(api, created["handoffId"]).json()
    assert ready["status"] == "ready" and "valid until April 1, 2099" in ready["markdown"], ready
    assert generated == ["new.md"]

    with Session(engine) as session:
        until(date(2099, 5, 1))(session, session.get(Proposal, pid))
        session.commit()
    guard, asked = sales_funnel.delivery_guard, []

    def answers_begin(session, proposal_id):  # an owner-answer pass starts writing the draft in that same moment
        asked.append(proposal_id)
        if len(asked) == 2:
            raise ValueError(sales_funnel.IN_PROGRESS)
        return guard(session, proposal_id)

    monkeypatch.setattr(sales_funnel, "delivery_guard", answers_begin)
    waiting = status(api, created["handoffId"]).json()
    assert (waiting["status"], waiting["error"]) == ("generating", None) and len(asked) == 2 and generated == ["new.md"]


def test_a_handoff_copies_the_services_required_price_items(api, engine):
    with Session(engine) as session:
        service = Campaign(name="Care", kind="offering", offering_key="care", organization_id=ORGANIZATION_ID)
        item = CatalogItem(organization_id=ORGANIZATION_ID, name="Monitoring", kind="service",
                           billing="monthly", unit_price=300)
        session.add_all([service, item])
        session.flush()
        session.add(OfferingItem(offering_id=service.id, item_id=item.id, requirement="required"))
        session.commit()
        service_id = service.id
    accepted = receive(api, brief(offering_id=service_id))
    assert accepted.status_code == 202, accepted.text
    with Session(engine) as session:
        lines = session.exec(select(QuoteLine).where(
            QuoteLine.proposal_id == uuid.UUID(accepted.json()["proposalId"]))).all()
        assert [line.name for line in lines] == ["Monitoring"]


def test_failed_generation_does_not_publish_the_writer_error(api, engine):
    created = receive(api, brief()).json()
    with Session(engine) as session:
        job = session.get(WriteJob, uuid.UUID(created["writeJobId"]))
        job.status = "failed"
        job.error = "an internal writer error"
        session.add(job)
        session.commit()

    response = status(api, created["handoffId"])
    assert response.json()["status"] == "failed"
    assert response.json()["error"] == sales_funnel.ROOM_ERROR
    assert "internal writer error" not in response.text

def test_signer_selection_is_bound_to_organization(api, engine, tmp_path, monkeypatch):
    other = uuid.uuid4()
    monkeypatch.setitem(OWNERS, other, uuid.uuid4())
    rated(engine, other)
    body = brief(organization_id=other)
    route = "/api/v1/integrations/sales-funnel-hub/handoffs"

    def send(secret):
        return api.post(route, content=body, headers=headers(body, organization_id=other, secret=secret))

    assert send(SECRET).status_code == 401
    (tmp_path / str(other)).write_text("tenant-two-test-signer")
    monkeypatch.setattr(get_settings(), "sales_funnel_hub_signers_dir", tmp_path)
    assert send(SECRET).status_code == 401
    assert send("tenant-two-test-signer").status_code == 202


def _proposal(engine) -> Proposal:
    with Session(engine) as session:
        return session.exec(select(Proposal)).one()


def test_handoff_owner_is_the_person_who_made_the_link(api, engine, monkeypatch):
    person, membership = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setitem(PEOPLE, (ORGANIZATION_ID, person), membership)
    assert receive(api, brief(handed_off_by=person)).status_code == 202
    assert _proposal(engine).owner_membership_id == membership


def test_handoff_without_handed_off_by_is_owned_by_org_owner(api, engine):
    assert b"handedOffBy" not in brief()  # an older Sales-Funnel-Hub body still verifies
    assert receive(api, brief()).status_code == 202
    assert _proposal(engine).owner_membership_id == SALES_OWNER


def test_handoff_creator_no_longer_member_falls_back_to_owner(api, engine):
    assert receive(api, brief(handed_off_by=uuid.uuid4())).status_code == 202
    assert _proposal(engine).owner_membership_id == SALES_OWNER


def test_handoff_for_org_without_owner_is_422_and_writes_nothing(api, engine, monkeypatch):
    monkeypatch.delitem(OWNERS, ORGANIZATION_ID)
    response = receive(api, brief())
    assert response.status_code == 422, response.text
    with Session(engine) as session:
        for model in (Proposal, Client, WriteJob, SalesFunnelHandoff):
            assert session.exec(select(model)).first() is None, model.__name__


def test_handoff_proposal_is_not_private(api, engine):
    assert receive(api, brief()).status_code == 202
    proposal = _proposal(engine)
    assert proposal.membership_id is None and proposal.owner_membership_id == SALES_OWNER


def test_managed_handoff_signing_vector():
    organization_id = uuid.UUID("3260c669-684a-49c0-ab94-ac1ce33e0174")
    assert sales_funnel.handoff_signing_key("test-handoff-master", organization_id) == (
        "7a5cdd69bd8902239ce0802e3ffef314ca9b6889a6597464ace39c733ee5f95d"
    )


# --- a workspace whose payment failed (NRST-117 phase 3, plan 07) ------------------------------------------------------

def _plan_of_the_workspace(monkeypatch, key: str, status: str | None) -> None:
    """The plan core.organization_entitlement answers for the handoff's workspace: `none` with the subscription's
    failed status when its payment failed, else the plan the subscription is on."""
    from app.core.auth import EntitledPlan
    from app.services import generation_usage

    limits = {"proposal_generations_per_month": 5} if key == "starter" else {}
    plan = EntitledPlan(key=key, name="Sales Rep" if key == "starter" else "No plan", limits=limits, status=status,
                        current_period_end=None, subscription_status=status)
    monkeypatch.setattr(generation_usage, "_plan", lambda organization_id: plan)


@pytest.mark.parametrize("status", ["past_due", "unpaid"])
def test_a_handoff_for_a_workspace_whose_payment_failed_is_refused_and_queues_nothing(api, engine, monkeypatch, caplog,
                                                                                    status):
    _plan_of_the_workspace(monkeypatch, "none", status)

    response = receive(api, brief())

    # Sales-Funnel-Hub reads a plain string detail (SalesFunnelRejected(402, message)) and retries a 402 a few times.
    assert response.status_code == 402, response.text
    detail = response.json()["detail"]
    assert isinstance(detail, str) and "payment" in detail.lower() and "billing" in detail.lower()
    assert "sales_funnel.handoff_refused" in caplog.text and "reason=payment_required" in caplog.text
    with Session(engine) as session:
        for model in (Proposal, Client, WriteJob, SalesFunnelHandoff):
            assert session.exec(select(model)).first() is None, model.__name__


def test_the_same_handoff_is_accepted_when_the_payment_is_confirmed(api, engine, monkeypatch):
    _plan_of_the_workspace(monkeypatch, "none", "past_due")
    body = brief()
    assert receive(api, body).status_code == 402

    _plan_of_the_workspace(monkeypatch, "starter", "active")  # invoice.paid: the subscription is active again
    accepted = receive(api, body)

    assert accepted.status_code == 202, accepted.text
    with Session(engine) as session:
        assert len(session.exec(select(WriteJob)).all()) == 1


# --- the queue terms of the handoff's job (phase 3, plan 08: D-20) -----------------------------------------------------

def test_a_handoff_job_is_stamped_with_the_same_queue_terms_as_the_app_path(api, engine, monkeypatch):
    """The handoff queues through write_jobs.enqueue, as the app route does: a Founder workspace's handoff goes ahead of
    a Sales Rep's, and a workspace on a plan with no queue keys keeps today's order."""
    from northstar_auth.testing import make_plan

    from app.services import generation_usage

    def on(plan):
        monkeypatch.setattr(generation_usage, "_plan", lambda organization_id: plan)

    def handoff():
        source = uuid.uuid4()
        return receive(api, brief(source_id=source), idempotency_key=f"sales-funnel-hub:{source}:1:abc")

    on(make_plan("founder", proposal_generations_per_day=5, concurrent_generations=1, queue_priority=1))
    assert handoff().status_code == 202
    on(make_plan("starter", proposal_generations_per_month=5, concurrent_generations=1))
    assert handoff().status_code == 202
    on(make_plan("founders", proposal_generations_per_month=50))
    assert handoff().status_code == 202

    with Session(engine) as session:
        jobs = session.exec(select(WriteJob).order_by(WriteJob.created_at)).all()
    assert [(job.priority, job.org_concurrency) for job in jobs] == [(1, 1), (0, 1), (0, None)]
