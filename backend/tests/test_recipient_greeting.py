"""A normal proposal's Executive Summary opens with the recipient's first name and a comma on a line of their own, then a
blank line, then the letter (owner ruling 2026-11-17). Only the line break is new: the signature block and every other
word stay as they were, and a client without a contact name and the short-bid path are unchanged."""

from types import SimpleNamespace

import pytest
from docx import Document
from sqlmodel import Session, SQLModel, create_engine

import app.services.document_storage as document_storage
from app.models import Client, Proposal, QARecord
from app.schemas.pricing import TAndMPricingRequest
from app.schemas.proposal_writer import ProposalDraft, ProposalWriterRequest
from app.services import document_service as docs
from app.services import greeting
from app.services import proposal_writer_service as pws
from app.services.pricing_service import create_t_and_m_pricing
from tests.test_services import _no_gateway, msa_docs  # noqa: F401

from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as SIGNATURE
# A letter that already thanks, reassures and closes: _strengthen_executive_summary adds nothing but the signature.
REST = ("for considering Hoyack for this work. I'm the right partner for this project because I start with the real "
        "workflow.\n\nThe next step is to approve this proposal.")
BODY = f"Thank you {REST}"
JAMES = Client(company_name="Acme", contact_name="James Rutland")
NO_CONTACT = Client(company_name="Acme")


def _draft(summary: str) -> ProposalDraft:
    return ProposalDraft(overview_objectives="Overview", issues_you_face="Issues", solutions_that_define_success="Solutions",
                         scope_limitations=["One focused workflow."], pricing="Hourly pricing.", executive_summary=summary,
                         adversarial_estimate_notes=[], research_plan=[])


def _strengthen(summary: str, client: Client, **kwargs) -> str:
    return pws._strengthen_executive_summary(_draft(summary), client, **kwargs).executive_summary


@pytest.mark.parametrize("written", [
    f"James,\n\n{BODY}",                    # already right
    f"James, thank you {REST}",             # the greeting inside the first paragraph
    f"Hi James, thank you {REST}",
    f"Hello James,\n{BODY}",
    f"Dear James,\n\n{BODY}",
    f"Dear James Rutland, thank you {REST}",
    f"James - thank you {REST}",
    f"James: thank you {REST}",
    f"James — thank you {REST}",
    f"James\n\n{BODY}",
    BODY,                                   # no greeting at all
])
def test_a_named_recipient_is_greeted_on_a_line_of_their_own(written: str) -> None:
    expected = f"James,\n\n{BODY}\n\n{SIGNATURE}"
    finished = _strengthen(written, JAMES)
    assert finished == expected
    assert _strengthen(finished, JAMES) == expected  # the function can run again on its own output
    assert finished.count("-Brandon Cross") == 1 and finished.count("James") == 1


def test_the_fallback_thanks_sentence_follows_the_greeting_line() -> None:
    finished = _strengthen("This project starts with one controlled automation workflow.", JAMES)
    assert finished.startswith(
        "James,\n\nThank you for the opportunity to put this proposal together for Acme. I appreciate the chance to help turn "
        "the workflow you described into a practical first automation win.\n\nThis project starts with one controlled automation workflow.")
    assert finished.endswith(SIGNATURE) and _strengthen(finished, JAMES) == finished


def test_a_sentence_that_only_starts_with_the_name_is_not_a_greeting() -> None:
    written = f"James's team asked for one controlled workflow. {BODY}"
    assert _strengthen(written, JAMES) == f"James,\n\n{written}\n\n{SIGNATURE}"


def test_a_client_without_a_contact_name_is_unchanged() -> None:
    assert _strengthen(BODY, NO_CONTACT) == f"{BODY}\n\n{SIGNATURE}"
    assert _strengthen(f"Acme, thank you {REST}", NO_CONTACT) == f"Acme, thank you {REST}\n\n{SIGNATURE}"
    plain = "This project starts with one controlled automation workflow."
    assert _strengthen(plain, NO_CONTACT).startswith(
        "Acme, thank you for the opportunity to put this proposal together for Acme. I appreciate the chance to help turn "
        f"the workflow you described into a practical first automation win.\n\n{plain}")
    assert _strengthen(plain, None).startswith("Client, thank you for the opportunity to put this proposal together for your team. ")


def test_the_short_bid_path_is_unchanged() -> None:
    written = f"James, thank you {REST}"
    for request in (ProposalWriterRequest(short_bid=True), ProposalWriterRequest(short_upwork_summary=True)):
        assert _strengthen(written, JAMES, request=request) == f"{written}\n\n{SIGNATURE}"
        assert _strengthen(written, JAMES, request=request, proposal=SimpleNamespace(upwork_safe=True, membership_id=None)) == written


def test_greeting_helpers() -> None:
    assert greeting.leading_name(f"James,\n\n{BODY}") == "James" and greeting.leading_name(f"James, thank you {REST}") is None
    assert greeting.leading_name(BODY) is None
    assert greeting.is_greeting_line("James,") and greeting.is_greeting_line(" Dear James, ")
    assert not greeting.is_greeting_line("James, thank you.") and not greeting.is_greeting_line("Thank you for the time.")


