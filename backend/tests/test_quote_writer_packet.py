"""Task 7: the writer and the review packet know the quote lines (names and scope for the writer, never money)."""
import json

from app.models.quote import QuoteLine
from app.schemas.proposal_writer import ProposalWriterRequest
from app.services import quote
from app.services.adversarial.packet import build_packet
from app.services.proposal_writer_service import _request_fact_lines
from tests.quote_fixtures import MONEY_FIELDS, all_keys, mixed_quote, quote_line
from tests.test_engagement_binding import STANDARD, standard_bound  # noqa: F401
from tests.visual_fixtures import visual_db  # noqa: F401
from tests.settings_fixtures import HOYACK_SETTINGS


def test_prompt_unchanged_without_lines():
    proposal, _ = mixed_quote()
    proposal.quote_lines = []
    assert quote.writer_fact_lines(proposal) == []
    assert "Quote lines" not in "\n".join(_request_fact_lines(ProposalWriterRequest()))


def test_prompt_lists_lines_without_money():
    proposal, _ = mixed_quote()
    lines = quote.writer_fact_lines(proposal)
    assert lines[0].startswith("Quote lines priced by the app (do not restate their amounts")
    assert lines[1:] == [
        "- Managed DevOps: 1 each, monthly, 12 months. Scope: Scope of Managed DevOps",
        "- Firewall appliance: 3 each, one-time. Scope: Scope of Firewall appliance",
        "- Extended monitoring (optional): 1 each, monthly, 12 months. Scope: Scope of Extended monitoring",
        "- Log storage: estimated 50 GB, billed on actual usage. Scope: Scope of Log storage",
    ]
    text = "\n".join(lines)
    assert "$" not in text and "cost" not in text.lower()
    for money in ("2500", "499.99", "0.40", "300"):
        assert money not in text


def test_quantity_prints_without_trailing_zeros():
    proposal, _ = mixed_quote()
    proposal.quote_lines = [quote_line(0, "Seats", "recurring_service", "annual", "100.0000", "1", unit="seat")]
    assert quote.writer_fact_lines(proposal)[1] == "- Seats: 100 seat, annual, 12 months. Scope: Scope of Seats"


def test_audit_offer_carries_the_block_only_with_lines():
    from app.services.adversarial.revision import audit_offer

    proposal, _ = mixed_quote()
    request = ProposalWriterRequest()
    assert "Quote lines priced by the app" in audit_offer(proposal, None, None, request, HOYACK_SETTINGS.commercial)
    proposal.quote_lines = []
    assert "Quote lines" not in audit_offer(proposal, None, None, request, HOYACK_SETTINGS.commercial)


def _packet(s, proposal):
    return build_packet(s, proposal, STANDARD.model_dump(), "rev")


def test_packet_has_quote_document(standard_bound):  # noqa: F811
    s, proposal, _ = standard_bound
    before = _packet(s, proposal)
    assert "quote-lines" not in [d["document_id"] for d in before["documents"]]
    s.add(QuoteLine(proposal_id=proposal.id, position=0, name="Managed DevOps", kind="recurring_service", unit="each",
                    billing="monthly", quantity=1, unit_price=2500, unit_cost=1900, scope_ref="Run the estate"))
    s.commit()
    s.refresh(proposal)
    after = _packet(s, proposal)
    docs_ = {d["document_id"]: d for d in after["documents"]}
    assert docs_["quote-lines"]["kind"] == "calculator"
    body = json.loads(docs_["quote-lines"]["text"])
    assert [l["name"] for l in body["lines"]][-1] == "Managed DevOps"
    assert body["terms"]["term_months"] and body["totals"]["monthly_recurring"] == 2500.0
    # The cost (1900) never reaches the packet: no unit_cost key anywhere, no line amount equal to it. The parsed
    # document is checked, not its text, which also holds the stored lines' random ids.
    assert "unit_cost" not in all_keys(after) and "unit_cost" not in all_keys(body)
    assert all(ln[field] != 1900 for ln in body["lines"] for field in MONEY_FIELDS)
    assert after["packet_sha256"] != before["packet_sha256"]
    line = proposal.quote_lines[0]
    line.quantity = 2
    s.add(line)
    s.commit()
    s.refresh(proposal)
    assert _packet(s, proposal)["packet_sha256"] != after["packet_sha256"]


def test_term_months_only_when_stored_terms_or_the_line_sets_them():
    proposal, _ = mixed_quote()
    proposal.quote_terms_json = None  # the rendered table would use the draft's term, which the writer cannot see here
    proposal.quote_lines = [quote_line(0, "Managed DevOps", "recurring_service", "monthly", "1", "2500"),
                            quote_line(1, "Seats", "recurring_service", "annual", "5", "10", unit="seat", term_months=24)]
    assert quote.writer_fact_lines(proposal)[1:] == [
        "- Managed DevOps: 1 each, monthly. Scope: Scope of Managed DevOps",
        "- Seats: 5 seat, annual, 24 months. Scope: Scope of Seats",
    ]
