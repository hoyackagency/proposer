"""The export identity (Unified Settings step 6): its scope, the signature it renders and the matchers built from it.

The seed renders today's blocks byte for byte; the matchers know the current block, every earlier one and the legacy
Hoyack block, so a draft written under an earlier signature is still recognised; a neutral identity renders nothing.
"""

from app.services.identity import (
    ExportIdentity, bound_for_proposal, cover_lines, cover_url, current_identity, executive_signature_re,
    identity_for, identity_scope, known_signatures, render_signature, render_upwork_signature, scrub_addresses,
    seed_identity_scope, signature_closing_lines, signature_first_lines, with_export_identity,
)
from app.services.org_settings_seed import HOYACK_SIGNATURE, LEGACY_ADDRESS_VARIANTS, neutral_identity
from app.services.settings_store import get_org_settings, write_group
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE, SEED_UPWORK_SIGNATURE, identity, other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, make_proposal


def _other() -> ExportIdentity:
    return ExportIdentity(other_identity(), ACME)


def test_seed_signature_renders_todays_block_byte_for_byte():
    assert render_signature(seed_identity_scope().settings.signature) == SEED_EXECUTIVE_SIGNATURE
    assert render_upwork_signature(seed_identity_scope().settings.signature) == SEED_UPWORK_SIGNATURE


def test_a_block_without_a_scheduling_link_ends_at_its_last_phone():
    rendered = render_signature(other_identity().signature)
    assert rendered == ("-Nora West\nPrincipal, Northwind Consulting\nnora@northwind.example\n(207) 555-0142 - Office")
    assert "(207) 555-0142 - Office" in signature_closing_lines(_other())
    assert render_upwork_signature(other_identity().signature) == "-Nora West\nPrincipal, Northwind Consulting"


def test_a_phone_without_a_label_and_a_block_without_a_title():
    block = other_identity().signature.model_copy(update={"title": "", "email": None})
    block.phones[0] = block.phones[0].model_copy(update={"label": ""})
    assert render_signature(block) == "-Nora West\n(207) 555-0142"
    assert render_upwork_signature(block) == "-Nora West"


def test_signature_pattern_matches_the_current_and_every_earlier_block():
    ident = ExportIdentity(identity(signature=other_identity().signature, signature_history=[HOYACK_SIGNATURE]), None)
    for block in (other_identity().signature, HOYACK_SIGNATURE):
        match = executive_signature_re(ident).search("Thanks.\n\n" + render_signature(block))
        assert match and match.group(0).strip().endswith(render_signature(block).splitlines()[-1])


def test_known_signatures_put_the_current_first_and_the_seed_tuple_is_the_hoyack_block():
    assert known_signatures(seed_identity_scope()) == (HOYACK_SIGNATURE,)
    ident = ExportIdentity(identity(signature=other_identity().signature, signature_history=[HOYACK_SIGNATURE]), None)
    assert known_signatures(ident) == (other_identity().signature, HOYACK_SIGNATURE)
    assert signature_first_lines(ident) == frozenset({"-Nora West", "-Brandon Cross"})
    assert signature_closing_lines(seed_identity_scope()) == frozenset({"https://calendly.com/hoyack"})


def test_the_seed_pattern_matches_what_the_writer_matched_before():
    pattern = executive_signature_re(seed_identity_scope())
    text = "Summary.\n\nWarm regards,\n\n" + SEED_EXECUTIVE_SIGNATURE
    match = pattern.search(text)
    assert match and text[: match.start()].strip() == "Summary." and match.group(0).endswith("https://calendly.com/hoyack")


def test_scrub_addresses_start_with_todays_ten_and_add_current_and_earlier_ones():
    assert scrub_addresses(seed_identity_scope()) == LEGACY_ADDRESS_VARIANTS
    seed_lines = ["118 Broadway", "Suite 221", "San Antonio, Texas 78205"]
    ident = ExportIdentity(other_identity().model_copy(update={"address_history": [seed_lines]}), ACME)
    assert scrub_addresses(ident) == LEGACY_ADDRESS_VARIANTS + (
        "40 Harbor Street, Portland, Maine 04101", "40 Harbor Street", "Portland, Maine 04101",
    )  # the seed address, joined and line by line, is already among today's variants
    earlier = ExportIdentity(other_identity().model_copy(update={"address_history": [["1 Elm Road", "Bath, Maine"]]}), ACME)
    assert scrub_addresses(earlier)[-3:] == ("1 Elm Road, Bath, Maine", "1 Elm Road", "Bath, Maine")


