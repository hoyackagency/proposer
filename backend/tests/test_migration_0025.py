"""Revision 0025: its place in the chain and the grouping it freezes (SQLite; the data copy is tested on Postgres)."""

import importlib.util
from pathlib import Path

from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import GROUPS

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), VERSIONS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_0025_follows_0024_and_maps_every_profile_field_once():
    m = _load("0025_org_settings.py")
    assert (m.revision, m.down_revision) == ("0025", "0024")
    flat = [f for fields in m.GROUP_FIELDS.values() for f in fields]
    # The writer gained facts in phase 11 after the legacy profile was retired. It had no 0025 source column.
    assert set(CompanyProfile.model_fields) - set(flat) == {"facts"}
    assert set(flat) <= set(CompanyProfile.model_fields) and len(flat) == len(set(flat))
    assert GROUPS["writer"]().facts == []
    for group, fields in m.GROUP_FIELDS.items():
        # later steps may add fields; none may vanish but default_payment_terms, which 0027 turns into the hourly terms
        assert set(fields) - {"default_payment_terms"} <= set(GROUPS[group].model_fields)
