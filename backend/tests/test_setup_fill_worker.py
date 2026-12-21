# ruff: noqa: F811 -- pytest fixtures
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlmodel import select

from app.core import auth
from app.core.config import get_settings
from app.models import SetupFill
from app.services import hermes_client, llm_ledger, runtime_resolver
from app.services.setup_fill import jobs, worker
from tests.settings_fixtures import CLIENT_ORG, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import ROOT, block, member  # noqa: F401
from tests.test_setup_fill_extractor import quote


@pytest.fixture
def enabled(member, monkeypatch):
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: SimpleNamespace(key="founder"))
    monkeypatch.setattr(get_settings(), "setup_fill_worker_enabled", True)
    monkeypatch.setattr(runtime_resolver, "gateway_enabled", lambda: True)
    monkeypatch.setattr(runtime_resolver, "wait_until_running", lambda org, mid, wait: None)
    monkeypatch.setattr(hermes_client, "require_attested", lambda profile, role: None)
    monkeypatch.setattr(hermes_client, "check_message_sizes", lambda messages: None)
    return member


def submit(client, text="Brightline Field Services LLC", scope="business"):
    result = client.post(ROOT, data={"text": text, "scope": scope})
    assert result.status_code == 202, result.text
    body = result.json()
    assert body["status"] == "queued" and body["path"] == "model"
    return body["id"]


def test_model_worker_and_binding(enabled, db_session, monkeypatch):
    calls = []

    def extract(profile, system, user, model, **kwargs):
        calls.append((profile, llm_ledger.current().caller, runtime_resolver.current_binding(), kwargs))
        return model.model_validate({"legal_name": quote(user, user), "footer": quote("Unknown", "")})

    monkeypatch.setattr(hermes_client, "chat_json", extract)
    fill = submit(enabled)
    row = db_session.get(SetupFill, UUID(fill))
    assert row.source_text
    assert worker.tick(db_session.bind)
    db_session.refresh(row)
    assert row.source_text is None and row.status == "completed"
    assert calls[0][:2] == ("setup-extractor", "setup.extract")
    assert calls[0][2].membership_id == row.membership_id
    assert calls[0][3] == {"timeout": 600, "retries": 1}
    fields = enabled.get(f"{ROOT}/{fill}").json()["sections"][0]["fields"]
    legal, footer = fields
    assert legal["default_accept"] and legal["evidence"] == legal["proposed"]
    assert not footer["default_accept"] and footer["confidence"] == "low" and "No quote" in footer["note"]


def test_failure_redacts_input(enabled, db_session, monkeypatch):
    def fail(*args, **kwargs):
        raise hermes_client.HermesError("private input")

    monkeypatch.setattr(hermes_client, "chat_json", fail)
    fill = submit(enabled, "private input")
    worker.tick(db_session.bind)
    response = enabled.get(f"{ROOT}/{fill}")
    assert response.json()["status"] == "failed" and "private input" not in response.text
    assert db_session.get(SetupFill, UUID(fill)).source_text is None


def test_wait_and_recovery(enabled, db_session, monkeypatch):
    def starting(org, mid, wait):
        assert wait is False
        raise runtime_resolver.RuntimeNotRunning("starting")

    monkeypatch.setattr(runtime_resolver, "wait_until_running", starting)
    fill = submit(enabled)
    other = submit(enabled)
    worker.tick(db_session.bind)
    row = db_session.get(SetupFill, UUID(fill))
    assert row.status == "waiting" and row.waiting_since is not None
    assert not worker.tick(db_session.bind)
    row.updated_at = row.waiting_since = datetime.now(UTC) - timedelta(minutes=13)
    db_session.commit()
    worker.tick(db_session.bind)
    db_session.refresh(row)
    assert row.status == "failed" and row.source_text is None and "did not start" in row.error
    other_row = db_session.get(SetupFill, UUID(other))
    assert other_row.status == "queued"
    for attempt in (1, 2):
        other_row.status = "running"
        db_session.commit()
        worker.recover(db_session.bind)
        db_session.refresh(other_row)
        if attempt == 1:
            assert other_row.status == "queued" and other_row.attempts == 1
        else:
            assert other_row.status == "failed" and other_row.source_text is None


