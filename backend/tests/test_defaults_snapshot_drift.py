"""GET /proposals/{id}/settings-drift: which defaults changed since the current draft was written (spec 7.5)."""
import pytest
from pydantic import BaseModel
from sqlmodel import Session

from app.models import AgentRun
from app.schemas.defaults_snapshot import DRIFT_LABELS, DefaultsSnapshot
from app.schemas.payment_terms import PaymentTerms
from app.services.company_profile import get_profile, save_profile
from app.services.defaults_snapshot import changed_fields, current_defaults
from tests.settings_fixtures import ACME, http, person, signed_in  # noqa: F401  (fixtures)
from tests.test_defaults_snapshot_readers import stamped_proposal
from tests.test_defaults_snapshot_redraft import bump_payment_terms


def add_writer_run(session: Session, proposal, *, status: str) -> None:
    session.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", status=status))
    session.commit()


def bump_prepared_by(session: Session, name: str) -> None:
    save_profile(session, get_profile(session, None).model_copy(update={"prepared_by": name}))


def get_drift(http, proposal) -> dict:
    response = http.get(f"/api/v1/proposals/{proposal.id}/settings-drift")
    assert response.status_code == 200, response.text
    return response.json()


def snapshot_leaf_paths(model: type[BaseModel]) -> set[str]:
    """Field paths of the snapshot: `payment_terms` is one leaf; the quote and MSA parts contribute their fields."""
    paths = set()
    for name in model.model_fields:
        if name in ("quote_terms", "msa_fields"):
            part = model.model_fields[name].annotation
            paths |= {f"{name}.{leaf}" for leaf in part.model_fields}
        else:
            paths.add(name)
    return paths


def test_no_draft_means_no_warning(db_session, http):
    p = stamped_proposal(db_session)
    bump_payment_terms(db_session, advance_percent=40)
    assert get_drift(http, p) == {"draft_settings_version": None, "current_settings_version": 2, "changed": False,
                                  "fields": []}


def test_nothing_changed_since_the_draft(db_session, http):
    p = stamped_proposal(db_session)
    add_writer_run(db_session, p, status="completed")
    assert get_drift(http, p) == {"draft_settings_version": 1, "current_settings_version": 1, "changed": False,
                                  "fields": []}


def test_changed_payment_terms_after_the_draft_are_listed(db_session, http):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    add_writer_run(db_session, p, status="completed")
    bump_payment_terms(db_session, advance_percent=40)
    body = get_drift(http, p)
    assert body["changed"] is True and body["draft_settings_version"] == 1 and body["current_settings_version"] == 2
    assert body["fields"] == [{"path": "payment_terms", "label": "Payment terms"}]


@pytest.mark.parametrize("status", ["edited", "fallback", "needs_review",
                                    "Upwork summary must not carry a dollar amount: $5"])
def test_an_edited_draft_and_a_fallback_draft_count(db_session, http, status):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    add_writer_run(db_session, p, status=status)
    bump_payment_terms(db_session, advance_percent=40)
    assert get_drift(http, p)["changed"] is True


@pytest.mark.parametrize("status", ["failed", "running"])
def test_a_failed_or_running_run_is_not_a_draft(db_session, http, status):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    add_writer_run(db_session, p, status=status)
    bump_payment_terms(db_session, advance_percent=40)
    assert get_drift(http, p)["draft_settings_version"] is None


def test_a_version_change_with_no_snapshot_field_change_is_not_a_warning(db_session, http):
    p = stamped_proposal(db_session)
    add_writer_run(db_session, p, status="completed")
    bump_prepared_by(db_session, "Someone Else")
    body = get_drift(http, p)
    assert body["current_settings_version"] == 2 and body["changed"] is False and body["fields"] == []


def test_an_unstamped_proposal_has_no_drift(db_session, http):
    p = stamped_proposal(db_session)
    p.defaults_snapshot = None
    db_session.add(p)
    db_session.commit()
    add_writer_run(db_session, p, status="completed")
    assert get_drift(http, p)["changed"] is False


def test_changed_fields_follow_the_label_order(db_session):
    old = current_defaults(db_session, None)
    new = old.model_copy(update={
        "msa_fields": old.msa_fields.model_copy(update={"forum_location": "Elsewhere", "effective_date": "today"}),
        "quote_terms": old.quote_terms.model_copy(update={"term_months": 6}),
    })
    assert changed_fields(old, new) == ["quote_terms.term_months", "msa_fields.effective_date",
                                        "msa_fields.forum_location"]


def test_unknown_proposal_is_404(http):
    response = http.get("/api/v1/proposals/00000000-0000-0000-0000-000000000001/settings-drift")
    assert response.status_code == 404 and response.json()["detail"] == "Proposal not found"


def test_every_snapshot_leaf_has_a_label():
    assert set(DRIFT_LABELS) == snapshot_leaf_paths(DefaultsSnapshot) - {"format", "settings_version", "shows", "invoice_days"}  # shows, invoice_days: the proposal's own
    assert list(DRIFT_LABELS)[0] == "payment_terms"


def test_a_viewer_may_read_the_drift(db_session, signed_in):
    p = stamped_proposal(db_session, organization_id=ACME)
    assert signed_in(person("viewer")).get(f"/api/v1/proposals/{p.id}/settings-drift").status_code == 200
