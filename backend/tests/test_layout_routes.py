"""POST /proposals/{id}/layout/prepare queues the layout_editor run (202) and GET /proposals/{id}/layout reads its
status; 409 while the one-time review or an owner-answer pass is in progress (service.review_in_progress)."""

# ruff: noqa: F811 — pytest injects imported fixtures into test arguments

from uuid import uuid4

from sqlmodel import Session

from app.models.adversarial import ReviewDispatch
from app.services import proposal_writer_service as pws
from app.services.layout import editor
from tests.test_adversarial import env, launch, reset  # noqa: F401
from tests.test_review_answers import http  # the shared TestClient helper (P46)


def test_prepare_409_while_panel_running(env):
    engine, pid = env
    with Session(engine) as s:
        # The fixture's fresh draft still has its automatic dispatch queued, which already counts as in progress; settle
        # it so the first prepare goes through, then start a panel to make the review active again.
        dispatch = s.get(ReviewDispatch, pws._latest_writer_run(s, pid).id)
        dispatch.status = "disabled"
        s.add(dispatch)
        s.commit()
    with http(engine) as client:
        queued = client.post(f"/api/v1/proposals/{pid}/layout/prepare")
        assert queued.status_code == 202 and queued.json()["state"] == "running" and queued.json()["run_id"]
        status = client.get(f"/api/v1/proposals/{pid}/layout")
        assert status.status_code == 200 and status.json()["state"] == "running"
        assert status.json()["run_id"] == queued.json()["run_id"]
        assert set(status.json()) == {"state", "run_id", "prepared_at", "counts", "declined", "error"}
        launch(env)  # a queued panel on the latest draft: the review is in progress
        busy = client.post(f"/api/v1/proposals/{pid}/layout/prepare")
        assert busy.status_code == 409 and busy.json()["detail"] == editor.LAYOUT_BUSY
        assert client.post(f"/api/v1/proposals/{uuid4()}/layout/prepare").status_code == 404
        assert client.get(f"/api/v1/proposals/{uuid4()}/layout").status_code == 404