def test_plan_and_workspace_limit_do_not_affect_structured_files(enabled, db_session, monkeypatch):
    from uuid import uuid4

    from app.services.setup_fill.sections import example

    monkeypatch.setattr(auth, "organization_entitlement", lambda org: SimpleNamespace(key="none"))
    response = enabled.post(ROOT, data={"text": "File text"})
    assert response.status_code == 402 and response.json()["detail"]["code"] == "plan_required"
    assert enabled.post(ROOT, data={"text": block(example("step:account"))}).status_code == 200
    monkeypatch.setattr(auth, "organization_entitlement", lambda org: SimpleNamespace(key="starter"))
    for i in range(40):
        jobs.create(db_session, person("owner", CLIENT_ORG), uuid4(), path="model" if i else "website",
                    source_kind="file", source_name="test.pdf", sha256="0"*64, chars=100, scope=["master"],
                    status="completed")
    db_session.commit()
    response = enabled.post(ROOT, data={"text": "Another member's file"})
    assert response.status_code == 429 and response.json()["detail"]["code"] == "setup_fill_limit"
    assert enabled.post(ROOT, data={"text": block(example("step:account"))}).status_code == 200
    first = db_session.exec(select(SetupFill).where(SetupFill.path == "website")).one()
    first.created_at = datetime.now(UTC) - timedelta(hours=25)
    db_session.commit()
    assert submit(enabled)


def test_streamed_groups_and_concurrency(enabled, db_session, monkeypatch):
    import threading

    lock = threading.Lock()
    barrier = threading.Barrier(3, timeout=10)
    released = threading.Event()
    snapshot = {}
    profiles = []
    active = peak = 0

    def extract(profile, system, user, model, **kwargs):
        nonlocal active, peak
        with lock:
            profiles.append(runtime_resolver.current_binding())
            start = len(profiles)
            active += 1
            peak = max(peak, active)
        try:
            if start <= 3:
                barrier.wait()
            if "business.identity" in system:
                return model.model_validate({"legal_name": quote(user, user)})
            if "services.offerings" in system:
                assert released.wait(timeout=10)
            if "facts.rules" in system:
                raise ValueError("Sensitive data")
            return model.model_validate({})
        finally:
            with lock:
                active -= 1

    publish = worker._publish
    def observe(session, row, states, warnings):
        publish(session, row, states, warnings)
        if states["business.identity"].state == "ready" and not released.is_set():
            snapshot.update(enabled.get(f"{ROOT}/{row.id}").json())
            released.set()

    monkeypatch.setattr(worker, "_publish", observe)
    monkeypatch.setattr(hermes_client, "chat_json", extract)
    fill = submit(enabled, scope="master")
    worker.tick(db_session.bind)
    sections = {s["id"]: s for s in snapshot["sections"]}
    assert snapshot["status"] == "running"
    assert sections["business.identity"]["state"] == "ready"
    assert sections["services.commercial"]["state"] == "pending"
    body = enabled.get(f"{ROOT}/{fill}").json()
    after = {s["id"]: s for s in body["sections"]}
    assert after["business.identity"] == sections["business.identity"]
    assert after["facts.rules"]["state"] == "failed" and body["warnings"]
    assert body["status"] == "completed" and "Sensitive data" not in str(body)
    assert len(profiles) == 6 and len(set(profiles)) == 1 and profiles[0].membership_id
    assert peak == 3


