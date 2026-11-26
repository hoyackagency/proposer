"""The readers of the company profile resolve through the settings store: a proposal says whose settings apply."""

from decimal import Decimal

from sqlmodel import select

from app.core import tenancy
from app.models import AgentConfig
from app.schemas.org_settings import InternalPricingSettings
from app.services import company_profile, settings_store
from app.services.engine_runs.service import current_commercial, current_labor_cost
from tests.identity_fixtures import identity
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, make_proposal


def test_a_background_reader_uses_the_proposals_organization(db_session):
    """A draft job's session has no tenant; the proposal still says whose settings apply."""
    settings_store.write_group(db_session, ACME, "identity", identity(prepared_by="Acme Desk"), expected_version=None, actor=OLIVE)
    settings_store.write_group(db_session, ACME, "internal_pricing", InternalPricingSettings(rate_floor=210, labor_cost_rates={"senior": 90}),
                               expected_version=None, actor=OLIVE)
    proposal = make_proposal(db_session, ACME)
    assert company_profile.prepared_by(proposal) == "Acme Desk"
    assert company_profile.get_profile(db_session, proposal.organization_id).rate_floor == 210
    assert current_commercial(db_session, proposal).rate_floor == Decimal("210")
    assert current_labor_cost(db_session, ACME).rates == {"senior": Decimal("90")}


def test_a_client_organizations_proposal_reads_neutral_defaults(db_session):
    settings_store.ensure_null_row(db_session)
    proposal = make_proposal(db_session, CLIENT_ORG)
    assert company_profile.prepared_by(proposal) == "Proposal team"
    assert company_profile.get_profile(db_session, CLIENT_ORG).default_support_annual_percent is None


def test_save_profile_writes_the_sessions_organization(db_session):
    tenancy.scope(db_session, ACME)
    company_profile.save_profile(db_session, company_profile.get_profile(db_session).model_copy(update={"prepared_by": "Desk"}))
    assert settings_store.get_org_settings(db_session, ACME).identity.prepared_by == "Desk"
    assert db_session.exec(select(AgentConfig).where(AgentConfig.agent_key == "company_profile")).first() is None
