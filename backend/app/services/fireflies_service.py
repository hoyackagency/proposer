"""Fireflies.ai GraphQL integration.

Fetches meeting transcripts so they can be reviewed and imported as proposal discovery input.
The API key is read from settings (FIREFLIES_API_KEY in .env), matching the rest of the app.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.live_secrets import FIREFLIES


class FirefliesError(RuntimeError):
    """Raised when Fireflies is not configured or returns an error."""


_RECENT_QUERY = """
query Recent($limit: Int, $skip: Int, $mine: Boolean, $keyword: String, $fromDate: DateTime, $toDate: DateTime) {
  transcripts(limit: $limit, skip: $skip, mine: $mine, keyword: $keyword, fromDate: $fromDate, toDate: $toDate) {
    id
    title
    date
    duration
    organizer_email
    participants
  }
}
"""

_DETAIL_QUERY = """
query Detail($id: String!) {
  transcript(id: $id) {
    id
    title
    date
    duration
    organizer_email
    participants
    summary {
      overview
      short_summary
      action_items
      keywords
    }
    sentences {
      speaker_name
      text
    }
  }
}
"""


def _api_key() -> str:
    key = FIREFLIES.value()
    if not key:
        raise FirefliesError(
            "Fireflies is not configured. Set FIREFLIES_API_KEY in the backend .env."
        )
    return key


def _post(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    limit = 4 * 1024 * 1024
    deadline = time.monotonic() + 60
    try:
        with httpx.stream(
            "POST", settings.fireflies_graphql_url,
            headers={"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json",
                     "Accept-Encoding": "identity"},
            json={"query": query, "variables": variables}, timeout=60,
        ) as response:
            if response.status_code == 401:
                raise FirefliesError("Fireflies rejected the API key (401). Check FIREFLIES_API_KEY.")
            if response.status_code >= 400:
                raise FirefliesError(f"Fireflies returned {response.status_code}.")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise FirefliesError("Fireflies returned an unsupported encoding.")
            data = bytearray()
            for chunk in response.iter_raw():
                if len(data) + len(chunk) > limit or time.monotonic() > deadline:
                    raise FirefliesError("The Fireflies response exceeded the size or time limit.")
                data.extend(chunk)
        payload = json.loads(data)
    except httpx.HTTPError as exc:
        raise FirefliesError(f"Could not reach Fireflies: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise FirefliesError("Fireflies returned an unreadable response.") from exc
    if payload.get("errors"):
        messages = "; ".join(err.get("message", str(err)) for err in payload["errors"])
        raise FirefliesError(f"Fireflies GraphQL error: {messages}")
    return payload.get("data") or {}


def _iso_date(value: Any) -> str | None:
    """Fireflies returns ``date`` as epoch milliseconds; render it as an ISO-8601 UTC string."""
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return str(value)


def _shape_meeting(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": raw.get("id"),
        "title": raw.get("title"),
        "date": _iso_date(raw.get("date")),
        "duration_minutes": raw.get("duration"),
        "organizer_email": raw.get("organizer_email"),
        "participants": raw.get("participants") or [],
    }


def list_recent_meetings(
    limit: int = 10,
    *,
    mine: bool | None = None,
    keyword: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[dict[str, Any]]:
    """Return recent meetings, newest first. ``limit`` is capped at 50 by Fireflies."""
    variables = {
        "limit": max(1, min(int(limit), 50)),
        "mine": mine,
        "keyword": keyword,
        "fromDate": from_date,
        "toDate": to_date,
    }
    data = _post(_RECENT_QUERY, {k: v for k, v in variables.items() if v is not None})
    meetings = [_shape_meeting(item) for item in (data.get("transcripts") or [])]
    meetings.sort(key=lambda item: item.get("date") or "", reverse=True)
    return meetings


def meeting_transcript_text(sentences: list[dict[str, Any]] | None) -> str:
    """Join sentence objects into ``Speaker: text`` lines."""
    lines = []
    for sentence in sentences or []:
        speaker = (sentence.get("speaker_name") or "Speaker").strip()
        text = (sentence.get("text") or "").strip()
        if text:
            lines.append(f"{speaker}: {text}")
    return "\n".join(lines)


def get_meeting(transcript_id: str) -> dict[str, Any]:
    """Fetch a single meeting with its summary and full transcript text."""
    data = _post(_DETAIL_QUERY, {"id": transcript_id})
    raw = data.get("transcript")
    if not raw:
        raise FirefliesError(f"Meeting {transcript_id} not found in Fireflies.")
    meeting = _shape_meeting(raw)
    summary = raw.get("summary") or {}
    meeting["summary"] = {
        "overview": summary.get("overview"),
        "short_summary": summary.get("short_summary"),
        "action_items": summary.get("action_items"),
        "keywords": summary.get("keywords") or [],
    }
    sentences = raw.get("sentences") or []
    meeting["sentence_count"] = len(sentences)
    meeting["transcript_text"] = meeting_transcript_text(sentences)
    return meeting
