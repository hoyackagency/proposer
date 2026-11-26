"""A redraft refreshes the defaults snapshot (spec 7.5); definition manifests record the settings version."""
import json
from uuid import UUID

import pytest
from sqlmodel import Session, select

from app.models import AgentRun, Proposal, QARecord
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.schemas.payment_terms import PaymentTerms
from app.schemas.planning_document import PlanningGenerateRequest
from app.schemas.proposal_writer import ProposalSectionRegenerateRequest, ProposalWriterRequest
from app.services import proposal_writer_service as pws
from app.services import write_jobs
from app.services.company_profile import get_profile, save_profile
from app.services.defaults_snapshot import current_defaults, settings_version
from app.services.write_jobs import Prepared
from tests.test_defaults_snapshot_readers import stamped_proposal
from tests.test_proposal_sources import env, make_proposal  # noqa: F401  (env is a fixture)


def bump_payment_terms(session: Session, *, advance_percent: int) -> None:
    """Save today's payment-terms default with a new advance (the null row's version goes up)."""
    save_profile(session, get_profile(session, None).model_copy(update={
        "default_payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=advance_percent, net_days=30)}))


def bump_payment_terms_in(engine, *, advance_percent: int) -> None:
    with Session(engine) as session:
        bump_payment_terms(session, advance_percent=advance_percent)


def fake_writer(*, status: str = "completed", raises: Exception | None = None, seen: list | None = None):
    """A writer that saves a run with the status (or raises), recording the proposal's snapshot during the call."""
    def writer(session, proposal_id, request, **kwargs):
        if seen is not None:
            seen.append(session.get(Proposal, proposal_id).defaults)
        if raises is not None:
            raise raises
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", status=status)
        session.add(run)
        session.commit()
        session.refresh(run)
        return run
    return writer


def reloaded(session: Session, proposal_id) -> Proposal:
    session.expire_all()
    return session.get(Proposal, proposal_id)


def test_a_successful_redraft_takes_todays_settings(db_session):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    bump_payment_terms(db_session, advance_percent=40)
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(status="completed"))
    snap = reloaded(db_session, p.id).defaults
    assert snap.payment_terms.advance_percent == 40 and snap.settings_version == settings_version(db_session, None)
    assert snap.settings_version > 1


def test_a_redraft_that_needs_review_keeps_the_refreshed_snapshot(db_session):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    bump_payment_terms(db_session, advance_percent=40)
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(status="needs_review"))
    assert reloaded(db_session, p.id).defaults.payment_terms.advance_percent == 40


def test_a_fallback_redraft_keeps_the_refreshed_snapshot(db_session):
    # When Hermes fails the writer saves a deterministic draft with status "fallback"; it is the current draft.
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    bump_payment_terms(db_session, advance_percent=40)
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(status="fallback"))
    snap = reloaded(db_session, p.id).defaults
    assert snap.payment_terms.advance_percent == 40 and snap.settings_version == settings_version(db_session, None)


def test_a_redraft_with_a_review_error_keeps_the_refreshed_snapshot(db_session):
    # The writer saves a draft that failed its Upwork review with the review error as its status; it is still the
    # current draft (the latest writer run whatever its status), so it exports with the refreshed defaults.
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    bump_payment_terms(db_session, advance_percent=40)
    write_jobs.call_writer(db_session, p.id, Prepared(None, None),
                           writer=fake_writer(status="Upwork summary must not carry a dollar amount: $5"))
    snap = reloaded(db_session, p.id).defaults
    assert snap.payment_terms.advance_percent == 40 and snap.settings_version == settings_version(db_session, None)


def test_failed_redraft_restores_the_previous_snapshot(db_session):
    p = stamped_proposal(db_session)
    before = dict(p.defaults_snapshot)
    bump_payment_terms(db_session, advance_percent=40)
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(status="failed"))
    assert reloaded(db_session, p.id).defaults_snapshot == before
    with pytest.raises(RuntimeError):
        write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(raises=RuntimeError("down")))
    assert reloaded(db_session, p.id).defaults_snapshot == before


def test_failed_background_redraft_restores_the_previous_snapshot(db_session):
    p = stamped_proposal(db_session)
    before = dict(p.defaults_snapshot)
    bump_payment_terms(db_session, advance_percent=40)
    with pytest.raises(RuntimeError):
        write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(raises=RuntimeError("down")),
                               on_run_created=lambda run: None)
    assert reloaded(db_session, p.id).defaults_snapshot == before