def test_unbound_scope_is_the_seed_and_a_bound_scope_is_restored_on_exit():
    assert current_identity() == seed_identity_scope()
    with identity_scope(_other()):
        assert current_identity() == _other()
        with identity_scope(seed_identity_scope()):
            assert current_identity() == seed_identity_scope()
        assert current_identity() == _other()
    assert current_identity() == seed_identity_scope()


def test_identity_for_prefers_the_proposals_organization(db_session):
    proposal = make_proposal(db_session, ACME)
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)
    null_before = get_org_settings(db_session, None).identity
    stored = get_org_settings(db_session, ACME).identity  # other_identity() with the seed's block and address as history
    assert stored.signature == other_identity().signature and stored.signature_history == [HOYACK_SIGNATURE]
    assert identity_for(db_session, proposal=proposal, organization_id=CLIENT_ORG) == ExportIdentity(stored, ACME)
    assert identity_for(db_session, organization_id=ACME).settings == stored
    assert get_org_settings(db_session, None).identity == null_before


def test_with_export_identity_binds_the_proposals_identity(db_session, isolated_global_engine):
    import app.core.db as db

    proposal = make_proposal(db_session, ACME)
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)

    @with_export_identity
    def export(session, proposal_id, suffix=""):
        return current_identity().settings.prepared_by + suffix

    assert export(db_session, proposal.id, suffix="!") == "Nora West!"
    assert export(db_session, None) == seed_identity_scope().settings.prepared_by
    with bound_for_proposal(db.engine, proposal.id):
        assert current_identity().organization_id == ACME
    assert current_identity() == seed_identity_scope()


def test_a_client_organization_reads_the_neutral_identity(db_session):
    client = identity_for(db_session, organization_id=CLIENT_ORG)
    assert client.settings.prepared_by == "Proposal team"
    assert client.settings.legal_name == ""
    assert client.settings.signature is None


def test_neutral_identity_renders_no_lines():
    neutral = ExportIdentity(neutral_identity(), CLIENT_ORG)
    assert cover_lines(neutral, upwork_safe=False) == [] and cover_lines(neutral, upwork_safe=True) == []
    assert cover_url(neutral) == ""
    assert render_signature(None) == "" and render_upwork_signature(None) == ""
    assert known_signatures(neutral) == (HOYACK_SIGNATURE,)
    assert executive_signature_re(neutral).search(SEED_EXECUTIVE_SIGNATURE)


def test_cover_lines_and_url_of_the_seed():
    seed = seed_identity_scope()
    assert cover_lines(seed, upwork_safe=False) == ["Hoyack, LLC", "118 Broadway", "Suite 221", "San Antonio, Texas 78205"]
    assert cover_lines(seed, upwork_safe=True) == ["Hoyack, LLC"]
    assert cover_url(seed) == "http://www.hoyack.com/"
    with_scheme = ExportIdentity(identity(website="https://example.com/x"), None)
    assert cover_url(with_scheme) == "https://example.com/x"


# --- Task 5: exports print the organization's identity and recognise every saved signature -------------------------

import json  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import zipfile  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import select  # noqa: E402

import app.services.document_service as docs  # noqa: E402
from app.core.db import get_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AgentRun, Client  # noqa: E402
from app.services.company_profile import prepared_by  # noqa: E402
from app.services.export_check import extract  # noqa: E402
from app.services.export_check import gate  # noqa: E402
from app.services.layout.overrides import (  # noqa: E402
    is_signature_end, is_signature_start, split_prose_template, survives_replacement,
)
from app.schemas.org_settings import PhoneLine, SignatureBlock  # noqa: E402
from tests.settings_fixtures import seed_hoyack_settings  # noqa: E402
from tests.test_charts_binding import fake_render  # noqa: E402,F401
from tests.test_engagement_binding import standard_bound  # noqa: E402,F401
from tests.visual_fixtures import visual_db  # noqa: E402,F401

SEED_ADDRESS = "118 Broadway, Suite 221, San Antonio, Texas 78205"
HOYACK_LITERALS = ("Hoyack, LLC", "Hoyack LLC", "Brandon Cross", "118 Broadway", "brandon@", "639-8324", "calendly.com",
                   "www.hoyack.com")


