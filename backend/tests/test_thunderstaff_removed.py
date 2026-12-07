from pathlib import Path

import app.core.db as db
from app.services import llm_ledger, llm_roles
from app.services.variants import registry

BACKEND = Path(__file__).resolve().parent.parent
APP = BACKEND / "app"
# The inert column, the retired key, and the two markers of stored drafts.
ALLOWED = {"models/campaign.py", "schemas/campaign.py", "services/variants/registry.py", "services/engine_pricing.py",
           "services/adversarial/revision.py"}
GONE = ("app/services/variants/thunderstaff.py", "app/services/thunderstaff_writer_service.py",
        "app/services/pricing/thunderstaff.py", "app/services/pricing/roi.py", "app/schemas/thunderstaff.py",
        "tests/test_thunderstaff_variant.py", "tests/test_thunderstaff_pricing.py", "tests/ts_parity_reference.json")


def test_only_the_inert_column_and_the_guard_still_name_thunderstaff():
    hits = {str(p.relative_to(APP)) for p in APP.rglob("*.py") if "thunderstaff" in p.read_text().lower()}
    assert hits == ALLOWED


def test_the_modules_seeder_callers_and_variant_are_gone():
    assert [path for path in GONE if (BACKEND / path).exists()] == []
    assert not hasattr(db, "_ensure_thunderstaff_seeds")
    assert registry.known_variant_keys() == ["hoyack_consultative"]
    assert registry.get_variant("thunderstaff_subscription").key == "hoyack_consultative"  # why the guard exists
    retired = {"thunderstaff.stage_one", "gov.connectors"}
    assert not retired & set(llm_ledger.CALLERS) and not retired & set(llm_roles.CALLER_ROLES)