def test_window_merges_and_model_review_flags(enabled, db_session, monkeypatch):
    calls = {}

    def extract(profile, system, user, model, **kwargs):
        assert len(user) == 40000
        calls[system] = count = calls.get(system, 0) + 1
        data = {}
        if "business.identity" in system:
            data = {"legal_name": quote(f"Company {count}", "xxx", "high" if count == 3 else "medium")}
        if "services.offerings" in system:
            data = {"offerings": [quote({"name": "Managed IT", "default_billing_rate": 150}, "xxx")],
                    "commercial": {"default_billing_rate": quote(150, "xxx")}}
        if "facts.rules" in system:
            data = {"rules": [quote("Use lower case", "xxx")], "facts": [quote("Fact", "missing")]}
        if "experience.past_performance" in system:
            base = {"client_type": "Retail", "summary": "Project", "outcomes": [quote("Result", "")]}
            data = {"past_performance": [quote({**base, "title": "Case study"}, "xxx"),
                    quote({**base, "title": "Other", "may_name_client": True, "outcomes": [quote("Saved", "xxx")]}, "xxx")]}
        return model.model_validate(data)

    monkeypatch.setattr(hermes_client, "chat_json", extract)
    fill = submit(enabled, text="x" * 170000, scope="master")
    worker.tick(db_session.bind)
    body = enabled.get(f"{ROOT}/{fill}").json()
    assert body["status"] == "completed" and len(calls) == 6 and all(n == 4 for n in calls.values())
    assert len(body["warnings"]) == 1 and "160,000" in body["warnings"][0]
    values = {f["path"]: f for s in body["sections"] for f in s["fields"]}
    assert values.pop("business.identity.legal_name")["proposed"] == "Company 3"
    assert values["experience.past_performance[0]"]["confidence"] == "low"
    assert values["experience.past_performance[1]"]["preview"]["outcomes"][0]["evidence"] == "xxx"
    assert values["facts.facts[0]"]["confidence"] == "low"
    assert "services.offerings[0]" in values and "services.offerings[1]" not in values
    assert all(not item["default_accept"] for item in values.values())


def test_no_model_without_gateway_or_on_malformed_reply(enabled, db_session, monkeypatch):
    response = enabled.post(ROOT, data={"text": block({"format": "northstar-setup", "version": 2})})
    assert response.status_code == 422
    monkeypatch.setattr(runtime_resolver, "gateway_enabled", lambda: False)
    assert enabled.post(ROOT, data={"text": "private text"}).status_code == 422
    assert not db_session.exec(select(SetupFill)).all()


def test_account_resume_waits_then_completes_on_next_retry(enabled, db_session, monkeypatch):
    from app.services.setup_fill.sections import example

    events = []
    def startup(org, mid, wait):
        events.append(mid)
        if len(events) == 1:
            raise runtime_resolver.RuntimeUnbound()

    account = example("step:account")["account"]["person"]
    def extract(profile, system, user, model, **kwargs):
        assert "account.person" in system and "business.identity" not in system
        return model.model_validate({key: quote(value, "Rowan Pine") for key, value in account.items()})

    monkeypatch.setattr(runtime_resolver, "wait_until_running", startup)
    monkeypatch.setattr(hermes_client, "chat_json", extract)
    response = enabled.post(ROOT, data={"scope": "account"}, files={"file": ("resume.txt", b"Rowan Pine")})
    assert response.status_code == 202
    fill = response.json()["id"]
    worker.tick(db_session.bind)
    row = db_session.get(SetupFill, UUID(fill))
    assert row.status == "waiting"
    row.updated_at = datetime.now(UTC) - timedelta(seconds=16)
    db_session.commit()
    worker.tick(db_session.bind)
    result = enabled.get(f"{ROOT}/{fill}").json()
    assert result["status"] == "completed" and len(events) == 2
    fields = {f["path"]: f for f in result["sections"][0]["fields"]}
    assert fields["account.person.phones"]["proposed"] == account["phones"]
    assert fields["account.person.email"]["evidence"] == "Rowan Pine"
