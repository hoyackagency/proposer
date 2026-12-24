"""The cover judge: one vision call over the candidate covers picks the best clean one or rejects them all."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel

from app.services import hermes_client
from app.services.visuals.config import VisualConfig

LONG_EDGE = 1024
TOTAL_CAP = 8 * 1024 * 1024
SUMMARY_CAP = 1500

SYSTEM = """You are the cover judge for the workspace's client proposals. You are shown numbered candidate cover images.
Never pick a candidate with garbled or unrequested text, malformed people or hands, obvious artefacts, or an
unrequested logo. Among acceptable candidates pick the one that best fits the client and topic; if none is
acceptable, reject them all and write a revised scene (two to four sentences, no names, no text, no people).
Return only one JSON object:
{"decision": "pick", "index": N, "reason": "<one sentence>"}
or {"decision": "reject", "reason": "<one sentence>", "revised_scene": "<scene>"}
N counts from 0."""


class Verdict(BaseModel):
    decision: Literal["pick", "reject"]
    index: int | None = None
    reason: str
    revised_scene: str | None = None


class JudgeError(Exception):
    """The judge could not be asked, or its verdict is unusable."""


def _cap(text: str | None, limit: int) -> str:
    value = " ".join((text or "").split())
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _preview(data: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail((LONG_EDGE, LONG_EDGE))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=85)
            return buf.getvalue()
    except Exception as exc:  # unreadable image data
        raise JudgeError(f"A cover candidate could not be read: {exc}") from exc


def load_preview(path) -> bytes:
    """The image at path as JPEG with its long edge at most 1024 px."""
    return _preview(Path(path).read_bytes())


def build_content(proposal_context: dict, scene: str, images: list[bytes]) -> list[dict]:
    """A text part, then one data-URL image part per candidate in order. Images are downscaled; JudgeError when the
    encoded total is over 8 MB."""
    previews = [_preview(data) for data in images]
    if sum(len(p) for p in previews) > TOTAL_CAP:
        raise JudgeError("cover images too large")
    ctx = proposal_context
    lines = ["Proposal context:"]
    for label, key in (("Title", "title"), ("Project", "project_name"), ("Client", "company_name"),
                       ("Industry", "industry"), ("Style", "style")):
        if ctx.get(key):
            lines.append(f"- {label}: {ctx[key]}")
    if ctx.get("executive_summary"):
        lines.append(f"- Executive summary: {_cap(ctx['executive_summary'], SUMMARY_CAP)}")
    lines += ["", f"Scene the candidates were drawn from: {scene}", "",
              f"There are {len(previews)} candidates, attached in order: "
              + ", ".join(f"Candidate {i}" for i in range(len(previews))) + "."]
    parts: list[dict] = [{"type": "text", "text": "\n".join(lines)}]
    for blob in previews:
        url = "data:image/jpeg;base64," + base64.b64encode(blob).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def judge(proposal_context: dict, scene: str, images: list[bytes], cfg: VisualConfig, *, timeout: float,
          ask=hermes_client.chat_json) -> Verdict:
    """One judge call (no retry). JudgeError when a pick's index is out of range or a reject has no revised scene."""
    content = build_content(proposal_context, scene, images)
    verdict = ask(cfg.judge_profile, SYSTEM, content, Verdict, timeout=timeout, retries=0)
    if verdict.decision == "pick":
        if verdict.index is None or verdict.index not in range(len(images)):
            raise JudgeError(f"The judge picked candidate {verdict.index}, which does not exist")
    elif not (verdict.revised_scene or "").strip():
        raise JudgeError("The judge rejected the candidates without a revised scene")
    return verdict


def proposal_context(session, proposal, *, prompt: str | None = None) -> dict:
    """What the judge is told about the proposal: title, project, client, executive summary and the style in the firm's
    words. `prompt` is the one the candidates were made with, so the style is the one that was used even when the
    workspace changed it since; without it the style is today's."""
    from app.models import Client
    from app.services.settings_store import get_org_settings
    from app.services.visuals import prompts, service

    client = session.get(Client, proposal.client_id)
    draft = service.standard_draft(session, proposal)
    return {
        "title": proposal.title,
        "project_name": proposal.project_name,
        "company_name": getattr(client, "company_name", None),
        "industry": getattr(client, "industry", None),
        "executive_summary": _cap(getattr(draft, "executive_summary", None), SUMMARY_CAP),
        "style": prompts.style_of(prompt) or get_org_settings(session, proposal).visuals.style_prompt,
    }
