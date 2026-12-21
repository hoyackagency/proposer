"""Exercise deterministic file readers through the real constrained parser."""
import hashlib
import io
import json

import pytest
from app.services.setup_fill import sources
from app.services.setup_fill.sections import example
from app.services.upload_guard import MAX_UPLOAD_BYTES
from docx import Document
from fastapi import HTTPException
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


def reply_text():
    return "```northstar-setup\n" + json.dumps(example("master"), indent=2) + "\n```"


def word(text):
    document = Document()
    for line in text.splitlines():
        document.add_paragraph(line)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def pdf(text):
    writer = PdfWriter()
    page = writer.add_blank_page(width=900, height=4000)
    font = DictionaryObject({NameObject(k): NameObject(v) for k, v in
                             [("/Type", "/Font"), ("/Subtype", "/Type1"), ("/BaseFont", "/Courier"), ("/Encoding", "/WinAnsiEncoding")]})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F"): font}),
    })
    # Hex text strings preserve the JSON's backslashes and parentheses.
    commands = [f"<{line.encode('ascii').hex()}> Tj T*" for line in text.splitlines()]
    stream = DecodedStreamObject()
    stream.set_data(("BT /F 9 Tf 10 3950 Td 11 TL\n" + "\n".join(commands) + "\nET").encode())
    page[NameObject("/Contents")] = stream
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize(("filename", "data", "status", "message"), [
    ("x.xlsx", b"", 415, "Save the sheet as CSV and upload that"),
    ("x.exe", b"", 415, ".md, .txt, .docx, .pdf"),
    ("x.pdf", pdf(""), 422, "no selectable text"),
    ("x.docx", b"bad", 422, "Word"),
    ("x.txt", b"x" * 300001, 422, "300,000"),
], ids=["spreadsheet", "other", "scan", "damaged", "long"])
def test_file_refusals(filename, data, status, message):
    with pytest.raises(HTTPException) as error:
        sources.text_of(filename, data)
    assert error.value.status_code == status and message in error.value.detail


def test_size_before_type_and_strip_nul_preserving_file_digest():
    with pytest.raises(HTTPException) as error:
        sources.text_of("too-large.exe", b"x" * (MAX_UPLOAD_BYTES + 1))
    assert error.value.status_code == 413 and "25 MB" in error.value.detail
    raw = b"\xef\xbb\xbfa\0b"
    assert sources.text_of("answer.TXT", raw) == ("ab", hashlib.sha256(raw).hexdigest(), 2)


@pytest.mark.parametrize(("extension", "encode"), [("docx", word), ("pdf", pdf)])
def test_master_reply_as_document(extension, encode):
    from app.services.setup_fill import parse

    data = encode(reply_text())
    text, digest, chars = sources.text_of("answer." + extension, data)
    assert digest == hashlib.sha256(data).hexdigest()
    assert parse.parse_reply(text.encode()) == (example("master"), chars)


def test_tolerance_preserves_quoted_values_and_merges_disjoint_sections():
    from app.services.setup_fill.parse import parse_reply

    brief = 'A ",}" remains as is,] even with a backslash \\'
    first = example("section:proposal.brief")
    first["proposal"]["brief"] = brief
    second = example("section:proposal.defaults")
    text = ("```json\n" + json.dumps(first)[:-2] + ",},}}\n```\n\n"
            + "```northstar-setup\n" + json.dumps(second) + "\n```")
    document, _ = parse_reply(text.encode())
    assert document["proposal"] == {"brief": brief, **second["proposal"]}


def test_tolerance_never_chooses_between_answers():
    from app.services.setup_fill.parse import parse_reply

    doc = json.dumps(example("step:business"))
    valid = f"```northstar-setup\n{doc}\n```\n"
    with pytest.raises(HTTPException, match="two answers for business.identity"):
        parse_reply((valid + valid.replace("northstar-setup\n", "json\n")).encode())
    for bad in (doc + "}}", doc + " trailing", doc.replace('"version": 1', '"version": 1, "version": 1'),
                doc.replace('"version": 1', '"version": true')):
        with pytest.raises(HTTPException) as error:
            parse_reply(f"```northstar-setup\n{bad}\n```".encode())
        assert error.value.status_code == 422