def _move_to(s, proposal, organization_id) -> None:
    """The proposal and its client belong to the organization (fk_proposal_organization_client)."""
    seed_hoyack_settings(s)
    client = s.get(Client, proposal.client_id)
    client.organization_id = organization_id
    proposal.organization_id = organization_id
    s.add(client); s.add(proposal); s.commit(); s.refresh(proposal)


def _as_other(s, proposal) -> None:
    """The proposal in ACME, whose identity is then saved as other_identity() (the seed block and address go to history)."""
    _move_to(s, proposal, ACME)
    seed_hoyack_settings(s, ACME)
    write_group(s, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)


def _store_summary(s, proposal, summary: str) -> None:
    run = s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).first()
    raw = json.loads(run.output_json)
    raw["executive_summary"] = summary
    run.output_json = json.dumps(raw)
    s.add(run); s.commit()


def _markdown(s, proposal, directory: Path) -> str:
    record = docs.generate_markdown(s, proposal.id, output_dir=directory, persist=False, force=True)
    return next(directory.rglob(record.filename)).read_text(encoding="utf-8")


def _docx(s, proposal, directory: Path) -> tuple[str, Path]:
    record = docs.generate_docx(s, proposal.id, output_dir=directory, persist=False, force=True)
    path = next(directory.rglob(record.filename))
    return "\n".join(section.text for section in extract.from_docx(path).sections), path


def _print_html(s, proposal, monkeypatch, request) -> str:
    # Snap Chromium cannot see pytest's private /tmp, so the PDF renders under tests/ and is removed afterwards.
    directory = Path(tempfile.mkdtemp(prefix="pdf-out-", dir=Path(__file__).resolve().parent))
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    captured: list[str] = []
    docs.generate_pdf(s, proposal.id, force=True, persist=False, capture_print=captured.append)
    return captured[-1]


def test_markdown_docx_and_print_html_use_the_bound_identity(fake_render, standard_bound, monkeypatch, request):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    other = other_identity()
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, _ = _docx(s, proposal, tmp_path / "docx")
    print_html = _print_html(s, proposal, monkeypatch, request)
    for label, text in (("markdown", markdown), ("docx", docx_text), ("print html", print_html)):
        for value in (other.legal_name, *other.address_lines, other.website):
            assert value in text, (label, value)
        assert "Prepared by: Nora West" in text, label
        assert "Hoyack, LLC" not in text and "118 Broadway" not in text, label
    assert '<a href="http://www.northwind.example/">www.northwind.example</a>' in markdown
    assert other.footer in docx_text and f'content: "{other.footer}"' in print_html
    assert 'alt="Hoyack"' not in markdown  # the bundled logo is Hoyack's: it prints only for Hoyack's legal name


def test_upwork_safe_export_drops_a_superseded_signature_and_address(fake_render, standard_bound):
    s, proposal, tmp_path = standard_bound
    _store_summary(s, proposal, "Michael,\n\nI can start Monday. Visit us at " + SEED_ADDRESS + " or 40 Harbor Street, "
                   "Portland, Maine 04101.\n\n" + SEED_EXECUTIVE_SIGNATURE)  # written under the seed signature
    _as_other(s, proposal)
    proposal.upwork_safe = True
    s.add(proposal); s.commit()
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, _ = _docx(s, proposal, tmp_path / "docx")
    for label, text in (("markdown", markdown), ("docx", docx_text)):
        assert "-Brandon Cross\nCEO, Hoyack LLC" in text, label
        for leaked in ("brandon@", "639-8324", "967-3270", "calendly.com", "118 Broadway", "40 Harbor Street"):
            assert leaked not in text, (label, leaked)
    for export in (docs.generate_markdown, docs.generate_docx):
        report = json.loads(export(s, proposal.id, output_dir=tmp_path / "check", persist=False).check_report_json)
        assert "upwork_leak" not in {finding["id"] for finding in report["findings"]}


def test_client_export_without_a_draft_never_names_hoyack(fake_render, standard_bound, monkeypatch, request):
    """The fallback executive summary of a proposal with no draft names the organization, not Hoyack."""
    s, proposal, tmp_path = standard_bound
    for run in s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).all():
        s.delete(run)
    s.commit()
    _move_to(s, proposal, CLIENT_ORG)
    proposal.msa_template = "none"
    s.add(proposal); s.commit()
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, _ = _docx(s, proposal, tmp_path / "docx")
    print_html = _print_html(s, proposal, monkeypatch, request)
    for label, text in (("markdown", markdown), ("docx", docx_text), ("print html", print_html)):
        assert "After that, we can begin execution" in text, label
        assert "Hoyack" not in text, (label, [line for line in text.splitlines() if "Hoyack" in line])


