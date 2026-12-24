"""Cover samples use unsaved edits, have one submit per request and stay private."""
# ruff: noqa: F811


import base64
import json
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from sqlmodel import Session, select

from app.core import auth, db, plan_features
from app.core.config import get_settings
from app.models import Proposal, VisualSample
from app.services.visuals import comfy, prompts, samples, service, worker
from tests.settings_fixtures import CLIENT_ORG, GLOBEX, bound_key, http, person, signed_in  # noqa: F401
from tests.visual_fixtures import gradient_png

BASE = "/api/v1/settings"
URL = BASE + "/visuals/samples"
BODY = {"style_prompt": "Hand-drawn, deep purple.", "scene_direction": "A single orange highlight.",
            "scene": prompts.SAMPLE_SCENE}


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", True)
    monkeypatch.setattr(service, "credits_exhausted", lambda: False)


def submit(client, key=None, **changes):
    return client.post(URL, headers={"Idempotency-Key": str(key or uuid4())}, json={**BODY, **changes})


def test_draft_sample_is_private_ephemeral_and_does_not_save(http, monkeypatch):
    before = http.get(BASE).json()
    key = uuid4()
    response = submit(http, key)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    initial = response.json()
    path = URL + "/" + initial["id"]
    assert initial["status"] == "queued" and initial["image"] is None
    assert submit(http, key).json() == initial
    assert submit(http, key, style_prompt="changed").status_code == 409
    assert submit(http).status_code == 409
    client = Mock()
    client.submit.return_value = "job"
    client.status.side_effect = [comfy.ComfyError("temporary"), ("running", None), ("success", None)]
    client.fetch_image.return_value = gradient_png()
    monkeypatch.setattr(worker, "_comfy", lambda: client)
    at = samples.now() + timedelta(seconds=1)
    monkeypatch.setattr(samples, "now", lambda: at)
    assert samples.tick(db.engine)
    with Session(db.engine) as session:
        row = session.exec(select(VisualSample)).one()
        assert row.prompt is None and row.job_id == "job"
    for _ in range(3):
        assert not samples.tick(db.engine)
        assert http.get(path).json()["status"] == "running"
        at += samples.POLL
        assert samples.tick(db.engine)
    client.submit.assert_called_once()
    assert client.submit.call_args.kwargs["sample"] is True
    assert all(part in client.submit.call_args.args[0] for part in BODY.values())
    result = http.get(path)
    assert result.headers["Cache-Control"] == "private, no-store"
    assert result.json()["status"] == "ready"
    prefix, data = result.json()["image"].split(",")
    assert prefix == "data:image/jpeg;base64"
    with Image.open(BytesIO(base64.b64decode(data))) as image:
        assert image.size == (768, 256) and image.format == "JPEG"
    assert submit(http, key).json() == result.json()
    assert http.get(BASE).json() == before
    with Session(db.engine) as session:
        assert session.exec(select(Proposal)).first() is None
    samples.expire(db.engine, at + samples.RETENTION)
    expired = submit(http, key).json()
    assert expired["image"] is None and expired["error"] == samples.EXPIRED
    assert not samples.tick(db.engine)
    samples.expire(db.engine, at + samples.KEY_RETENTION)
    assert http.get(path).status_code == 404


def test_owner_workspace_and_membership(signed_in, monkeypatch):
    owner = signed_in(person("owner"))
    assert submit(owner).status_code == 403  # unresolved membership
    monkeypatch.setattr(auth, "resolve_membership", lambda session, organization_id, person_id:
                        SimpleNamespace(id=person_id, role="owner"))
    response = submit(owner)
    assert response.status_code == 200, response.text
    path = URL + "/" + response.json()["id"]
    assert owner.get(path).status_code == 200
    for other in (signed_in(person("owner")), signed_in(person("owner", GLOBEX))):
        assert other.get(path).status_code == 404
        assert submit(other).status_code == 200
    key = signed_in(bound_key("owner"), membership_role="owner")
    assert submit(key).status_code == key.get(path).status_code == 403


