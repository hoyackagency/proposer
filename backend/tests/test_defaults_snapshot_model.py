"""DefaultsSnapshot, the organization defaults a proposal was written with (spec 7.5), and proposal.defaults_snapshot."""
import pytest
from pydantic import ValidationError
from sqlmodel import select

from app.models import Proposal
from app.schemas.defaults_snapshot import DefaultsSnapshot, MsaFieldDefaults
from app.schemas.org_settings import MsaFieldSettings
from app.services import msa_fields
from app.services.defaults_snapshot import LEGACY_MSA_DEFAULTS
from tests.settings_fixtures import make_proposal

VALID = {
    "settings_version": 1,
    "payment_terms": None,
    "quote_terms": {"term_months": 12, "renewal": "renew", "deposit_basis": "labor_only"},
    "msa_fields": LEGACY_MSA_DEFAULTS.model_dump(),
}


def test_msa_defaults_have_exactly_the_keys_of_msa_fields_defaults():
    assert set(MsaFieldDefaults.model_fields) == set(msa_fields.DEFAULTS) | set(MsaFieldSettings.PLACEHOLDER_KEYS)
    assert "commitment_package" not in MsaFieldDefaults.model_fields


def test_a_valid_snapshot_parses_with_format_1():
    snapshot = DefaultsSnapshot.model_validate(VALID)
    assert snapshot.format == 1 and snapshot.msa_fields.initial_term_months == 12
    with pytest.raises(ValidationError):
        DefaultsSnapshot.model_validate({**VALID, "format": 2})
    with pytest.raises(ValidationError):
        DefaultsSnapshot.model_validate({**VALID, "settings_version": 0})


def test_snapshot_refuses_unknown_keys_and_out_of_range_numbers():
    with pytest.raises(ValidationError):
        DefaultsSnapshot.model_validate({**VALID, "rate": 125})
    with pytest.raises(ValidationError):
        MsaFieldDefaults.model_validate({**VALID["msa_fields"], "initial_term_months": 121})
    with pytest.raises(ValidationError):
        MsaFieldDefaults.model_validate({**VALID["msa_fields"], "termination_notice_days": 366})
    with pytest.raises(ValidationError):
        MsaFieldDefaults.model_validate({**VALID["msa_fields"], "material_transition_percent": 101})
    with pytest.raises(ValidationError):
        MsaFieldDefaults.model_validate({**VALID["msa_fields"], "commitment_package": "none"})


def test_a_null_snapshot_is_sql_null_and_round_trips(db_session):
    p = make_proposal(db_session, None)  # defaults_snapshot left None
    assert p.defaults is None
    assert db_session.exec(select(Proposal).where(Proposal.defaults_snapshot.is_(None))).one().id == p.id
    p.defaults_snapshot = DefaultsSnapshot.model_validate(VALID).model_dump(mode="json")
    db_session.commit()
    db_session.refresh(p)
    assert p.defaults == DefaultsSnapshot.model_validate(VALID)


@pytest.mark.parametrize("excerpt_chars", [None, 400])
def test_snapshot_stays_out_of_review_binding_and_writer_context(db_session, monkeypatch, excerpt_chars):
    """The snapshot must not reach the packet hash (a pre-0026 review baseline must still match) or the writer prompt."""
    from app.models import Client
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import proposal_writer_service as pws
    from app.services.adversarial.packet import proposal_binding

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    p = make_proposal(db_session, None)
    p.defaults_snapshot = DefaultsSnapshot.model_validate(VALID).model_dump(mode="json")
    db_session.commit()
    db_session.refresh(p)
    assert p.model_dump(mode="json")["defaults_snapshot"] is not None
    assert "defaults_snapshot" not in proposal_binding(p)
    context = pws._proposal_context(
        p, db_session.get(Client, p.client_id), [], None, ProposalWriterRequest(), excerpt_chars=excerpt_chars,
        session=db_session,
    )
    assert "defaults_snapshot" not in context
    assert "settings_version" not in context
