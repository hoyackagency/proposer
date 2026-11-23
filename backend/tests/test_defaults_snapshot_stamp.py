"""Every path that creates a proposal stamps the defaults snapshot (spec 7.5)."""

import re
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

import app as app_package
from app.main import app
from app.models import Client, Proposal
from app.services.defaults_snapshot import current_defaults, stamp_new_proposal
from tests.test_offering_binding import offering
from tests.test_sales_funnel import ORGANIZATION_ID, brief, receive
from tests.test_sales_funnel import api, engine  # noqa: F401  (fixtures)

APP = Path(app_package.__file__).parent


@pytest.fixture
def store_api(db_session, monkeypatch):
    # The MSA template files live in the gitignored docs directory, absent in a bare checkout; the template check is
    # not under test here.
    monkeypatch.setattr("app.api.routes.proposals._validate_msa_template", lambda *args, **kwargs: None)
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    return TestClient(app), db_session, owner.id


def test_create_stamps_the_snapshot(store_api):
    http, s, client_id = store_api
    body = http.post("/api/v1/proposals", json={"client_id": str(client_id), "title": "New"}).json()
    s.expire_all()
    row = s.get(Proposal, UUID(body["id"]))
    assert row.defaults == current_defaults(s, row.organization_id)
    assert row.payment_terms_json is None and row.quote_terms_json is None and row.msa_fields_json == "{}"


def test_an_updraft_shaped_create_is_stamped_and_keeps_what_updraft_sent(store_api):
    http, s, client_id = store_api
    sent = {"client_id": str(client_id), "title": "Upwork bid", "notes": "job 1", "input_mode": "updraft",
            "pricing_method": "t_and_m", "billing_rate_override": 150.0, "upwork_safe": True,
            "hide_scope_limitations": False, "campaign_ids_json": "[]", "msa_template": "MSA-2026.md"}
    response = http.post("/api/v1/proposals", json=sent)
    assert response.status_code == 200, response.text
    s.expire_all()
    row = s.get(Proposal, UUID(response.json()["id"]))
    assert row.defaults is not None
    assert (row.pricing_method, row.billing_rate_override, row.upwork_safe, row.msa_template) == (
        "t_and_m", 150.0, True, "MSA-2026.md")


def test_create_with_an_offering_is_stamped(store_api):
    http, s, client_id = store_api
    offering(http)
    response = http.post("/api/v1/proposals", json={"client_id": str(client_id), "title": "T", "msa_template": "none",
                                                    "offering_key": "greenfield"})
    assert response.status_code == 200, response.text
    s.expire_all()
    row = s.get(Proposal, UUID(response.json()["id"]))
    assert row.defaults == current_defaults(s, row.organization_id)


def test_import_stamps_the_snapshot(store_api):
    http, s, client_id = store_api
    response = http.post("/api/v1/proposals/import", json={"client_id": str(client_id), "report": {"title": "Scanned"},
                                                           "msa_template": "none"})
    assert response.status_code == 200, response.text
    s.expire_all()
    row = s.get(Proposal, UUID(response.json()["id"]))
    assert row.defaults is not None and row.defaults == current_defaults(s, row.organization_id)


def test_sales_handoff_stamps_with_the_signed_organization(api, engine):  # noqa: F811
    created = receive(api, brief(organization_id=ORGANIZATION_ID))
    assert created.status_code == 202, created.text
    with Session(engine) as session:
        proposal = session.get(Proposal, UUID(created.json()["proposalId"]))
        assert proposal.organization_id == ORGANIZATION_ID
        assert proposal.defaults == current_defaults(session, ORGANIZATION_ID)


def test_a_snapshot_already_present_is_kept(db_session):
    first = current_defaults(db_session, None).model_dump(mode="json")
    first["settings_version"] = 7
    owner = Client(company_name="Co")
    db_session.add(owner)
    db_session.commit()
    proposal = Proposal(client_id=owner.id, title="T", defaults_snapshot=first)
    stamp_new_proposal(db_session, proposal)
    assert proposal.defaults_snapshot is first


def proposal_construction_sites(root: Path) -> set[str]:
    pattern = re.compile(r"(?<![\w.])Proposal\(|\bProposal\.model_validate\(")
    found = set()
    for path in root.rglob("*.py"):
        for line in path.read_text().splitlines():
            if pattern.search(line) and not re.search(r"class Proposal\(|Proposal\(SQLModel", line):
                found.add(str(path.relative_to(root)))
    return found


def test_every_proposal_construction_site_stamps():
    sites = proposal_construction_sites(APP)
    assert sites == {"api/routes/proposals.py", "services/sales_funnel.py"}
    for path in sites:
        assert "stamp_new_proposal(" in (APP / path).read_text(), f"{path} builds a Proposal without stamping it"