CLIENT_SIGNATURE = SignatureBlock(name="Pat Lee", title="Director, Client Co", email="pat@client.example",
                                  phones=[PhoneLine(number="(415) 555-0199", label="Office")], scheduling_url=None)
HOYACK_NEEDLES = ("brandon@hoyack.com", "639-8324", "967-3270", "calendly.com", "Brandon Cross", "CEO, Hoyack LLC")


def _as_client_with_signature(s, proposal) -> None:
    """The proposal in a client organization whose owner saved a legal name and a signature of its own (its earlier
    signature was none, so the Hoyack block is in neither its current block nor its history)."""
    _move_to(s, proposal, CLIENT_ORG)
    own = neutral_identity().model_copy(update={"legal_name": "Client Co", "signature": CLIENT_SIGNATURE})
    write_group(s, CLIENT_ORG, "identity", own, expected_version=None, actor=OLIVE)
    assert HOYACK_SIGNATURE not in get_org_settings(s, CLIENT_ORG).identity.signature_history
    proposal.msa_template = "none"
    s.add(proposal); s.commit()


def test_client_with_its_own_signature_never_prints_the_legacy_hoyack_block(fake_render, standard_bound, monkeypatch,
                                                                           request):
    s, proposal, tmp_path = standard_bound
    _store_summary(s, proposal, "Michael,\n\nI can start Monday.\n\nWarm regards,\n\n" + SEED_EXECUTIVE_SIGNATURE)
    _as_client_with_signature(s, proposal)
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, _ = _docx(s, proposal, tmp_path / "docx")
    print_html = _print_html(s, proposal, monkeypatch, request)
    for label, text in (("markdown", markdown), ("docx", docx_text), ("print html", print_html)):
        for needle in HOYACK_NEEDLES:
            assert needle not in text, (label, needle)
        assert "I can start Monday." in text and "Pat Lee" in text and "pat@client.example" in text, label
        assert "Hoyack" not in text, (label, [line for line in text.splitlines() if "Hoyack" in line])
        assert "Client Co will invoice" in text and "before Client Co expands beyond the agreed scope" in text, label


def test_the_legacy_block_is_resigned_with_the_current_block_and_kept_where_it_is_known():
    text = "Thanks.\n\nWarm regards,\n\n" + SEED_EXECUTIVE_SIGNATURE
    client = ExportIdentity(neutral_identity().model_copy(update={"signature": CLIENT_SIGNATURE}), CLIENT_ORG)
    with identity_scope(client):
        assert docs._upwork_safe_text(text, None) == "Thanks.\n\nWarm regards,\n\n" + render_signature(CLIENT_SIGNATURE)
    earlier = ExportIdentity(other_identity().model_copy(update={"signature_history": [HOYACK_SIGNATURE]}), ACME)
    for known in (seed_identity_scope(), earlier):
        with identity_scope(known):
            assert docs._upwork_safe_text(text, None) == text


def test_fallback_summary_and_filler_label_name_the_export_identity():
    from docx import Document

    from app.services.layout.kit import PROPOSED_LABEL, proposed_label

    def summary() -> str:
        markdown = docs._deterministic_executive_summary_markdown(None, [])
        doc = Document()
        docs._add_deterministic_executive_summary(doc, None, [])
        return markdown + "\n" + "\n".join(paragraph.text for paragraph in doc.paragraphs)

    seed_text = summary()  # unbound: the seed, as before identity was a setting
    assert "After that, Hoyack can begin execution" in seed_text
    assert proposed_label() == PROPOSED_LABEL == "Hoyack's proposed approach for this engagement; confirmed at kickoff"
    with identity_scope(_other()):
        assert "After that, Northwind Consulting, LLC can begin execution" in summary()
        assert proposed_label() == "Northwind Consulting, LLC's proposed approach for this engagement; confirmed at kickoff"
    with identity_scope(ExportIdentity(neutral_identity(), CLIENT_ORG)):
        text = summary()
        assert "After that, we can begin execution" in text and "Hoyack" not in text
        assert proposed_label() == "Proposed approach for this engagement; confirmed at kickoff"


