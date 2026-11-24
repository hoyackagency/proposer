from types import SimpleNamespace

import app.services.document_service as docs
from app.services.export_check.checks import check_upwork_leak
from app.services.export_check.model import ExportFacts, ExportText, Section
from app.services.export_check.patterns import PHONE_RE, address_pattern
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE as EXECUTIVE_SIGNATURE_BLOCK, SEED_UPWORK_SIGNATURE as UPWORK_SIGNATURE_BLOCK

SAFE = SimpleNamespace(upwork_safe=True)


def scrub(text: str, client=None) -> str:
    return docs._upwork_safe_text(text, SAFE, client)


def leak(text: str, address: str | None = None) -> list[str]:
    facts = ExportFacts(format="pdf", upwork_safe=True, client_address=address)
    return [h.message for h in check_upwork_leak(ExportText(sections=[Section(heading="Overview", top="Overview", text=text)]), facts)]


def test_signature_becomes_two_lines() -> None:
    assert UPWORK_SIGNATURE_BLOCK == "-Brandon Cross\nCEO, Hoyack LLC"
    assert scrub(f"Thanks, Pat.\n\n{EXECUTIVE_SIGNATURE_BLOCK}") == "Thanks, Pat.\n\n-Brandon Cross\nCEO, Hoyack LLC"


def test_no_orphan_schedule_label_from_a_variant_signature() -> None:
    variant = ("Thanks.\n\n-Brandon Cross\nCEO, Hoyack LLC\nbrandon@hoyack.com\n(210)639-8324 - Cell\n\n"
               "Schedule a meeting:\nhttps://calendly.com/hoyack")
    assert scrub(variant) == "Thanks.\n\n-Brandon Cross\nCEO, Hoyack LLC\n"


def test_msa_preamble_omits_both_office_clauses() -> None:
    pre = ("is by and between Hoyack LLC, a Texas limited liability company with offices located at 118 Broadway, \\#221, "
           "San Antonio, TX 78205 (“Hoyack”), and Acme Co, a privately held company with offices located at 42 Elm St, "
           "Dayton OH (“Client”).")
    assert scrub(pre) == ("is by and between Hoyack LLC, a Texas limited liability company (“Hoyack”), and Acme Co, "
                          "a privately held company (“Client”).")


def test_four_phone_formats_are_removed_and_the_line_tidied() -> None:
    assert scrub("Call (210)639-8324 - Cell or (512) 967-3270, then 210-639-8324 or +1 210 639 8324 today.") == \
        "Call or, then or today."


def test_client_id_survives_and_a_bare_number_is_still_a_leak() -> None:
    assert scrub("Prepared for Upwork client 1020326286 (test pool)") == "Prepared for Upwork client 1020326286 (test pool)"
    assert scrub("client ID 1020326286") == "client ID 1020326286"
    assert leak("Upwork client 1020326286") == []
    assert leak("Call 2106398324") == ["Phone number visible in an Upwork-safe export"]
    assert [m.group(0) for m in PHONE_RE.finditer("(210)639-8324 - Cell; (512) 967-3270; 210-639-8324; +1 210 639 8324; 2106398324")] == \
        ["(210)639-8324 - Cell", "(512) 967-3270", "210-639-8324", "+1 210 639 8324", "2106398324"]


def test_markdown_without_contacts_is_byte_identical() -> None:
    md = "# Pricing\n\nIntro paragraph.\n\n| Milestone | Hours |\n| --- | ---: |\n| M1 | 10 |\n\n\nClosing line.  \n"
    assert scrub(md) == md


def test_scrub_keeps_figures_years_and_client_id() -> None:   # Review Focus 3
    text = ("Total $2,106,398 over 2026-2027.\n\nUpwork client 1020326286 approved.\n\n"
            "| Year | Amount |\n| --- | ---: |\n| 2026 | $1,053,199 |\n")
    assert scrub(text) == text and leak(text) == []


def test_a_contact_cell_empties_without_breaking_the_row() -> None:
    assert scrub("| Contact | pat@golden.example |") == "| Contact | |"


def test_reformatted_client_address_is_removed_and_flagged() -> None:   # §3.12 LC1 (f)
    client = SimpleNamespace(address="4500 Fredericksburg Rd, San Antonio, TX 78201")
    assert scrub("Visit 4500 Fredericksburg Rd San Antonio TX 78201 weekly.", client) == "Visit weekly."
    for variant in ("4500 Fredericksburg Rd San Antonio TX 78201", "4500 FREDERICKSBURG RD,\nSan Antonio, TX 78201"):
        assert leak(f"Visit {variant} weekly.", client.address) == ["Address visible in an Upwork-safe export"]
    assert address_pattern("Suite 221").search("Suite 2210") is None


def test_client_id_prefix_whitespace_runs_are_preserved():
    for prefix in ("Upwork client  ", "CLIENT ID\t\t", "client id\n  "):
        value = prefix + "1020326286 approved."
        assert scrub(value) == value
        assert leak(value) == []
    assert scrub("client id 1020326286; Call 2106398324") == "client id 1020326286; Call"


def test_multiline_address_is_scrubbed_before_leak_check():
    client = SimpleNamespace(address="4500 Fredericksburg Rd, San Antonio, TX 78201")
    value = "Untouched.  \n\nVisit 4500 FREDERICKSBURG RD,\nSan Antonio, TX 78201 weekly.\n\nTail.  \n"
    result = scrub(value, client)
    assert result == "Untouched.  \n\nVisit weekly.\n\nTail.  \n"
    assert leak(result, client.address) == []


def test_phone_boundaries_and_shared_sub_exclusions():
    value = "Upwork client  \t1020326286; client ID\n  1020326286; call 2106398324"
    assert PHONE_RE.sub("", value) == value.removesuffix("2106398324")
    assert PHONE_RE.search("121063983240") is None
    assert address_pattern("---").search("Anything") is None


def test_contact_scrub_preserves_crlf_and_untouched_spacing():
    value = "Intro.  \r\n\r\nMail pat@golden.example today.\r\n\r\nTail.  \r\n"
    assert scrub(value) == "Intro.  \r\n\r\nMail today.\r\n\r\nTail.  \r\n"
    assert docs._upwork_safe_text(value, SimpleNamespace(upwork_safe=False)) == value
