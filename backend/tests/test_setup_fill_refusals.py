# ruff: noqa: F401,F811 -- pytest fixtures
"""What a person is told when an upload or a pasted reply cannot be used."""
import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.models import SetupFill
from app.services import runtime_resolver
from tests.settings_fixtures import http, signed_in
from tests.test_setup_fill_autofill import ROOT, block, member
from tests.test_setup_fill_parse import pdf, word
from tests.test_setup_fill_worker import enabled

RESUME = "Rowan Pine\nDirector, Brightline Studio\nrowan@brightline.example"
NO_READER = "We can't read documents in this workspace yet. Paste a reply from your own AI, or fill in the fields by hand."
NO_BLOCK = "Paste a reply with a northstar-setup block."


@pytest.mark.parametrize(("filename", "encode"), [
    ("resume.txt", str.encode), ("resume.md", str.encode), ("Resume.PDF", pdf), ("resume.docx", word)])
def test_upload_without_a_setup_block_is_not_asked_for_one(member, db_session, filename, encode):
    """A résumé or a LinkedIn PDF was never meant to hold a setup block, and with the setup assistant off nothing
    can read it. The answer says so and gives two things that work."""
    response = member.post(ROOT, files={"file": (filename, encode(RESUME))}, data={"scope": "section:account.person"})
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == {"code": "no_structured_reply", "message": NO_READER}
    assert "Rowan" not in response.text and "brightline.example" not in response.text
    assert db_session.exec(select(SetupFill)).all() == []


def test_pasted_text_keeps_the_request_for_a_setup_block(member, db_session):
    response = member.post(ROOT, data={"text": RESUME, "scope": "section:account.person"})
    assert response.status_code == 422
    assert response.json()["detail"] == {"code": "no_structured_reply", "message": NO_BLOCK}
    assert db_session.exec(select(SetupFill)).all() == []


@pytest.mark.parametrize(("worker", "gateway"), [(True, False), (False, True)])
def test_either_switch_off_gives_the_same_answer(member, monkeypatch, worker, gateway):
    monkeypatch.setattr(get_settings(), "setup_fill_worker_enabled", worker)
    monkeypatch.setattr(runtime_resolver, "gateway_enabled", lambda: gateway)
    upload = member.post(ROOT, files={"file": ("resume.txt", RESUME)})
    assert upload.status_code == 422 and upload.json()["detail"]["message"] == NO_READER
    assert member.post(ROOT, data={"text": RESUME}).json()["detail"]["message"] == NO_BLOCK


def test_other_refusals_of_an_upload_keep_their_own_words(member, db_session):
    # A spreadsheet with the wrong columns, a damaged file and a reply in an unknown version are not unread documents.
    for name, data in (("services.csv", b"name,price\r\nAudit,100\r\n"), ("bad.docx", b"x"),
                       ("reply.md", block({"format": "northstar-setup", "version": 2}).encode())):
        response = member.post(ROOT, files={"file": (name, data)})
        assert response.status_code == 422 and NO_READER not in response.text, name
    assert db_session.exec(select(SetupFill)).all() == []


def test_with_the_assistant_on_the_same_upload_is_read(enabled):
    response = enabled.post(ROOT, files={"file": ("resume.txt", RESUME)}, data={"scope": "section:account.person"})
    assert response.status_code == 202, response.text
    assert (response.json()["path"], response.json()["source_kind"]) == ("model", "file")