def test_plan_roles_and_input_checks(signed_in, monkeypatch):
    assert submit(signed_in(person("member"))).status_code == 403
    monkeypatch.setattr(auth, "resolve_membership", lambda session, organization_id, person_id:
                        SimpleNamespace(id=person_id, role="owner"))
    owner = signed_in(person("owner"))
    assert owner.post(URL, json=BODY).status_code == 422
    for changes in ({"style_prompt": " "}, {"scene_direction": "x" * 1001}, {"scene": "abc"},
                    {"scene": BODY["scene"] + " 123"}, {"model": "custom"}):
        assert submit(owner, **changes).status_code == 422
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", False)
    assert submit(owner).status_code == 503
    denial = plan_features.FeatureNotInPlan(plan_features.COVERS, "rep", "Sales Rep")
    monkeypatch.setattr(plan_features, "_refusal", lambda org, feature: denial)
    assert submit(owner).status_code == denial.status_code
    with Session(db.engine) as session:
        assert not session.exec(select(VisualSample)).all()


def test_a_scene_may_not_name_the_workspace_whose_name_the_cover_prints(signed_in, monkeypatch):
    from app.services import company_profile

    monkeypatch.setattr(company_profile, "workspace_name", {CLIENT_ORG: "Northwind Security"}.get)
    monkeypatch.setattr(auth, "resolve_membership", lambda session, organization_id, person_id:
                        SimpleNamespace(id=person_id, role="owner"))
    owner = signed_in(person("owner", CLIENT_ORG))
    scene = BODY["scene"]
    assert submit(owner, scene=scene + " Northwind Security stands behind it.").status_code == 422
    assert submit(owner, scene=scene + " A proposal team stands behind it.").status_code == 200


def test_abandoned_submit_is_never_requeued(http):
    key = uuid4()
    assert submit(http, key).status_code == 200
    at = samples.now()
    assert samples.claim(db.engine, at)
    assert not samples.claim(db.engine, at + timedelta(minutes=3))
    samples.expire(db.engine, at + samples.TIMEOUT)
    assert submit(http, key).json()["error"] == samples.TIMEOUT_MESSAGE
    assert submit(http).status_code == 200


def test_uncertain_submit_warns_and_does_not_leak_or_retry(http, monkeypatch):
    key = uuid4()
    assert submit(http, key).status_code == 200
    client = Mock()
    client.submit.side_effect = comfy.ComfySubmitFailed("secret")
    monkeypatch.setattr(worker, "_comfy", lambda: client)
    assert samples.tick(db.engine)
    result = submit(http, key)
    assert "secret" not in result.text and result.json()["error"] == samples.UNCERTAIN
    assert not samples.tick(db.engine)
    client.submit.assert_called_once()


def test_sample_reduces_actual_cloud_latent_dimensions_and_keeps_print_graph_intact():
    jobs = []

    def handle(request):
        jobs.append(json.loads(request.content))
        assert request.headers["X-API-Key"] == "fake-key" and b"fake-key" not in request.content
        return httpx.Response(200, json={"prompt_id": "job"})

    client = comfy.ComfyClient("https://cloud.comfy.org", "fake-key", transport=httpx.MockTransport(handle))
    for small in (True, False):
        client.submit("Draft", model="qwen_image_2.1_bf16.safetensors", seed=123,
                      aspect_ratio="21:9", resolution="2K", sample=small)
    client.close()
    for job, (width, height) in zip(jobs, [(896, 384), (2048, 880)], strict=True):
        assert job["prompt"]["6"]["inputs"] == {"width": width, "height": height, "batch_size": 1}
    assert jobs[0]["prompt"]["7"] == jobs[1]["prompt"]["7"]


def test_samples_do_not_use_agent_profiles_and_expire_even_when_disabled(http, monkeypatch):
    from app.services import hermes_client

    monkeypatch.setattr(hermes_client, "require_attested", lambda *a: pytest.fail("no agents run"))
    key = uuid4()
    path = URL + "/" + submit(http, key).json()["id"]
    with Session(db.engine) as session:
        row = session.exec(select(VisualSample)).one()
        row.created_at = samples.now() - samples.RETENTION
        row.status, row.image = "ready", b"expired"
        session.add(row)
        session.commit()
    monkeypatch.setattr(get_settings(), "visuals_worker_enabled", False)
    assert http.get(path).json()["image"] is None
    assert submit(http, key).json()["error"] == samples.EXPIRED
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    monkeypatch.setattr(samples, "tick", lambda e: pytest.fail("disabled"))
    samples.run_samples(db.engine, stop, False)
    with Session(db.engine) as session:
        assert session.exec(select(VisualSample)).one().image is None
