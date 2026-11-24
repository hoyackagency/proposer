import re
from pathlib import Path

from app.schemas.client import ClientCreate
from app.models.client import Client
from app.models.proposal import Proposal

DELETED = [
    "DEFAULT_BILLING_RATE", "PRICING_PAYMENT_TERMS", "SUBSCRIPTION_PROMPT_TERMS", "FIXED_PRICE_DEPOSIT_PERCENT",
    "SHORT_BID_BUDGET_MAX", "DEFAULT_WEEKLY_HOURS", "MAX_WEEKLY_HOURS", "DEPOSIT_PCT", "If absent, use 125",
]
APP = Path(__file__).resolve().parent.parent / "app"


def test_no_deleted_commercial_name_or_literal_remains():
    # Whole-name match: the seed module's SEED_* constants are the settings' defaults, not the deleted names.
    hits = []
    for path in APP.rglob("*.py"):
        text = path.read_text()
        for name in DELETED:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text):
                hits.append((str(path.relative_to(APP)), name))
    assert hits == []


def test_client_and_proposal_carry_no_rate_or_support_literal():
    assert Client.model_fields["billing_rate"].default is None
    assert ClientCreate.model_fields["billing_rate"].default is None
    assert Proposal.model_fields["support_annual_percent"].default is None
