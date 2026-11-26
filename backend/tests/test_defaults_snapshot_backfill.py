"""The idempotent backfill of the defaults snapshot and its command (python -m scripts.defaults_snapshot_backfill)."""
from app.models import Proposal
from app.schemas.payment_terms import PaymentTerms
from app.services import defaults_snapshot
from app.services.company_profile import get_profile, save_profile
from app.services.defaults_snapshot import BackfillResult, backfill, current_defaults, unfilled
from scripts import defaults_snapshot_backfill as cli
from tests.settings_fixtures import ACME, CLIENT_ORG, GLOBEX, make_proposal
from tests.test_defaults_snapshot_readers import stamped_proposal


def test_backfill_fills_old_rows_with_todays_defaults(db_session):
    old = [make_proposal(db_session, None) for _ in range(3)]
    assert unfilled(db_session) == 3
    assert backfill(db_session) == BackfillResult(filled=3, already=0)
    db_session.expire_all()
    assert all(db_session.get(Proposal, p.id).defaults == current_defaults(db_session, None) for p in old)
    assert unfilled(db_session) == 0


def test_backfill_skips_stamped_rows_and_is_idempotent(db_session):
    stamped = stamped_proposal(db_session, payment=PaymentTerms(type="net", advance_percent=5, net_days=10))
    make_proposal(db_session, None)
    assert backfill(db_session) == BackfillResult(filled=1, already=1)
    assert backfill(db_session) == BackfillResult(filled=0, already=2)
    db_session.expire_all()
    assert db_session.get(Proposal, stamped.id).defaults.payment_terms.advance_percent == 5


def test_backfill_uses_each_proposals_organization(db_session, monkeypatch):
    save_profile(db_session, get_profile(db_session, ACME).model_copy(update={
        "default_payment_terms": PaymentTerms(type="deposit_monthly", advance_percent=40, net_days=60)}), organization_id=ACME)
    rows = {org: [make_proposal(db_session, org) for _ in range(2)] for org in (ACME, GLOBEX, CLIENT_ORG, None)}
    expected = {org: current_defaults(db_session, org) for org in rows}
    assert expected[ACME].payment_terms.net_days == 60 and expected[GLOBEX] != expected[ACME]

    calls = []
    real = defaults_snapshot.current_defaults
    monkeypatch.setattr(defaults_snapshot, "current_defaults", lambda s, org: calls.append(org) or real(s, org))
    assert backfill(db_session) == BackfillResult(filled=8, already=0)
    assert sorted(calls, key=str) == sorted(rows, key=str)        # once per organization, not once per proposal

    db_session.expire_all()
    for org, proposals in rows.items():
        assert all(db_session.get(Proposal, p.id).defaults == expected[org] for p in proposals)


def test_dry_run_writes_nothing(db_session):
    make_proposal(db_session, None)
    assert backfill(db_session, dry_run=True).filled == 1 and unfilled(db_session) == 1


def test_cli_check_exits_1_while_rows_are_unfilled(db_session, capsys):
    make_proposal(db_session, None)
    assert cli.main(["--check"]) == 1 and "unfilled: 1" in capsys.readouterr().out
    assert cli.main([]) == 0 and cli.main(["--check"]) == 0


def test_cli_prints_the_counts(db_session, capsys):
    stamped_proposal(db_session)
    make_proposal(db_session, None)
    assert cli.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.splitlines() == ["would fill: 1", "already filled: 1"]
    assert unfilled(db_session) == 1
    assert cli.main([]) == 0
    assert capsys.readouterr().out.splitlines() == ["filled: 1", "already filled: 1"]
    assert cli.main(["--check"]) == 0 and capsys.readouterr().out.splitlines() == ["unfilled: 0"]
