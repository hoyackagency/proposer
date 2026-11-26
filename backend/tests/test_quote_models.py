"""Quote-line tables, their cascade and set-null behaviour, and the shared schema rules (Task 1)."""

import importlib.util
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError
from sqlalchemy import inspect, text
from sqlmodel import SQLModel, select

import app.core.db as db
import app.models  # noqa: F401
from app.models.client import Client
from app.models.proposal import Proposal
from app.models.quote import CatalogItem, QuoteLine
from app.schemas.quote import (CatalogItemCreate, DEPOSIT_MONTHS, MONTHS_PER_PERIOD, QuoteLineCreate, QuoteTerms,
                               check_kind_billing)

NEW_TABLES = {"catalog_item", "offering_item", "quote_line", "quote_version"}


def _proposal(session) -> Proposal:
    client = Client(company_name="Acme")
    session.add(client)
    session.commit()
    proposal = Proposal(client_id=client.id, title="Quote test")
    session.add(proposal)
    session.commit()
    return proposal


def _line(proposal_id, position, name, item_id=None) -> QuoteLine:
    return QuoteLine(
        proposal_id=proposal_id, item_id=item_id, position=position, name=name, kind="one_time_fee", unit="each",
        billing="one_time", quantity=1, unit_price=100, taxable=False, deposit_included=True, scope_ref="SOW 1")


def test_kind_billing_rule():
    with pytest.raises(ValueError):
        check_kind_billing("recurring_service", "one_time")
    check_kind_billing("digital_good", "annual")
    check_kind_billing("usage", "usage")
    for kind, billing in (("one_time_fee", "monthly"), ("physical_good", "annual"), ("usage", "monthly"),
                          ("digital_good", "usage"), ("recurring_service", "usage")):
        with pytest.raises(ValueError):
            check_kind_billing(kind, billing)
    for billing in ("monthly", "quarterly", "semiannual", "annual"):
        check_kind_billing("recurring_service", billing)
    check_kind_billing("one_time_fee", "one_time")
    check_kind_billing("physical_good", "one_time")
    assert MONTHS_PER_PERIOD == {"monthly": 1, "quarterly": 3, "semiannual": 6, "annual": 12}
    assert DEPOSIT_MONTHS == {"month": 1, "quarter": 3, "half": 6, "year": 12}


def test_quote_terms_deposit_period_rule():
    with pytest.raises(ValidationError):
        QuoteTerms(deposit_basis="recurring_periods")
    assert QuoteTerms(deposit_basis="recurring_periods", deposit_period="quarter").deposit_period == "quarter"
    with pytest.raises(ValidationError):
        QuoteTerms(deposit_basis="labor_only", deposit_period="month")
    terms = QuoteTerms()
    assert (terms.term_months, terms.renewal, terms.deposit_basis, terms.deposit_period) == (
        12, "renew", "labor_only", None)
    with pytest.raises(ValidationError):
        QuoteTerms(term_months=0)
    with pytest.raises(ValidationError):
        QuoteTerms(unknown=1)


def test_proposal_quote_terms_property(db_session):
    proposal = _proposal(db_session)
    assert proposal.quote_terms is None
    proposal.quote_terms_json = QuoteTerms(term_months=24).model_dump_json()
    assert proposal.quote_terms == QuoteTerms(term_months=24)


def test_proposal_quote_lines_relationship_cascades(db_session):
    proposal = _proposal(db_session)
    db_session.add(_line(proposal.id, 2, "Second"))
    db_session.add(_line(proposal.id, 1, "First"))
    db_session.commit()
    db_session.refresh(proposal)
    assert [line.name for line in proposal.quote_lines] == ["First", "Second"]
    db_session.delete(proposal)
    db_session.commit()
    assert db_session.exec(select(QuoteLine)).all() == []


def test_deleting_catalog_item_keeps_line(db_session):
    proposal = _proposal(db_session)
    item = CatalogItem(name="Managed backup", kind="one_time_fee", billing="one_time", unit_price=100)
    db_session.add(item)
    db_session.commit()
    line = _line(proposal.id, 1, "Managed backup", item_id=item.id)
    db_session.add(line)
    db_session.commit()
    db_session.delete(item)
    db_session.commit()
    db_session.expire_all()
    kept = db_session.get(QuoteLine, line.id)
    assert kept is not None and kept.item_id is None
    assert kept.name == "Managed backup" and float(kept.unit_price) == 100.0


