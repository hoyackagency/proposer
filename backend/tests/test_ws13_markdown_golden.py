"""WS13 Task 2: the Markdown the exporters build stays byte-identical while the PDF/DOCX renderers are restyled.

`fixtures/ws13_golden.json` holds, per fixture, the sha256 of `document_service._render_markdown` (what the review packet
hashes) and of the Markdown export file, recorded on the code before any WS13 renderer change with the clock pinned to
2026-01-01. To record again deliberately (Task 9 recalibrates the renderer's capacity; the Markdown must still not move,
so a re-record is only legitimate when a Markdown change is intended and reviewed):

    WS13_GOLDEN_RECORD=1 python -m pytest tests/test_ws13_markdown_golden.py

Record mode writes the JSON instead of asserting. The WS10 pipeline fixture needs the Hermes gateway and is not covered.
"""

import hashlib
import inspect
import json
import os
from datetime import datetime
from pathlib import Path

import pytest
from sqlmodel import select

import app.services.document_service as docs
from app.models import AgentRun, Client, PricingModel, QARecord
from app.services import commercial, engagement_binding
from app.services.engine_pricing import bind_standard
from tests.defaults_snapshot_modes import MODES, apply_mode
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import STANDARD, standard_bound  # noqa: F401
from tests.test_engine_pricing_gov import generate, seed, session  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_glance_documents import RATIONALE, rationale_bound  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401
from tests.visual_fixtures import place_all, visual_db  # noqa: F401

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "ws13_golden.json"
RECORD = os.environ.get("WS13_GOLDEN_RECORD") == "1"
GOLDEN = json.loads(GOLDEN_PATH.read_text()) if GOLDEN_PATH.exists() else {}
PINNED = datetime(2026, 1, 1)


def _standard_model(request):
    s, proposal, _tmp = request.getfixturevalue("standard_bound")
    return s, proposal


def _engine(request):
    s, proposal, _run, _tmp = request.getfixturevalue("offered")
    return s, proposal


def _glance_no_terms(request):
    """The glance fixture with no payment terms (two charts, no schedule table)."""
    from app.services.proposal_writer_service import _render_pricing_model_markdown

    s, proposal = _standard_model(request)
    pricing = _render_pricing_model_markdown(STANDARD.pricing_model, "We bill as we go.")
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                   output_json=STANDARD.model_copy(update={"pricing": pricing}).model_dump_json()))
    proposal.payment_terms_json = None
    s.add(proposal); s.commit(); s.refresh(proposal)
    return s, proposal


def _glance_no_charts(request):
    s, proposal = _standard_model(request)
    proposal.include_charts = False
    s.add(proposal); s.commit(); s.refresh(proposal)
    return s, proposal


def _glance_rationale(request):
    s, proposal, _tmp, _draft = request.getfixturevalue("rationale_bound")
    return s, proposal


def _glance_trimmed(request):
    """A long scope and deferred-item list, so the glance ladder trims below its first level."""
    s, proposal = _standard_model(request)
    model = STANDARD.pricing_model.model_copy(update={"deferred_items": [f"Deferred item {i}: " + "detail " * 12 for i in range(12)]})
    draft = STANDARD.model_copy(update={
        "pricing_model": model,
        "scope_limitations": [f"Exclusion {i}: " + "words " * 14 for i in range(14)],
    })
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                   output_json=draft.model_dump_json()))
    s.commit()
    return s, proposal


def _glance_mid_ladder(request):
    """No chart on the page and a longer scope, so the ladder stops part-way down rather than at the top or the bottom."""
    s, proposal = _glance_no_charts(request)
    model = STANDARD.pricing_model.model_copy(update={"deferred_items": [f"Deferred item {i}: " + "detail " * 12 for i in range(6)]})
    draft = STANDARD.model_copy(update={
        "pricing_model": model,
        "scope_limitations": [f"Exclusion {i}: " + "words " * 14 for i in range(8)],
    })
    s.add(AgentRun(proposal_id=proposal.id, agent_name="proposal_writer", input_json=json.dumps({"source": "import"}),
                   output_json=draft.model_dump_json()))
    s.commit()
    return s, proposal


def _visuals_placed(request):
    """Cover-only placement over a pinned MSA template (msa_template_service reads <repo>/docs, gitignored on the
    host and absent from the gate image, so the hash was environment-specific before)."""
    import app.services.msa_template_service as msa

    tmp_path, monkeypatch = request.getfixturevalue("tmp_path"), request.getfixturevalue("monkeypatch")
    monkeypatch.setattr(msa, "DOCS_DIR", tmp_path)
    (tmp_path / "MSA-2026.md").write_text(TEMPLATE, encoding="utf-8")
    db = request.getfixturevalue("visual_db")
    place_all(db.session, db.proposal)
    db.session.refresh(db.proposal)
    return db.session, db.proposal


