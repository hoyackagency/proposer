"""The defaults snapshot built from today's defaults, the MSA number printer and settings_store.current_version."""
import pytest
from sqlmodel import select

from app.models import OrgSettingsRow
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms
from app.services import msa_fields, settings_store
from app.services.company_profile import get_profile, save_profile
from app.services.defaults_snapshot import LEGACY_MSA_DEFAULTS, current_defaults
from app.services.msa_fields import msa_default_values, number_words
from tests.settings_fixtures import ACME, CLIENT_ORG


def test_legacy_msa_defaults_print_exactly_todays_strings():
    assert msa_default_values(LEGACY_MSA_DEFAULTS)["governing_law_state"] == "Texas"
    assert msa_default_values(LEGACY_MSA_DEFAULTS)["initial_term_months"] == "twelve (12)"
    assert {key: msa_default_values(LEGACY_MSA_DEFAULTS)[key] for key in msa_fields.DEFAULTS} == msa_fields.DEFAULTS


@pytest.mark.parametrize("n,words", [(0, "zero (0)"), (6, "six (6)"), (12, "twelve (12)"), (30, "thirty (30)"),
    (45, "forty-five (45)"), (90, "ninety (90)"), (100, "one hundred (100)"), (120, "one hundred twenty (120)"),
    (365, "three hundred sixty-five (365)")])
def test_number_words(n, words):
    assert number_words(n) == words


def test_current_defaults_equal_todays_values(db_session):
    snap = current_defaults(db_session, None)
    assert snap.payment_terms == get_profile(db_session, None).default_payment_terms
    assert snap.quote_terms == QuoteTerms(term_months=12, renewal="renew", deposit_basis="labor_only")
    assert snap.msa_fields == LEGACY_MSA_DEFAULTS and snap.settings_version >= 1


def test_current_defaults_follow_the_profile_payment_terms(db_session):
    save_profile(db_session, get_profile(db_session, None).model_copy(update={
        "default_payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=30, net_days=45)}))
    assert current_defaults(db_session, None).payment_terms.net_days == 45


def test_current_version_reads_the_organization_then_the_null_row_and_never_writes(db_session):
    assert settings_store.current_version(db_session, ACME) == 1 and not db_session.new # no rows at all
    settings_store.ensure_null_row(db_session)
    save_profile(db_session, get_profile(db_session, None).model_copy(update={"prepared_by": "Desk"}))
    assert settings_store.current_version(db_session, ACME) == 2                               # internal: the null row's
    assert settings_store.current_version(db_session, CLIENT_ORG) == 1                         # neutral start: not the null row's
    assert db_session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == ACME)).first() is None