def test_a_master_revision_keeps_the_greeting_line() -> None:
    """The reviewed draft greets its recipient on a line of their own: whatever the revision made of that opening, the
    saved summary opens the same way. A draft written before the rule, and a short bid, are left as the revision wrote them."""
    from app.services.adversarial import revision

    reviewed = SimpleNamespace(raw={"executive_summary": f"James,\n\n{BODY}\n\n{SIGNATURE}"}, request=ProposalWriterRequest())
    expected = f"James,\n\nThank you for the time. A shorter letter.\n\n{SIGNATURE}"
    for revised in (f"James, thank you for the time. A shorter letter.\n\n{SIGNATURE}",   # folded into the sentence
                    f"Thank you for the time. A shorter letter.\n\n{SIGNATURE}",          # dropped
                    expected):
        candidate = {"executive_summary": revised}
        revision._restore_recipient_greeting(reviewed, candidate)
        assert candidate["executive_summary"] == expected
    inline = f"James, thank you for the time. A shorter letter.\n\n{SIGNATURE}"
    older = SimpleNamespace(raw={"executive_summary": f"James, thank you {REST}\n\n{SIGNATURE}"}, request=ProposalWriterRequest())
    short = SimpleNamespace(raw=reviewed.raw, request=ProposalWriterRequest(short_bid=True))
    for prepared in (older, short):
        candidate = {"executive_summary": inline}
        revision._restore_recipient_greeting(prepared, candidate)
        assert candidate["executive_summary"] == inline
    untouched = {"pricing": "Rendered."}
    revision._restore_recipient_greeting(reviewed, untouched)
    assert untouched == {"pricing": "Rendered."}


def test_every_export_prints_the_greeting_as_its_own_paragraph_under_the_heading(monkeypatch, msa_docs) -> None:  # noqa: F811
    """End to end through the writer's deterministic fallback: the Markdown, the print HTML and the Word file each print
    "James," as a paragraph of its own directly under the Executive Summary heading, then the letter, then the signature
    block as before. The heading, the greeting and the letter's first paragraph stay on one page."""
    monkeypatch.setattr(pws, "_prepare_hermes", _no_gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme", contact_name="James Rutland")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Acme Automation Proposal")
        session.add(proposal)
        session.commit()
        session.add(QARecord(proposal_id=proposal.id, section="overview", question_key="what_need_to_accomplish",
                             question="What do they need to accomplish?", answer="They need to automate manual intake and reporting."))
        session.commit()
        create_t_and_m_pricing(session, proposal.id, TAndMPricingRequest(sprint_blocks=1, hourly_rate=125, deposit_percentage=0.25))
        # short_bid=False: a budget this small would otherwise make it a short bid, whose summary is left as written.
        pws.run_proposal_writer(session, proposal.id, ProposalWriterRequest(target_budget=6000, short_bid=False, force_llm=False))
        summary = pws.latest_proposal_draft(session, proposal.id).executive_summary
        first = "Thank you for the opportunity to provide this proposal."
        assert summary.startswith(f"James,\n\n{first}") and summary.endswith(SIGNATURE)

        markdown = open(document_storage.resolve(docs.generate_markdown(session, proposal.id, force=True).storage_key),
                        encoding="utf-8").read()
        section = markdown[markdown.index("# Executive Summary\n"):]
        assert section.startswith(f"# Executive Summary\n\nJames,\n\n{first}")
        assert f"\n\n{SIGNATURE}\n" in section

        html = docs.render_preview_html(session, proposal.id)
        section = html[html.index("Executive Summary</h1>"):]
        section = section[:section.index("</section>")]
        # One keep-with-next unit: the heading, the greeting and the letter's first paragraph never part at a page end.
        assert section.startswith(f"Executive Summary</h1>\n<p>James,</p>\n<p>{first}")
        unit = section[:section.index("</div>")]
        assert "<p>James,</p>" in unit and unit.count("<p>") == 2
        assert '<div class="signature-block keep-together">\n<p>-Brandon Cross</p>\n<p>CEO, Hoyack LLC</p>\n' in section

        word = Document(document_storage.resolve(docs.generate_docx(session, proposal.id, force=True).storage_key))
        paragraphs = word.paragraphs
        at = next(i for i, p in enumerate(paragraphs) if p.style.name == "Section Heading" and p.text.endswith("Executive Summary"))
        assert paragraphs[at + 1].text == "James," and paragraphs[at + 2].text.startswith(first)
        assert paragraphs[at + 1].paragraph_format.keep_with_next and not paragraphs[at + 2].paragraph_format.keep_with_next
        signed = [p.text for p in paragraphs[at:]]
        start = signed.index("-Brandon Cross")
        assert signed[start:start + 3] == ["-Brandon Cross", "CEO, Hoyack LLC", "brandon@hoyack.com"]
        assert signed.count("James,") == 1