def test_blank_scope_ref_rejected():
    full = dict(name="Backup", kind="one_time_fee", billing="one_time", unit_price=10)
    with pytest.raises(ValidationError):
        QuoteLineCreate(**full, scope_ref="  ")
    with pytest.raises(ValidationError):
        QuoteLineCreate(**full)  # R3: scope_ref is required in the full form too
    with pytest.raises(ValidationError):
        QuoteLineCreate(item_id="00000000-0000-0000-0000-000000000001")  # and in the item form
    assert QuoteLineCreate(**full, scope_ref="SOW 2.1").scope_ref == "SOW 2.1"
    assert QuoteLineCreate(item_id="00000000-0000-0000-0000-000000000001", scope_ref="SOW 1").item_id


def test_line_and_item_schema_rules():
    with pytest.raises(ValidationError):
        CatalogItemCreate(name="x", kind="recurring_service", billing="one_time", unit_price=1)
    with pytest.raises(ValidationError):
        CatalogItemCreate(name="x", kind="one_time_fee", billing="one_time", unit_price=-1)
    with pytest.raises(ValidationError):  # full form needs the full field set
        QuoteLineCreate(name="x", scope_ref="s")
    with pytest.raises(ValidationError):
        QuoteLineCreate(name="x", kind="usage", billing="usage", unit_price=1, quantity=0, scope_ref="s")


def _migration():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0019_quote_lines.py"
    spec = importlib.util.spec_from_file_location("m0019", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_0019_downgrade_then_upgrade_on_real_tables_sqlite(tmp_path):
    migration = _migration()
    assert migration.revision == "0019" and migration.down_revision == "0018"
    engine = db.make_engine(f"sqlite:///{tmp_path / 't.db'}")
    SQLModel.metadata.create_all(engine)

    def migrate(step):
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            step()

    def tables():
        return set(inspect(engine).get_table_names())

    def proposal_columns():
        return {c["name"] for c in inspect(engine).get_columns("proposal")}

    assert NEW_TABLES <= tables() and "quote_terms_json" in proposal_columns()
    with engine.begin() as conn:  # back to the 0019 index shape, as 0024's downgrade leaves it
        conn.execute(text("DROP INDEX uq_catalog_local_sku"))
        conn.execute(text("DROP INDEX uq_catalog_org_sku"))
        conn.execute(text("CREATE UNIQUE INDEX ix_catalog_item_sku ON catalog_item (sku)"))
    migrate(migration.downgrade)
    assert not NEW_TABLES & tables() and "quote_terms_json" not in proposal_columns()
    assert "client_id" in proposal_columns()
    migrate(migration.upgrade)
    assert NEW_TABLES <= tables() and "quote_terms_json" in proposal_columns()
    fks = {(f["referred_table"], f["options"].get("ondelete"))
           for f in inspect(engine).get_foreign_keys("quote_line")}
    assert fks == {("proposal", "CASCADE"), ("catalog_item", "SET NULL")}
    uniques = {u["name"] for u in inspect(engine).get_unique_constraints("quote_version")}
    assert "uq_quote_version_proposal_number" in uniques
    engine.dispose()


@pytest.mark.parametrize("terms", [None, QuoteTerms(term_months=24).model_dump_json()])
def test_quote_terms_never_reach_the_writer_prompt_or_packet(terms, monkeypatch, db_session):
    """Quote content reaches the writer only through a dedicated fact block; the raw column is never dumped."""
    import app.services.proposal_writer_service as pws
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services.adversarial.packet import proposal_binding
    from tests.test_golden_hoyack import FIXED_AGENT_SETTINGS

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _s, _k, _organization=None: FIXED_AGENT_SETTINGS)
    client = Client(company_name="Acme")
    proposal = Proposal(client_id=client.id, title="T", quote_terms_json=terms)
    assert "quote_terms_json" not in proposal_binding(proposal)
    for request in (ProposalWriterRequest(), ProposalWriterRequest(short_bid=True)):
        prompt = pws._proposal_context(proposal, client, [], None, request, session=db_session)
        assert "quote_terms_json" not in prompt
        assert '"campaign_ids_json"' in prompt  # the proposal JSON is in the prompt, just without the quote column
