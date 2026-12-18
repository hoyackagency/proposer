"""The organization's support default applies only when a request leaves the field out, on create, import and the Sales
handoff (Unified Settings step 5, Task 5)."""

from uuid import UUID, uuid4

from sqlmodel import select

from app.models import Client, Proposal
from app.schemas.proposal import ProposalCreate
from app.services import sales_funnel
from app.services.commercial import apply_support_default

from tests.settings_fixtures import ACME, CLIENT_ORG, http, owner_client, signed_in, with_commercial  # noqa: F401
from tests.test_sales_funnel import SOURCE_ID, brief  # noqa: F401


def _client_id(session, organization_id=ACME) -> str:
    client = Client(company_name="Acme", organization_id=organization_id)
    session.add(client)
    session.commit()
    return str(client.id)


def _create(owner_client, client_id, **extra) -> dict:
    response = owner_client.post("/api/v1/proposals", json={"title": "t", "client_id": client_id, "msa_template": "none", **extra})
    assert response.status_code == 200, response.text
    return response.json()


def _import(owner_client, client_id) -> dict:
    response = owner_client.post("/api/v1/proposals/import", json={"client_id": client_id, "msa_template": "none", "report": {"sections": {}}})
    assert response.status_code == 200, response.text
    return response.json()


def _handoff(session, organization_id: UUID) -> Proposal:
    """A Sales handoff of the organization, as the signed route calls it."""
    raw = brief(organization_id=organization_id, source_id=uuid4())
    handoff = sales_funnel.receive(session, raw, f"key-{uuid4()}", sales_funnel.parse_brief(raw))
    return session.get(Proposal, handoff.proposal_id)


def test_create_omitted_takes_the_org_default(owner_client, db_session):
    with_commercial(db_session, ACME, default_support_annual_percent=12)
    assert _create(owner_client, _client_id(db_session))["support_annual_percent"] == 12


def test_create_explicit_null_means_not_offered(owner_client, db_session):
    with_commercial(db_session, ACME, default_support_annual_percent=12)
    assert _create(owner_client, _client_id(db_session), support_annual_percent=None)["support_annual_percent"] is None


def test_create_number_is_kept(owner_client, db_session):
    with_commercial(db_session, ACME, default_support_annual_percent=12)
    assert _create(owner_client, _client_id(db_session), support_annual_percent=9)["support_annual_percent"] == 9


def test_import_takes_the_org_default(owner_client, db_session):
    with_commercial(db_session, ACME, default_support_annual_percent=12)
    assert _import(owner_client, _client_id(db_session))["support_annual_percent"] == 12


def test_sales_handoff_takes_the_org_default(db_session):
    with_commercial(db_session, ACME, default_support_annual_percent=12)
    assert _handoff(db_session, ACME).support_annual_percent == 12


def test_under_hoyack_settings_every_path_gives_15(owner_client, db_session):
    """Day-one equality: with the seeded values every path stores what the model's literal gave before."""
    client_id = _client_id(db_session)
    assert _create(owner_client, client_id)["support_annual_percent"] == 15.0
    assert _import(owner_client, client_id)["support_annual_percent"] == 15.0
    assert _handoff(db_session, ACME).support_annual_percent == 15.0


def test_neutral_org_import_and_handoff_take_none(signed_in, db_session):
    """Owner ruling Q2: a client or partner organization starts from the neutral settings, which offer no support."""
    from tests.settings_fixtures import person

    client = signed_in(person("owner", CLIENT_ORG))
    client_id = _client_id(db_session, CLIENT_ORG)
    assert _import(client, client_id)["support_annual_percent"] is None
    with_commercial(db_session, CLIENT_ORG, default_billing_rate=140)  # a handoff needs a rate; support stays as seeded
    assert _handoff(db_session, CLIENT_ORG).support_annual_percent is None


def test_private_only_sessions_take_the_default_too(db_session):
    """The old block skipped private-only sessions, which took the payload's literal; they now follow the default."""
    with_commercial(db_session, None, default_support_annual_percent=12)
    db_session.info["private_only"] = True
    proposal = Proposal(client_id=uuid4(), title="t")
    apply_support_default(db_session, proposal, sent=False)
    assert proposal.support_annual_percent == 12
    kept = Proposal(client_id=uuid4(), title="t", support_annual_percent=9)
    apply_support_default(db_session, kept, sent=True)
    assert kept.support_annual_percent == 9


def test_model_and_schema_carry_no_literal():
    assert Proposal(client_id=uuid4(), title="t").support_annual_percent is None
    assert ProposalCreate.model_fields["support_annual_percent"].default is None
