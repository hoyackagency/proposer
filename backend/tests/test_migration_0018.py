"""Migration 0018 and current handoff metadata agree on organization scoping."""

import importlib.util
from pathlib import Path

from sqlalchemy import UniqueConstraint

from app.models import SalesFunnelHandoff


def test_0018_scopes_handoff_uniqueness_to_organization():
    path = Path(__file__).parents[1] / "alembic" / "versions" / "0018_scope_sales_funnel_handoffs.py"
    spec = importlib.util.spec_from_file_location("m0018", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "0018" and migration.down_revision == "0017"

    table = SalesFunnelHandoff.__table__
    unique = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert unique["uq_sales_funnel_handoff_organization_idempotency"] == (
        "organization_id",
        "idempotency_key",
    )
    assert unique["uq_sales_funnel_handoff_organization_revision"] == (
        "organization_id",
        "source_id",
        "submission_revision",
    )
    assert table.c.idempotency_key.type.length == 255
    assert "ix_sales_funnel_handoff_organization_source" in {
        index.name for index in table.indexes
    }