def test_a_failed_redraft_of_an_unstamped_proposal_leaves_it_unstamped(db_session):
    from tests.settings_fixtures import make_proposal as make_org_proposal

    p = make_org_proposal(db_session, None)
    p.defaults_snapshot = None
    db_session.add(p)
    db_session.commit()
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(status="failed"))
    assert reloaded(db_session, p.id).defaults_snapshot is None


def test_the_writer_sees_the_refreshed_snapshot(db_session):
    p = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=20, net_days=30))
    bump_payment_terms(db_session, advance_percent=40)
    seen: list = []
    write_jobs.call_writer(db_session, p.id, Prepared(None, None), writer=fake_writer(seen=seen))
    assert seen == [current_defaults(db_session, None)]
    assert seen[0].payment_terms.advance_percent == 40


def test_planning_documents_do_not_refresh(db_session):
    p = stamped_proposal(db_session)
    before = dict(p.defaults_snapshot)
    bump_payment_terms(db_session, advance_percent=40)
    request = PlanningGenerateRequest(definition_snapshot_id=p.id, kinds=["brd"])
    write_jobs.call_writer(db_session, p.id, Prepared(request, None), writer=fake_writer())
    assert reloaded(db_session, p.id).defaults_snapshot == before


def test_regenerating_a_section_does_not_refresh(db_session, monkeypatch):
    p = stamped_proposal(db_session)
    first = pws.run_proposal_writer(db_session, p.id, ProposalWriterRequest())
    assert first.status != "failed", first.error_message  # Hermes is off in tests: a deterministic "fallback" draft
    before = dict(reloaded(db_session, p.id).defaults_snapshot)
    bump_payment_terms(db_session, advance_percent=40)

    def section_writer(session, proposal_id, request, **kwargs):  # the section's fresh draft, without Hermes
        run = AgentRun(proposal_id=proposal_id, agent_name="proposal_writer", output_json=first.output_json)
        session.add(run)
        session.commit()
        session.refresh(run)
        return run

    monkeypatch.setattr(pws, "run_proposal_writer", section_writer)
    saved = pws.regenerate_proposal_section(db_session, p.id,
                                            ProposalSectionRegenerateRequest(section_key="overview_objectives"))
    assert saved.status == "section-regenerated"
    assert reloaded(db_session, p.id).defaults_snapshot == before


def proposal_with_answer(engine):
    proposal_id = make_proposal(engine)
    with Session(engine) as session:
        session.add(QARecord(proposal_id=proposal_id, section="d", question_key="goal", question="Goal?", answer="Win"))
        session.commit()
    return proposal_id


def snapshot_count(engine, proposal_id) -> int:
    with Session(engine) as session:
        return len(session.exec(select(ProposalDefinitionSnapshot)
                                .where(ProposalDefinitionSnapshot.proposal_id == proposal_id)).all())


def test_the_definition_manifest_records_the_settings_version(env):  # noqa: F811
    http, engine, _ = env
    body = http.get(f"/api/v1/proposals/{make_proposal(engine)}/definition").json()
    assert body["manifest"][-1] == {"settings_version": 1}


def test_settings_change_between_preview_and_generate_is_stale(env):  # noqa: F811
    http, engine, _ = env
    pid = proposal_with_answer(engine)
    preview = http.get(f"/api/v1/proposals/{pid}/definition").json()
    bump_payment_terms_in(engine, advance_percent=40)
    response = http.post(f"/api/v1/proposals/{pid}/definition/snapshots", json={"expected_hash": preview["definition_hash"]})
    assert response.status_code == 409
    assert snapshot_count(engine, pid) == 0

    fresh = http.get(f"/api/v1/proposals/{pid}/definition").json()
    assert fresh["manifest"][-1]["settings_version"] > 1
    created = http.post(f"/api/v1/proposals/{pid}/definition/snapshots", json={"expected_hash": fresh["definition_hash"]})
    assert created.status_code == 201, created.text
    with Session(engine) as session:
        stored = session.get(ProposalDefinitionSnapshot, UUID(created.json()["id"]))
        assert json.loads(stored.manifest_json)[-1] == fresh["manifest"][-1]
