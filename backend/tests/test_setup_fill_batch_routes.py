# ruff: noqa: F811 -- pytest fixtures
"""How the batch routes hand over to batch.py and decide.py. What those do has its own tests."""
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from app.models import SetupFill
from app.schemas.setup_fill import ApplyResult
from app.services.setup_fill import batch, decide, jobs
from fastapi import HTTPException
from tests.settings_fixtures import CLIENT_ORG, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import ROOT, member  # noqa: F401


def row(path="batch", status="completed"):
    now = datetime.now(UTC)
    return SetupFill(id=uuid4(), organization_id=CLIENT_ORG, membership_id=uuid4(), status=status, path=path,
                     source_kind="paste", source_sha256="0" * 64, source_chars=1, scope=["master"], warnings=[],
                     result_json={"sections": []}, created_at=now, updated_at=now)


def test_schema_reports_the_batch_limits(member):
    body = member.get("/api/v1/setup/schema").json()
    assert body["batch_enabled"] is batch.ENABLED and body["reader_enabled"] is False
    assert (body["batch_max_items"], body["batch_max_urls"]) == (10, 3)
    assert (body["batch_max_bytes"], body["batch_max_chars"]) == (25 * 1024 * 1024, 240_000)


@pytest.mark.parametrize(("status", "code"), [("queued", 202), ("completed", 200)])
def test_start_passes_every_source_in_order(member, db_session, monkeypatch, status, code):
    seen = {}

    def start(session, principal, membership_id, *, files, texts, urls, scope, fill_in, chat):
        seen.update(files=[file.filename for file in files], texts=texts, urls=urls, scope=scope, fill_in=fill_in)
        made = row(status=status)
        made.membership_id = membership_id
        session.add(made)
        return made

    monkeypatch.setattr(batch, "start", start)
    response = member.post(ROOT + "/batch", data={"texts": ["one", "two"], "urls": ["example.com"], "scope": ["master"], "fill_in": "true"},
                           files=[("files", ("a.txt", b"a")), ("files", ("b.txt", b"b"))])
    assert response.status_code == code, response.text
    assert seen == {"files": ["a.txt", "b.txt"], "texts": ["one", "two"], "urls": ["example.com"], "scope": ["master"], "fill_in": True}
    assert response.json()["path"] == "batch" and response.json()["sources"] == []
    assert db_session.get(SetupFill, UUID(response.json()["id"])) is not None


def test_latest_is_not_taken_for_an_id(member, monkeypatch):
    monkeypatch.setattr(batch, "latest", lambda session: None)
    assert member.get(ROOT + "/latest").status_code == 404
    found = row()
    monkeypatch.setattr(batch, "latest", lambda session: found)
    assert member.get(ROOT + "/latest").json()["id"] == str(found.id)


def test_decisions_reach_decide_and_only_for_a_batch(member, monkeypatch):
    fill = row()
    calls = []
    monkeypatch.setattr(jobs, "get", lambda session, fill_id: fill)
    monkeypatch.setattr(decide, "save_stated", lambda session, fill, principal, own=False: calls.append("save") or fill)
    monkeypatch.setattr(decide, "skip", lambda session, fill, paths, everything, principal, later=False:
                        calls.append((paths, everything)) or fill)
    monkeypatch.setattr(decide, "undo", lambda session, fill, paths, principal, everything=False, own=False:
                        (fill, [{"path": "all" if everything else paths[0], "message": "This was changed since. Edit it in Settings."}]))
    monkeypatch.setattr(decide, "accept", lambda session, fill, paths, edits, principal, quotes=None, own=False:
                        calls.append((paths, edits)) or ApplyResult())
    url = f"{ROOT}/{fill.id}"
    assert member.post(url + "/save-stated").json()["id"] == str(fill.id)
    assert member.post(url + "/skip", json={"all": True}).status_code == 200
    assert member.post(url + "/skip", json={}).status_code == 422
    undone = member.post(url + "/undo", json={"paths": ["a"]}).json()
    assert undone["fill"]["id"] == str(fill.id) and undone["refused"][0]["path"] == "a"
    assert member.post(url + "/undo", json={"all": True}).json()["refused"][0]["path"] == "all"
    assert member.post(url + "/undo", json={}).status_code == 422
    assert member.post(url + "/apply", json={"accept": ["source:2"]}).status_code == 200
    assert calls == ["save", ([], True), (["source:2"], {})]
    fill.path = "model"
    for action, body in (("save-stated", None), ("skip", {"all": True}), ("undo", {"paths": ["a"]})):
        assert member.post(f"{url}/{action}", json=body).status_code == 409


def test_members_are_refused(signed_in, monkeypatch):
    def reached(*args, **kwargs):
        raise HTTPException(500, "reached")

    for module, name in ((batch, "start"), (batch, "latest"), (jobs, "get")):
        monkeypatch.setattr(module, name, reached)
    client = signed_in(person("member", CLIENT_ORG))
    url = f"{ROOT}/{uuid4()}"
    answers = [client.get(ROOT + "/latest"), client.post(ROOT + "/batch", data={"texts": ["one"]}),
               client.post(url + "/save-stated"), client.post(url + "/skip", json={"all": True}),
               client.post(url + "/undo", json={"paths": ["a"]})]
    assert [answer.status_code for answer in answers] == [403] * 5