def test_layout_pass_keeps_an_earlier_signature_as_template():
    section = "I can start Monday.\n\nThe work takes six weeks.\n\n" + SEED_EXECUTIVE_SIGNATURE
    with identity_scope(_other()):
        assert is_signature_start("-Brandon Cross") and is_signature_start("  -Nora West ")
        assert is_signature_end("https://calendly.com/hoyack") and is_signature_end("(207) 555-0142 - Office")
        assert survives_replacement("-Brandon Cross") and not survives_replacement("I can start Monday.")
        prose, template = split_prose_template(section)
    assert prose == "I can start Monday.\n\nThe work takes six weeks."
    assert template == SEED_EXECUTIVE_SIGNATURE


def test_preview_and_dry_run_check_see_the_proposals_identity(fake_render, standard_bound, monkeypatch):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(tmp_path / "out")))
    preview = docs.render_preview_html(s, proposal.id)
    assert "Northwind Consulting, LLC" in preview and "Hoyack, LLC" not in preview
    seen: list = []
    real_run = gate.run

    def run(text, facts, severities):
        seen.append(current_identity().organization_id)
        return real_run(text, facts, severities)

    monkeypatch.setattr(gate, "run", run)
    app.dependency_overrides[get_session] = lambda: s
    try:
        http = TestClient(app)
        assert "Northwind Consulting, LLC" in http.get(f"/api/v1/proposals/{proposal.id}/documents/preview").text
        assert http.post(f"/api/v1/proposals/{proposal.id}/documents/check?format=markdown").status_code == 200
    finally:
        app.dependency_overrides.clear()
    assert seen == [ACME]
    assert current_identity() == seed_identity_scope()


def test_generated_document_records_the_prepared_by_name(fake_render, standard_bound):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    record = docs.generate_markdown(s, proposal.id, output_dir=tmp_path / "md", force=True)
    assert record.created_by == prepared_by(proposal) == "Nora West"


def test_client_export_prints_no_hoyack_identity(fake_render, standard_bound, monkeypatch, request):
    s, proposal, tmp_path = standard_bound
    _store_summary(s, proposal, "Michael,\n\nI can start Monday.\n\nWarm regards,\n\n" + SEED_EXECUTIVE_SIGNATURE)
    _move_to(s, proposal, CLIENT_ORG)
    proposal.msa_template = "none"  # the neutral contract default: Hoyack's MSA never attaches
    s.add(proposal); s.commit()
    (docs.LOGO_PATH.parent / "logo-dark.png").write_bytes(docs.LOGO_PATH.read_bytes())  # the band's logo, were it Hoyack's
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, docx_path = _docx(s, proposal, tmp_path / "docx")
    print_html = _print_html(s, proposal, monkeypatch, request)
    for label, text in (("markdown", markdown), ("docx", docx_text), ("print html", print_html)):
        for literal in HOYACK_LITERALS:
            assert literal not in text, (label, literal)
        assert "Proposal team" in text, label
        assert "Warm regards" not in text and "I can start Monday." in text, label
        assert "Hoyack" not in text, (label, [line for line in text.splitlines() if "Hoyack" in line])
        assert "We will invoice" in text and "we will invoice monthly" in text, label  # the stored draft's terms
        assert "before we expand beyond the agreed scope" in text and "We provide ongoing support" in text, label
    assert 'alt="Hoyack"' not in markdown and '<img class="logo"' not in print_html
    assert '<p class="cover-contact"></p>' not in print_html and '<p class="cover-url">' not in print_html
    assert '@bottom-left { content: "";' in print_html
    with zipfile.ZipFile(docx_path) as archive:
        band = archive.read("word/document.xml").decode().split("</w:tbl>", 1)[0]
        footers = [archive.read(name).decode() for name in archive.namelist() if name.startswith("word/footer")]
    assert "<w:drawing" not in band
    assert all("Confidential" not in footer for footer in footers)


def test_internal_export_of_a_draft_keeps_the_hoyack_sentences(fake_render, standard_bound, monkeypatch, request):
    """The seed's export of the same draft is unchanged: the template sentences still name Hoyack (the goldens hold
    the bytes)."""
    s, proposal, tmp_path = standard_bound
    markdown = _markdown(s, proposal, tmp_path / "md")
    docx_text, _ = _docx(s, proposal, tmp_path / "docx")
    for label, text in (("markdown", markdown), ("docx", docx_text)):
        assert "Payment terms: Hoyack will invoice" in text and "After kickoff, Hoyack will invoice monthly" in text, label
        assert "before Hoyack expands beyond the agreed scope" in text and "Hoyack provides ongoing support" in text, label


