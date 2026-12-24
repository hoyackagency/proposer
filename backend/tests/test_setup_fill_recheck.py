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


# ---- a no to a file holds ----

STREET = "business.identity.address_lines"
THEIRS = ("Juniper Quay Optics Ltd asks Acme for a quote. Juniper Quay Optics Ltd, 14 Lantern Row, York. "
          "Juniper Quay grinds lenses for schools.")
OURS = "Acme Networks LLC, 3 Beacon Steps, Salem. Acme Networks LLC wires offices."
OTHER = "Alder Row Pharmacy Ltd, 9 Mill Lane, Leeds. Alder Row fills prescriptions."


def _firms(reader):
    firms = {THEIRS: ("Juniper Quay Optics Ltd", ["14 Lantern Row", "York"], "Juniper Quay grinds lenses for schools"),
             OURS: ("Acme Networks LLC", ["3 Beacon Steps", "Salem"], "Acme Networks LLC wires offices"),
             OTHER: ("Alder Row Pharmacy Ltd", ["9 Mill Lane", "Leeds"], "Alder Row fills prescriptions")}
    reader.answers = {
        "business": lambda text: {"legal_name": [quote(name, name) for said, (name, _, _) in firms.items() if said in text],
                                  "address_lines": [quote(lines, ", ".join(lines)) for said, (_, lines, _) in firms.items() if said in text]},
        "facts": lambda text: {"facts": [quote(fact, fact) for said, (_, _, fact) in firms.items() if said in text]}}


def _shown(found):
    """Everything that is offered or saved."""
    return str([(field["proposed"], field["options"]) for path, field in found.items() if state(found, path) != "skipped"])


@pytest.mark.parametrize("together", [False, True])  # with another firm's file, so that its name is one side of a dispute
def test_a_refused_file_gives_nothing_when_it_is_read_again(reader, db_session, together):
    _firms(reader)
    files = [("request.txt", THEIRS), *([("alder.txt", OTHER)] if together else [])]
    body, _ = read(reader, db_session, *files)
    assert "Juniper" not in _shown(skip(reader, body, "source:1"))
    again, found = read(reader, db_session, ("request-copy.txt", THEIRS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found)
    source = next(one for one in again["sources"] if one["name"] == "request-copy.txt")
    assert source["ours"] is False and source["message"] == batch.REFUSED
    third, found = read(reader, db_session, ("ours.txt", OURS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found) and "3 Beacon Steps" in _shown(found)
    if not together:  # the person changes their mind
        source = next(one["id"] for one in third["sources"] if one["name"] == "request-copy.txt")
        accept(reader.client, third, f"source:{source}")
        found = save(reader.client, third)
        assert "Juniper Quay grinds" in _shown(found) and "3 Beacon Steps" in _shown(found)  # our own address stays the answer
        body = reader.client.get(f"{ROOT}/{third['id']}").json()
        assert next(one for one in body["sources"] if one["id"] == source)["message"] is None


def test_a_refused_file_read_with_our_own_is_no_side_of_a_question(reader, db_session):
    _firms(reader)
    body, _ = read(reader, db_session, ("request.txt", THEIRS))
    skip(reader, body, "source:1")
    body, found = read(reader, db_session, ("request.txt", THEIRS), ("ours.txt", OURS))
    assert "Juniper" not in _shown(found) and "Lantern" not in _shown(found)
    assert found[LEGAL]["proposed"] == "Acme Networks LLC" and not found[LEGAL]["options"]
    assert not any("Juniper" in fact for fact in settings(db_session).writer.facts)
