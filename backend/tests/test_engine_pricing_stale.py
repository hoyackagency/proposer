import json

import pytest

import app.services.document_service as docs
from app.services.export_check.checks import REGISTRY
from app.services.export_check.model import ExportBlocked, ExportFacts, ExportText, Section
from app.services.export_check.runner import run
from tests.test_engine_pricing_gov import offer
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.test_gov import acme_context, generate, seed, session  # noqa: F401


def test_engine_stale_check_blocks_by_default() -> None:
    assert REGISTRY["engine_stale"].default == "block"
    text = ExportText(sections=[Section(heading="Pricing", top="Pricing", text="x")])
    report = run(text, ExportFacts(format="md", engine_stale="the engine run was priced with outdated upwork_safe"))
    assert [f.id for f in report.blocking] == ["engine_stale"] and "upwork_safe" in report.findings[0].message


def test_stale_offer_blocks_export(offered) -> None:
    s, proposal, run_, tmp_path = offered
    proposal.upwork_safe = True
    s.add(proposal); s.commit()
    with pytest.raises(ExportBlocked) as caught:
        docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    assert "engine_stale" in {f.id for f in caught.value.report.blocking}


def blocked_ids(s, proposal, tmp_path) -> set[str]:
    with pytest.raises(ExportBlocked) as caught:
        docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "out")
    return {f.id for f in caught.value.report.blocking}


def test_gov_export_blocks_when_the_offer_was_cleared_after_engine_pricing(session, tmp_path) -> None:
    proposal = seed(session, context=False)
    offer(session, proposal)
    _, draft = generate(session, proposal)
    assert draft.pricing_source.startswith("engine:")
    proposal.engine_offer_json = None
    session.add(proposal); session.commit()
    assert "engine_stale" in blocked_ids(session, proposal, tmp_path)


def test_gov_export_blocks_on_price_items_conflict(session, tmp_path) -> None:
    proposal = seed(session)
    _, draft = generate(session, proposal)
    offer(session, proposal)
    context = acme_context().model_dump()
    context["price_items"] = [{"item_id": "CLIN 0001", "description": "Acme pilot", "period": "Base period"}]
    proposal.bid_context_json = json.dumps(context); session.add(proposal); session.commit()
    assert "engine_stale" in blocked_ids(session, proposal, tmp_path)


def test_gov_export_with_a_live_offer_is_not_stale(session, tmp_path) -> None:
    proposal = seed(session, context=False)
    offer(session, proposal)
    generate(session, proposal)
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "out")
    assert "engine_stale" not in record.check_report_json


# --- final-review fix: a stale offer never blocks Planning or Thunderstaff exports (one shared predicate) ---
def _make_stale(s, proposal) -> None:
    proposal.upwork_safe = True  # the run's stamped commercial settings no longer match
    s.add(proposal); s.commit()


def _report(s, proposal, tmp_path) -> str:
    return docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out").check_report_json


def test_stale_offer_does_not_block_a_planning_proposal(offered, bound) -> None:
    from app.models import AgentRun

    s, proposal, run_, tmp_path = offered
    http = bound[0]
    _make_stale(s, proposal)
    assert "engine_stale" in _report(s, proposal, tmp_path)  # control: a standard proposal is blocked
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"engagement_kind": "greenfield"}),
                   output_json=json.dumps({"planning_table": {"engagement_kind": "greenfield"}})))
    s.commit()
    assert "engine_stale" not in _report(s, proposal, tmp_path)
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["stale_reason"] is None


def test_stale_offer_does_not_block_a_thunderstaff_proposal(offered, monkeypatch) -> None:
    import app.services.proposal_writer_service as writer
    from app.models import Campaign

    s, proposal, run_, tmp_path = offered
    _make_stale(s, proposal)
    monkeypatch.setattr(writer, "_proposal_campaigns", lambda p: [Campaign(name="T", variant="thunderstaff_subscription")])
    assert "engine_stale" not in _report(s, proposal, tmp_path)


def test_stale_offer_does_not_block_planning_or_thunderstaff_gov_drafts(session, tmp_path, monkeypatch) -> None:
    proposal = seed(session, context=False)
    _, draft = generate(session, proposal)
    offer(session, proposal)
    _make_stale(session, proposal)
    real = docs.latest_proposal_draft
    for variant in ("planning_fixed", "thunderstaff_subscription"):
        monkeypatch.setattr(docs, "latest_proposal_draft", lambda *a, v=variant: real(*a).model_copy(update={"commercial_variant": v}))
        assert "engine_stale" not in _report(session, proposal, tmp_path)
    monkeypatch.setattr(docs, "latest_proposal_draft", real)
    assert "engine_stale" in _report(session, proposal, tmp_path)  # control: the implementation variant is blocked