def test_writer_sentences_speak_in_the_export_identity_and_still_parse():
    from decimal import Decimal

    from app.schemas.payment_terms import PaymentTerms
    from app.services import commercial as commercial_service
    from app.services import support_pricing
    from app.services.engagement import terms_from_pricing_text
    from app.services.identity import in_export_voice
    from app.services.proposal_writer_service import _constraint_terms, _escrow_text, _structured_payment_terms
    from app.services.org_settings_seed import seed_identity

    named = ExportIdentity(neutral_identity().model_copy(update={"legal_name": "Client Co"}), None)
    blank = ExportIdentity(neutral_identity(), None)
    all_terms = [
        PaymentTerms(type="deposit_monthly", advance_percent=20, net_days=15, monthly_ceiling=9000, review_days=5),
        PaymentTerms(type="net", advance_percent=10, net_days=30),
        PaymentTerms(type="substantial_completion", advance_percent=0, net_days=45),
        PaymentTerms(type="monthly_fee", advance_percent=0, net_days=15, monthly_amount=4000, term_months=6),
        PaymentTerms(type="upwork_hourly", weekly_hours_limit=20),
    ]
    seed_sentences = [_structured_payment_terms(t) for t in all_terms]  # unbound: the seed
    assert all("Hoyack" in sentence for sentence in seed_sentences)
    assert seed_sentences[0].startswith("Payment terms: Hoyack will invoice 20% of the approved project budget")
    for identity, needle in ((named, "Client Co"), (blank, None)):
        with identity_scope(identity):
            sentences = [_structured_payment_terms(t) for t in all_terms]
            extra = [_constraint_terms("no deposit, substantial completion, net 30")[0], _escrow_text(30, "escrow"),
                     commercial_service.subscription_prompt_sentence(get_org_settings_default_commercial()),
                     support_pricing.pricing_paragraph(support_pricing.SupportTerms(
                         Decimal(15), Decimal(10000), Decimal(1500), Decimal(125), Decimal(125)))]
        for sentence in (*sentences, *extra):
            assert "Hoyack" not in sentence, sentence
            if needle:
                assert needle in sentence, sentence
        if needle is None:
            assert sentences[0].startswith("Payment terms: We will invoice 20%") and "we will invoice monthly" in sentences[0]
            assert "Payment terms: We bill the hours worked each week" in sentences[4]
            assert extra[0] == ("Payment terms: We will not invoice a project deposit for this engagement. "
                                "We will invoice upon substantial completion, with payment due 30 days after substantial completion.")
        for terms, sentence, seed_sentence in zip(all_terms, sentences, seed_sentences):  # the parser reads both wordings
            assert terms_from_pricing_text(sentence) == terms_from_pricing_text(seed_sentence) == terms, sentence
    seed = ExportIdentity(seed_identity(), None)
    assert in_export_voice("Hoyack will invoice. Hoyack provides x.", seed) == "Hoyack will invoice. Hoyack provides x."
    assert in_export_voice("Payment terms: Hoyack will invoice; after that Hoyack expands.", blank) == (
        "Payment terms: We will invoice; after that we expand.")
    assert in_export_voice("Hoyack is a fit; Hoyack LLC", blank) == "Hoyack is a fit; Hoyack LLC"  # only template verbs


def get_org_settings_default_commercial():
    from app.services.org_settings_seed import seed_commercial

    return seed_commercial(None)


def test_chart_source_follows_the_export_identity_and_keeps_authored_sources():
    from app.services.charts.render import _prepare

    spec = {"title": "Pilot budget", "height": 80, "source": "Hoyack estimate"}
    assert _prepare(spec)["source"] == "Hoyack estimate"
    with identity_scope(_other()):
        assert _prepare(spec)["source"] == f"{other_identity().legal_name} estimate"
        assert _prepare({**spec, "source": "Customer survey"})["source"] == "Customer survey"
    with identity_scope(ExportIdentity(neutral_identity(), CLIENT_ORG)):
        assert _prepare(spec)["source"] == "Estimate"


def test_mixed_case_website_on_cover(tmp_path):
    from app.services.document_service import _markdown_text_to_print_html
    link = '<a href="HtTpS://example.org">example.org</a>'
    html = _markdown_text_to_print_html(f'# Proposal\n\n<p class="cover-url">{link}</p>\n\n# First', tmp_path, 'Proposal')
    assert link in html
    assert '&lt;p class="cover-url"' not in html
