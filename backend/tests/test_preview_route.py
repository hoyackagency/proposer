"""FB-32 (Phase 12 plan 05): GET /proposals/{id}/documents/preview with the HTML cache, ETag and the fonts mode."""

import logging
import re

import pytest

import app.services.document_service as docs
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engine_pricing_standard import offered  # noqa: F401
from tests.test_msa_2026 import TEMPLATE, api, bound  # noqa: F401, F811

LINE = re.compile(r"^documents\.preview cache=(hit|miss|stale) fonts=(url|data) ms=\d+$")


@pytest.fixture
def renders(monkeypatch):
    calls = []
    real = docs.render_preview_html

    def spy(session, proposal_id, *args, **kwargs):
        calls.append(kwargs.get("fonts", args[0] if args else "url"))
        return real(session, proposal_id, *args, **kwargs)

    monkeypatch.setattr(docs, "render_preview_html", spy)
    return calls


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("documents.preview ")]


def test_etag_and_304_without_a_render(offered, bound, fake_render, renders, caplog) -> None:
    _s, proposal, _run, _tmp = offered
    http = bound[0]
    url = f"/api/v1/proposals/{proposal.id}/documents/preview"
    caplog.set_level(logging.INFO, logger="app.api.routes.documents")
    first = http.get(url)
    assert first.status_code == 200 and first.headers["cache-control"] == "private, no-cache"
    etag = first.headers["etag"]
    assert etag.startswith('"') and len(renders) == 1
    second = http.get(url, headers={"If-None-Match": etag})
    assert second.status_code == 304 and second.content == b"" and second.headers["etag"] == etag
    assert len(renders) == 1  # no render for the 304
    assert http.get(url, headers={"If-None-Match": f'W/{etag}, "other"'}).status_code == 304
    third = http.get(url, headers={"If-None-Match": '"something-else"'})
    assert third.status_code == 200 and third.text == first.text and len(renders) == 1
    lines = _lines(caplog)
    assert len(lines) == 4 and all(LINE.match(line) for line in lines)
    assert [LINE.match(line).group(1) for line in lines] == ["miss", "hit", "hit", "hit"]


def test_data_fonts_on_request_url_fonts_by_default(offered, bound, fake_render, caplog) -> None:
    _s, proposal, _run, _tmp = offered
    http = bound[0]
    url = f"/api/v1/proposals/{proposal.id}/documents/preview"
    caplog.set_level(logging.INFO, logger="app.api.routes.documents")
    plain = http.get(url)
    data = http.get(url, params={"fonts": "data"})
    assert plain.status_code == 200 and data.status_code == 200
    assert "data:font" in data.text and "data:font" not in plain.text
    assert "/api/v1/assets/fonts/" in plain.text
    assert plain.headers["etag"] != data.headers["etag"]
    assert http.get(url, params={"fonts": "woff"}).status_code == 422
    assert [LINE.match(line).group(2) for line in _lines(caplog)] == ["url", "data"]


def test_default_preview_equals_an_uncached_render(offered, bound, fake_render) -> None:
    """MCP get_document_preview calls the route with no parameters: same URL-font HTML as before the cache."""
    s, proposal, _run, _tmp = offered
    http = bound[0]
    url = f"/api/v1/proposals/{proposal.id}/documents/preview"
    cached_twice = [http.get(url).text, http.get(url).text]
    assert cached_twice[0] == cached_twice[1] == docs.render_preview_html(s, proposal.id)


def test_missing_proposal_is_404(api) -> None:
    from uuid import uuid4

    http = api[0]
    assert http.get(f"/api/v1/proposals/{uuid4()}/documents/preview").status_code == 404
