"""The cover judge call: content parts, verdict validation, image downscale and cap, config defaults."""

import base64
import io

import pytest
from PIL import Image

from app.services.visuals import judge
from app.services.visuals.config import DEFAULT_SETTINGS, VisualConfig
from app.services.visuals.judge import JudgeError, Verdict

CTX = {"title": "Dispatch automation", "project_name": "Dispatch", "company_name": "Acme", "industry": "Utilities",
       "executive_summary": "We automate dispatch.", "style": "editorial_illustration"}
SCENE = "A quiet highway corridor at dusk with rows of lights."


def png(size=(64, 48), noise=False) -> bytes:
    img = Image.effect_noise(size, 100).convert("RGB") if noise else Image.new("RGB", size, (10, 80, 120))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class Ask:
    def __init__(self, verdict):
        self.verdict, self.calls = verdict, []

    def __call__(self, profile, system, user, model_cls, **kw):
        self.calls.append({"profile": profile, "system": system, "user": user, "model": model_cls, **kw})
        return self.verdict


def cfg() -> VisualConfig:
    return VisualConfig()


def test_pick_verdict_parsed() -> None:
    ask = Ask(Verdict(decision="pick", index=1, reason="clean"))
    v = judge.judge(CTX, SCENE, [png(), png()], cfg(), timeout=30, ask=ask)
    assert v.decision == "pick" and v.index == 1
    call = ask.calls[0]
    assert call["profile"] == "cover-judge" and call["retries"] == 0 and call["timeout"] == 30
    assert call["model"] is Verdict


def test_reject_needs_revised_scene() -> None:
    with pytest.raises(JudgeError):
        judge.judge(CTX, SCENE, [png()], cfg(), timeout=30, ask=Ask(Verdict(decision="reject", reason="bad", revised_scene="  ")))
    v = judge.judge(CTX, SCENE, [png()], cfg(), timeout=30,
                    ask=Ask(Verdict(decision="reject", reason="bad", revised_scene="A simpler road.")))
    assert v.revised_scene == "A simpler road."


@pytest.mark.parametrize("index", [None, -1, 2])
def test_index_out_of_range_raises(index) -> None:
    with pytest.raises(JudgeError):
        judge.judge(CTX, SCENE, [png(), png()], cfg(), timeout=30, ask=Ask(Verdict(decision="pick", index=index, reason="x")))


def test_content_order_and_labels() -> None:
    parts = judge.build_content(CTX, SCENE, [png(), png(), png()])
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url"]
    text = parts[0]["text"]
    assert SCENE in text and "Acme" in text and "Dispatch automation" in text
    assert all(f"Candidate {i}" in text for i in range(3))
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_images_downscaled_and_capped(tmp_path) -> None:
    big = png((3000, 2000))
    parts = judge.build_content(CTX, SCENE, [big])
    raw = base64.b64decode(parts[1]["image_url"]["url"].split(",", 1)[1])
    assert max(Image.open(io.BytesIO(raw)).size) <= 1024
    path = tmp_path / "c.png"
    path.write_bytes(big)
    assert max(Image.open(io.BytesIO(judge.load_preview(path))).size) <= 1024

    ask = Ask(Verdict(decision="pick", index=0, reason="x"))
    huge = png((1024, 1024), noise=True)
    with pytest.raises(JudgeError, match="cover images too large"):
        judge.judge(CTX, SCENE, [huge] * 40, cfg(), timeout=30, ask=ask)
    assert ask.calls == []


def test_config_defaults() -> None:
    assert DEFAULT_SETTINGS["judge_profile"] == "cover-judge"
    assert DEFAULT_SETTINGS["cover_judge_enabled"] is True
    assert DEFAULT_SETTINGS["cover_judge_max_retries"] == 2
    assert DEFAULT_SETTINGS["cover_judge_auto_retry"] is False
    assert VisualConfig().model_dump() == DEFAULT_SETTINGS


def test_proposal_context_reads_client_draft_and_style(monkeypatch) -> None:
    from types import SimpleNamespace

    from app.services.visuals import service

    class FakeSession:
        def get(self, model, pk):
            return SimpleNamespace(company_name="Acme", industry="Utilities")

    monkeypatch.setattr(service, "standard_draft", lambda s, p: SimpleNamespace(executive_summary="x " * 2000))
    settings = SimpleNamespace(visuals=SimpleNamespace(style_prompt="Flat shapes in muted greens."))
    monkeypatch.setattr("app.services.settings_store.get_org_settings", lambda s, proposal: settings)
    ctx = judge.proposal_context(FakeSession(), SimpleNamespace(client_id=1, title="T", project_name="P", organization_id=None))
    assert ctx["company_name"] == "Acme" and ctx["title"] == "T" and len(ctx["executive_summary"]) <= 1500
    assert ctx["style"] == "Flat shapes in muted greens."


def test_the_cover_judge_prompt_names_no_vendor_and_fixes_no_palette() -> None:
    import re
    assert "Hoyack" not in judge.SYSTEM and not re.search(r"#[0-9A-Fa-f]{6}", judge.SYSTEM)
    assert "workspace" in judge.SYSTEM
