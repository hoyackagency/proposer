"""WS5 tables, the include_visuals switch and its exclusion from review binding and writer context."""

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from app.models import Client
from app.models.visual import ProposalVisualCandidate, ProposalVisualRequest, ProposalVisualSlot
from tests.visual_fixtures import visual_api, visual_db  # noqa: F401


def test_visual_tables_are_created(visual_db) -> None:
    names = set(inspect(visual_db.engine).get_table_names())
    assert {"proposal_visual_slot", "proposal_visual_candidate", "proposal_visual_request"} <= names


def test_one_slot_row_per_proposal_and_slot(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    s.add(ProposalVisualSlot(proposal_id=p.id, slot="cover"))
    s.commit()
    s.add(ProposalVisualSlot(proposal_id=p.id, slot="cover"))
    with pytest.raises(IntegrityError):
        s.commit()
    s.rollback()


def test_request_slots_and_candidate_defaults(visual_db) -> None:
    s, p = visual_db.session, visual_db.proposal
    request = ProposalVisualRequest(proposal_id=p.id, slots_json='["cover", "concept_1"]')
    candidate = ProposalVisualCandidate(proposal_id=p.id, slot="cover", scene="s", prompt="p", model="m",
                                        resolution="2K", aspect_ratio="21:9", seed=7)
    s.add(request)
    s.add(candidate)
    s.commit()
    assert request.slots == ["cover", "concept_1"] and request.status == "queued" and request.attempts == 0
    assert candidate.status == "queued" and candidate.comfy_prompt_id is None and candidate.attempts == 0


def test_include_visuals_defaults_true_and_is_patchable(visual_api) -> None:
    url = f"/api/v1/proposals/{visual_api.proposal.id}"
    assert visual_api.http.get(url).json()["include_visuals"] is True
    assert visual_api.http.patch(url, json={"include_visuals": False}).json()["include_visuals"] is False


@pytest.mark.parametrize("field", ["include_visuals", "include_charts", "include_glance"])
def test_a_null_switch_is_a_422_not_a_server_error(visual_api, field) -> None:
    """Final review: the column is NOT NULL, so a null used to reach the database and come back as a 500."""
    url = f"/api/v1/proposals/{visual_api.proposal.id}"
    response = visual_api.http.patch(url, json={field: None})
    assert response.status_code == 422 and response.json()["detail"] == f"{field} cannot be null"
    assert visual_api.http.get(url).json()[field] is True  # untouched
    assert visual_api.http.patch(url, json={field: False}).json()[field] is False  # a real value still saves


def test_include_visuals_stays_out_of_review_binding_and_writer_context(visual_db, monkeypatch) -> None:
    from app.schemas.proposal_writer import ProposalWriterRequest
    from app.services import proposal_writer_service as pws
    from app.services.adversarial.packet import proposal_binding

    # Pin the agent settings so the context does not depend on stored config.
    monkeypatch.setattr(pws, "_active_agent_settings", lambda _session, _key, _organization=None: {})
    p = visual_db.proposal
    # Seeding commits after its refresh, which expires p, and a dump of an expired row is empty: reload it so the
    # absence checks below can fail.
    visual_db.session.refresh(p)
    assert "include_visuals" in p.model_dump(mode="json")
    assert "include_visuals" not in proposal_binding(p)
    context = pws._proposal_context(
        p, visual_db.session.get(Client, p.client_id), [], None, ProposalWriterRequest(), session=visual_db.session
    )
    assert "include_visuals" not in context


def test_comfy_and_worker_settings_have_safe_defaults() -> None:
    from app.core.config import Settings

    settings = Settings(_env_file=None)
    assert settings.comfy_cloud_base_url == "https://cloud.comfy.org"
    assert settings.visuals_worker_enabled is True and settings.visuals_job_timeout_minutes == 90
    assert settings.visuals_art_direction_timeout_seconds == 900.0
