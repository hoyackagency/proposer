# ruff: noqa: F811 -- pytest fixtures
"""What the live recheck of December 24, 2026 found (17-19-RECHECK.md)."""
import pytest

from app.services import settings_store
from app.services.setup_fill import batch
from tests.settings_fixtures import CLIENT_ORG, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import LEGAL, ROOT, accept, fields, finish, reader, save, send, state  # noqa: F401
from tests.test_setup_fill_extractor import quote
from tests.test_setup_fill_worker import enabled  # noqa: F401

BUSINESS, FACT = "business.identity.prepared_by", "facts.facts[0]"


def settings(session):
    session.expire_all()
    return settings_store.get_org_settings(session, CLIENT_ORG)


def read(reader, session, *files, texts=()):
    body = finish(reader.client, session, send(reader.client, *((name, text.encode()) for name, text in files), texts=texts))
    return body, save(reader.client, body)


def skip(reader, body, *paths):
    result = reader.client.post(f"{ROOT}/{body['id']}/skip", json={"paths": list(paths)})
    assert result.status_code == 200, result.text
    return fields(result.json())


# ---- a person is not the business ----

@pytest.mark.parametrize("text, name, signer", [
    ("Proposals are signed by Dana Whitlock.", "Dana Whitlock", None),
    ("Proposals are signed by Dana Whitlock, Director.", "Dana Whitlock", "Dana Whitlock"),
    ("Signed by: Priya Holloway, Owner", "Priya Holloway, Owner", None),
    ("Lena Marsh is our owner and signs every proposal.", "Lena Marsh", None),
    ("Morgan R. Reyes will send you the papers.", "Morgan Reyes", "Morgan R. Reyes")])
@pytest.mark.parametrize("as_file", [False, True])
def test_a_person_who_signs_is_never_offered_as_the_business(reader, db_session, text, name, signer, as_file):
    text = f"We repair tills. {text} {name}"
    reader.answers = {"business": {"prepared_by": [quote(name, name)], "legal_name": [quote(name, name)]},
                      "account": {"full_name": [quote(signer, signer)]} if signer else {},
                      "facts": {"facts": [quote("We repair tills", "We repair tills")]}}
    body, found = read(reader, db_session, *([("about.txt", text)] if as_file else []), texts=[] if as_file else [text])
    assert not {BUSINESS, LEGAL} & set(found) and all(name not in about["business"] for about in _about(db_session, body))
    if as_file:
        accept(reader.client, body, "source:1")
    identity = settings(db_session).identity
    assert name not in (identity.prepared_by, identity.legal_name)


def _about(session, body):
    from tests.test_setup_fill_batch import stored
    return stored(session, body).result_json["about"].values()


@pytest.mark.parametrize("text, name", [
    ("Dana Whitlock Consulting repairs tills. Signed by Dana Whitlock, Owner.", "Dana Whitlock Consulting"),
    ("Dana Whitlock LLC repairs tills. Signed by Dana Whitlock, Owner.", "Dana Whitlock LLC"),
    ("I am a sole trader and my business is called Dana Whitlock. Signed by Dana Whitlock.", "Dana Whitlock"),
    ("Business name: Dana Whitlock. Signed by Dana Whitlock, Owner.", "Dana Whitlock"),
    ("Dana Whitlock is a sole trader in Leeds. Signed by Dana Whitlock.", "Dana Whitlock")])
def test_a_firm_named_after_its_owner_keeps_its_name(reader, db_session, text, name):
    reader.answers = {"business": {"legal_name": [quote(name, name)]}, "account": {"full_name": [quote("Dana Whitlock", "Dana Whitlock")]}}
    _, found = read(reader, db_session, texts=[text])
    assert found[LEGAL]["proposed"] == name


def test_a_name_left_after_a_no_is_shown_before_it_is_saved(reader, db_session):
    one, two = "Copper Finch Ltd works in Leeds.", "Velvet Heron Ltd works in York."
    reader.answers = {"business": lambda text: {"legal_name": [quote(name, name) for name in ("Copper Finch Ltd", "Velvet Heron Ltd") if name in text]}}
    body, found = read(reader, db_session, ("one.txt", one), ("two.txt", two))
    accept(reader.client, body, "source:1")
    found = skip(reader, body, "source:2")
    assert (state(found, LEGAL), found[LEGAL]["proposed"]) == ("unsure", "Copper Finch Ltd")
    assert settings(db_session).identity.legal_name != "Copper Finch Ltd"
