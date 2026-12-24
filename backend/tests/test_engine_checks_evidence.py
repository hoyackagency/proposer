"""WS3c follow-ups task 2: run-change warning, single calculator, Gov payment terms."""
import json
from uuid import uuid4

import app.services.document_service as docs
from app.schemas.payment_terms import PaymentTerms
from app.services.engine_pricing import draft_run_mismatch
from app.services.export_check.checks import REGISTRY
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.runner import run as run_checks
from tests.test_engine_pricing_gov import offer
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_engine_pricing_writer import _engine_raw
from tests.test_gov import acme_context, generate, seed, session  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401


def _report(s, proposal, tmp_path) -> str:
    return docs.generate_markdown(s, proposal.id, force=True, output_dir=tmp_path / "out").check_report_json


def _stamp(monkeypatch, value: str) -> None:
    real = docs.latest_proposal_draft
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *a: real(*a).model_copy(update={"engine_run_id": value}))


def test_engine_run_changed_is_a_late_warn_check() -> None:
    assert list(REGISTRY)[-4:] == ["engine_run_changed", "chart_missing", "proposal_expired", "visual_unapproved"] and REGISTRY["engine_run_changed"].default == "warn"
    text = ExportText(sections=[Section(heading="Pricing", top="Pricing", text="x")])
    assert run_checks(text, ExportFacts(format="md")).findings == []
    report = run_checks(text, ExportFacts(format="md", engine_run_changed=True))
    assert [(f.id, f.severity) for f in report.findings] == [("engine_run_changed", "warn")]
    assert "regenerate" in report.findings[0].message


def test_standard_draft_from_an_earlier_run_warns(offered, bound, monkeypatch) -> None:
    s, proposal, run_, tmp_path = offered
    http = bound[0]
    _stamp(monkeypatch, str(uuid4()))
    assert "engine_run_changed" in _report(s, proposal, tmp_path)
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["draft_run_mismatch"] is True


def test_standard_draft_from_the_current_run_does_not_warn(offered, bound, monkeypatch) -> None:
    s, proposal, run_, tmp_path = offered
    http = bound[0]
    _stamp(monkeypatch, str(run_.id))
    assert "engine_run_changed" not in _report(s, proposal, tmp_path)
    assert http.get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["draft_run_mismatch"] is False


def test_unstamped_or_unoffered_draft_does_not_warn(offered, bound) -> None:
    s, proposal, run_, tmp_path = offered
    assert "engine_run_changed" not in _report(s, proposal, tmp_path)  # unstamped draft
    proposal.engine_offer_json = None
    s.add(proposal); s.commit()
    assert bound[0].get(f"/api/v1/proposals/{proposal.id}/engine-offer").json()["draft_run_mismatch"] is False


def test_gov_draft_from_an_earlier_run_warns(session, tmp_path, monkeypatch) -> None:
    proposal = seed(session, context=False)
    run_, _ = offer(session, proposal)
    _, draft = generate(session, proposal)
    assert draft.pricing_source == f"engine:{run_.id}"
    assert "engine_run_changed" not in _report(session, proposal, tmp_path)
    real = docs.latest_proposal_draft
    monkeypatch.setattr(docs, "latest_proposal_draft", lambda *a: real(*a).model_copy(update={"pricing_source": f"engine:{uuid4()}"}))
    assert "engine_run_changed" in _report(session, proposal, tmp_path)
    assert draft_run_mismatch(session, proposal, real(session, proposal.id).model_copy(update={"pricing_source": f"engine:{uuid4()}"})) is True


def test_packet_has_one_calculator_beside_the_engine_offer(offered) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, run_, _ = offered
    raw = _engine_raw(s, proposal, run_)
    raw["pricing_model"] = {"billing_rate": 1.0, "total_hours": 1.0, "total_budget": 1.0, "milestones": []}
    raw["pricing_snapshot"] = {"stale": True}
    calculators = [d["document_id"] for d in build_packet(s, proposal, raw, "rev")["documents"] if d["kind"] == "calculator"]
    assert calculators == ["engine-offer"]


def test_packet_keeps_stored_calculators_without_an_offer(offered) -> None:
    from app.services.adversarial.packet import build_packet

    s, proposal, run_, _ = offered
    proposal.engine_offer_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    raw = _engine_raw(s, proposal, run_)
    raw["pricing_model"] = {"billing_rate": 1.0, "total_hours": 1.0, "total_budget": 1.0, "milestones": []}
    calculators = [d["document_id"] for d in build_packet(s, proposal, raw, "rev")["documents"] if d["kind"] == "calculator"]
    assert "pricing-model" in calculators and "engine-offer" not in calculators


def _gov_with_text(session, text: str):
    ctx = acme_context().model_dump()
    ctx["payment_terms"] = text
    proposal = seed(session, context=False)
    proposal.payment_terms_json = PaymentTerms(type="net", advance_percent=20, net_days=30).model_dump_json()
    proposal.bid_context_json = json.dumps(ctx)
    session.add(proposal); session.commit()
    offer(session, proposal)
    generate(session, proposal)
    return proposal


def _gov_ids(session, proposal, tmp_path) -> list[str]:
    return [f["id"] for f in json.loads(docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "out").check_report_json)["findings"]]


def test_gov_engine_path_flags_a_mismatched_advance(session, tmp_path) -> None:
    proposal = _gov_with_text(session, "Hoyack invoices 50% of the fixed price as an advance at the start; the balance is due on acceptance.")
    assert "payment_conflict" in _gov_ids(session, proposal, tmp_path)


def test_gov_engine_path_passes_matching_advance(session, tmp_path) -> None:
    proposal = _gov_with_text(session, "Hoyack invoices 20% of the fixed price as an advance at the start; the balance is due on acceptance.")
    assert "payment_conflict" not in _gov_ids(session, proposal, tmp_path)


def test_payment_conflict_advance_percentage_units() -> None:
    facts = ExportFacts(format="md", payment_terms=PaymentTerms(type="net", advance_percent=20, net_days=30))
    ok = ExportText(sections=[Section(heading="Price", top="Price", text="Hoyack invoices 20% up front.")])
    bad = ExportText(sections=[Section(heading="Price", top="Price", text="Hoyack invoices 35% as an advance.")])
    wide = facts.__class__(format="md", payment_terms=facts.payment_terms, advance_wording_wide=True)
    assert run_checks(ok, wide).findings == []
    assert run_checks(bad, facts).findings == []  # standard wording: unchanged behaviour
    assert [f.id for f in run_checks(bad, wide).findings] == ["payment_conflict"]


def test_gov_wide_advance_sentence_yields_one_finding() -> None:
    from app.services.export_check.checks import check_payment_conflict
    terms = PaymentTerms(type="net", advance_percent=20, net_days=30)
    wide = ExportFacts(format="md", payment_terms=terms, advance_wording_wide=True)
    text = ExportText(sections=[Section(heading="Pricing", top="Pricing", text="Hoyack invoices 50% of the fixed price as an advance at the start.")])
    assert len(check_payment_conflict(text, wide)) == 1


def test_later_tranches_are_not_read_as_the_advance_on_standard_proposals() -> None:
    facts = ExportFacts(format="md", payment_terms=PaymentTerms(type="net", advance_percent=20, net_days=30))
    for sentence in ("Payment: 20% at signing, 40% at the start of phase two, 40% at acceptance.",
                     "The remaining 80% is paid at the start of acceptance testing.",
                     "We deliver 30% of the scope at kickoff and invoice monthly."):
        text = ExportText(sections=[Section(heading="Pricing", top="Pricing", text=sentence)])
        assert run_checks(text, facts).findings == [], sentence