def _upwork_safe(request):
    """Standard fixture exported without contact details or placeholders."""
    s, proposal = _standard_model(request)
    proposal.upwork_safe = True
    s.add(proposal); s.commit(); s.refresh(proposal)
    return s, proposal


FIXTURES = {
    "upwork_safe": _upwork_safe,
    "standard_model": _standard_model,
    "engine_offered": _engine,
    "glance_no_terms": _glance_no_terms,
    "glance_no_charts": _glance_no_charts,
    "glance_mid_ladder": _glance_mid_ladder,
    "glance_rationale": _glance_rationale,
    "glance_trimmed": _glance_trimmed,
    "visuals_placed": _visuals_placed,
}


class _PinnedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return PINNED


def _fixture(request, name, monkeypatch, tmp_path):
    """The (session, proposal) of the named fixture, with the clock and the logo location pinned.

    The Markdown names the logo by its path relative to the output directory, so both move to fixed places under
    tmp_path; otherwise the hash would follow the checkout's and the test run's directories.
    """
    request.getfixturevalue("fake_render")
    pair = FIXTURES[name](request)
    monkeypatch.setattr(docs, "datetime", _PinnedDatetime)
    monkeypatch.setattr(commercial, "datetime", _PinnedDatetime)  # workspace_now: the day a file says it was prepared
    logo = tmp_path / "pinned-assets" / "logo-light.png"
    logo.parent.mkdir()
    logo.write_bytes(b"logo")
    monkeypatch.setattr(docs, "LOGO_PATH", logo)
    return pair


def _bound_draft(session, proposal):
    draft = bind_standard(session, proposal, docs.latest_proposal_draft(session, proposal.id), charts=True)
    return engagement_binding.bind(session, proposal, draft, charts=True)


def _sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def _record_or_assert(name: str, key: str, actual: str) -> None:
    if RECORD:
        data = json.loads(GOLDEN_PATH.read_text()) if GOLDEN_PATH.exists() else {}
        data.setdefault(name, {})[key] = actual
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        return
    assert GOLDEN[name][key] == actual


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_render_markdown_is_byte_identical(name, mode, request, monkeypatch, tmp_path):
    session, proposal = _fixture(request, name, monkeypatch, tmp_path)
    apply_mode(session, proposal, mode, monkeypatch)
    client = session.get(Client, proposal.client_id)
    qa = session.exec(select(QARecord).where(QARecord.proposal_id == proposal.id)).all()
    pricing = session.exec(select(PricingModel).where(PricingModel.proposal_id == proposal.id)).first()
    draft = _bound_draft(session, proposal)
    md = docs._render_markdown(proposal, client, qa, pricing, draft, tmp_path / "render", prepared_at=PINNED, glance_always=True)
    _record_or_assert(name, "render_markdown", _sha(md))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_markdown_export_is_byte_identical(name, mode, request, monkeypatch, tmp_path):
    session, proposal = _fixture(request, name, monkeypatch, tmp_path)
    apply_mode(session, proposal, mode, monkeypatch)
    out = tmp_path / "export"
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=out, persist=False)
    _record_or_assert(name, "markdown_export", _sha((out / record.storage_key).read_bytes()))


def test_golden_file_covers_every_fixture():
    if RECORD:
        pytest.skip("recording")
    assert sorted(GOLDEN) == sorted(FIXTURES)
    assert all(set(v) == {"render_markdown", "markdown_export"} for v in GOLDEN.values())


WS13_VISUALS_PLACED = {"render_markdown": "0b31fc0cd25c125dce0afb238ff7dd1a2742db89d42ceec863b21e1009689716",
                       "markdown_export": "8c08e34d763b909af218bc6a8b321d043307f04d76f6816be905e514cc10353b"}


def test_markdown_golden_visuals_placed_rerecorded(request, monkeypatch, tmp_path):
    """Deliberate re-record (cover-only art, 2026-10-26): the WS13 hashes carried banner and concept markers and the
    unpinned MSA template; the fixture now places the cover only over a pinned template."""
    if RECORD:
        pytest.skip("recording")
    assert GOLDEN["visuals_placed"] != WS13_VISUALS_PLACED
    session, proposal = _fixture(request, "visuals_placed", monkeypatch, tmp_path)
    record = docs.generate_markdown(session, proposal.id, force=True, output_dir=tmp_path / "export", persist=False)
    text = (tmp_path / "export" / record.storage_key).read_text(encoding="utf-8")
    assert "*Concept:" not in text and "visual:" not in text and "# **Master Services Agreement**" in text


def test_glance_trim_does_not_import_document_service_capacity():
    import app.services.engagement as eng

    assert eng.GLANCE_TRIM_CAPACITY == 3300
    src = inspect.getsource(eng.glance_units) + inspect.getsource(eng._fits)
    assert "document_service" not in src
