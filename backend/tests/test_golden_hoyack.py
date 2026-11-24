"""Golden snapshots pinning the Hoyack consultative writer.

These exist so the ProposalVariant refactor can be proven behavior-neutral.
If a test here fails, the Hoyack prompt or draft schema changed. Diff and
restore the original text -- do not regenerate the snapshot to make it pass.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from sqlmodel import Session

import app.core.db as db
from app.models import Client, Proposal, QARecord
from app.schemas.proposal_writer import ProposalDraft, ProposalWriterRequest
import app.services.proposal_writer_service as pws

GOLDEN = Path(__file__).parent / "golden"

RECORD = os.environ.get("HOYACK_GOLDEN_RECORD") == "1"


def _check_or_record(name: str, actual: str) -> None:
    if RECORD:
        (GOLDEN / name).write_text(actual)
    assert actual == (GOLDEN / name).read_text()


# _active_agent_settings reads the stored agent config, which would make the
# snapshot depend on database state. Pin it instead.
FIXED_AGENT_SETTINGS = {
    "hermes_profile": "proposal-writer",
    "default_weekly_hours": 15,
    "pricing_table_columns": ["Milestone", "Scope", "Hours", "Estimate", "Notes"],
    "executive_summary_tone": "grateful, confident, benefit-led, clear call to action",
    "pricing_guidance": "Use milestone-level client-facing pricing and keep task detail internal.",
}

FIXED_TIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
CLIENT_ID = UUID("00000000-0000-0000-0000-0000000000c1")
PROPOSAL_ID = UUID("00000000-0000-0000-0000-0000000000d1")


def build_fixture_prompt(request: ProposalWriterRequest | None = None, defaults_snapshot: dict | None = None) -> str:
    """Render the Hoyack proposal context from a fully pinned fixture."""
    client = Client(
        id=CLIENT_ID,
        company_name="Golden Co",
        contact_name="Pat Golden",
        billing_rate=125,
        created_at=FIXED_TIME,
        updated_at=FIXED_TIME,
    )
    proposal = Proposal(
        id=PROPOSAL_ID,
        client_id=CLIENT_ID,
        title="Golden Proposal",
        created_at=FIXED_TIME,
        updated_at=FIXED_TIME,
        defaults_snapshot=defaults_snapshot,
        support_annual_percent=15.0,
    )
    qa_records = [
        QARecord(
            id=UUID("00000000-0000-0000-0000-0000000000e1"),
            proposal_id=PROPOSAL_ID,
            section="overview",
            question_key="what_need_to_accomplish",
            question="What do they need to accomplish?",
            answer="Automate manual intake and reporting.",
        )
    ]
    with Session(db.engine) as session:
        return pws._proposal_context(proposal, client, qa_records, None, request or ProposalWriterRequest(), session=session)


def test_hoyack_prompt_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    # The company profile is stored data: the test's empty database seeds the default (get_profile), so the snapshot
    # is deterministic.
    _check_or_record("hoyack_prompt.txt", build_fixture_prompt())


def test_prompt_golden_is_unchanged_with_a_snapshot(monkeypatch) -> None:
    """A stamped proposal builds the same prompt: the golden file is compared, never recorded."""
    from app.schemas.defaults_snapshot import DefaultsSnapshot
    from app.schemas.payment_terms import PaymentTerms
    from app.schemas.quote import QuoteTerms
    from app.services.defaults_snapshot import LEGACY_MSA_DEFAULTS

    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    snapshot = DefaultsSnapshot(settings_version=1, payment_terms=PaymentTerms(type="net", advance_percent=50, net_days=45),
                                quote_terms=QuoteTerms(), msa_fields=LEGACY_MSA_DEFAULTS).model_dump(mode="json")
    prompt = build_fixture_prompt(defaults_snapshot=snapshot)
    assert prompt == (GOLDEN / "hoyack_prompt.txt").read_text()


def test_hoyack_draft_schema_unchanged() -> None:
    expected = json.loads((GOLDEN / "hoyack_draft_schema.json").read_text())
    assert ProposalDraft.model_json_schema() == expected


def test_golden_prompt_still_carries_hoyack_voice() -> None:
    """Guards against the snapshot being regenerated from a gutted prompt."""
    prompt = (GOLDEN / "hoyack_prompt.txt").read_text()
    assert "Preserve Hoyack's founder-led, practical style." in prompt
    assert "15 hours per week" in prompt


def test_hoyack_short_prompt_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: FIXED_AGENT_SETTINGS)
    _check_or_record("hoyack_prompt_short.txt", build_fixture_prompt(ProposalWriterRequest(short_bid=True)))


def test_short_golden_carries_the_short_targets() -> None:
    prompt = (GOLDEN / "hoyack_prompt_short.txt").read_text()
    assert "at most 1,200 characters" in prompt and "Page-fill targets" not in prompt