def test_csv_rejects_unknown_headers_and_more_than_500_rows():
    from app.services.setup_fill.parse import parse_csv
    from app.services.setup_fill.sections import CSV_TEMPLATES

    with pytest.raises(HTTPException) as error:
        parse_csv(b"fake,private\na,b")
    assert error.value.status_code == 422
    for template in CSV_TEMPLATES.values():
        assert all(column in error.value.detail for column in template.headers)
    assert "private" not in error.value.detail
    template = CSV_TEMPLATES["offers.csv"]
    lines = [",".join(template.headers)] + ["a,b,c,d,e,f,g,1"] * 501
    with pytest.raises(HTTPException, match="500"):
        parse_csv("\n".join(lines).encode())


def test_list_proposals_compare_stored_ids_titles_and_normalized_names():
    from app.models import Campaign, ContractTemplate
    from app.schemas.company_profile import ExperienceEntry
    from app.services.settings_store import NEUTRAL_SETTINGS
    from app.services.setup_fill import diff

    settings = NEUTRAL_SETTINGS.model_copy(deep=True)
    entry = ExperienceEntry(id="existing", title="Old  Survey", client_type="Research", summary="Previous")
    settings.writer.past_performance = [entry]
    settings.writer.facts = ["A fact"]
    settings.writer.policies = ["A rule"]
    offering = Campaign(name="Managed IT", kind="offering", offering_key="legacy_key")
    contract = ContractTemplate(title="CONFIDENTIALITY AGREEMENT", filename="nda.md", kind="nda", body_markdown="Terms")
    doc = example("master")
    row = doc["experience"]["past_performance"][0]
    doc["experience"]["past_performance"] = [{**row, "title": "old survey "}, {**row, "title": "Existing"}]
    doc["services"]["offerings"] = [{"name": "managed it"}, {"name": "Legacy Key"}]
    doc["facts"] = {"rules": ["A rule", "One more"], "facts": ["A fact", "New fact"]}
    result = {s.id: s.fields for s in diff.propose(doc, [], settings, [offering], [contract])}
    for field in result["experience.past_performance"]:
        assert field.status == "duplicate" and field.current == {"id": "existing", "title": "Old  Survey"}
        assert not field.default_accept and "existing" in field.note
    for field in result["services.offerings"]:
        assert field.status == "duplicate" and field.current["key"] == "legacy_key"
        assert field.current["updated_at"] == offering.updated_at.isoformat()
        assert not field.default_accept and "legacy_key" in field.note
    field = result["contracts.library"][0]
    assert field.status == "duplicate" and field.current["id"] == str(contract.id)
    assert field.current["version"] == contract.version and field.current["updated_at"] == contract.updated_at.isoformat()
    for key in ("facts.rules", "facts.facts"):
        assert [f.status for f in result[key]] == ["same", "new_item"]


def test_list_proposals_cap_each_list_and_note_cuts():
    from app.services.settings_store import NEUTRAL_SETTINGS
    from app.services.setup_fill import diff, targets

    doc = example("step:experience")
    row = doc["experience"]["past_performance"][0]
    doc["experience"]["past_performance"] = [
        {**row, "title": "A" * 200, "summary": "B" * 1400},
        *[{**row, "title": f"Work {i}"} for i in range(1, 101)],
    ]
    doc["services"] = {"offerings": [{"name": f"Offer {i}"} for i in range(25)]}
    warnings = []
    offers, work = diff.propose(doc, [], NEUTRAL_SETTINGS, warnings=warnings)
    assert len(offers.fields) == 20 and len(work.fields) == 100
    first = work.fields[0]
    assert len(first.proposed["title"]) == 160 and len(first.proposed["summary"]) == 1200
    assert "160" in first.note and "1,200" in first.note
    assert all(f"Offer {i}" in str(warnings) for i in range(20, 25))
    assert "Work 100" in str(warnings)
    assert targets._offering({"name": "24/7 support"}, 1)["profile"]["key"] == "o_24_7_support"
