from scripts.live_smoke import summary_row, find_or_create_client


class FakeHttp:
    def __init__(self, existing):
        self.existing, self.created = existing, []

    def get(self, path, **kw):
        class R: status_code = 200
        R.json = lambda self_: self.existing
        return R()

    def post(self, path, json):
        self.created.append(json)
        class R: status_code = 201
        R.json = lambda self_: {"id": "new", **json}
        return R()


def test_find_or_create_client_reuses_by_name() -> None:
    http = FakeHttp([{"id": "c1", "company_name": "ACME Smoke (synthetic)"}])
    assert find_or_create_client(http, "ACME Smoke (synthetic)")["id"] == "c1" and http.created == []
    http = FakeHttp([])
    assert find_or_create_client(http, "ACME Smoke (synthetic)")["id"] == "new" and http.created[0]["company_name"] == "ACME Smoke (synthetic)"


def test_summary_row_is_one_markdown_table_line() -> None:
    row = summary_row({"when": "2026-10-18T20:00Z", "proposal": "abc", "write_s": 301.2, "model": "hermes/proposal-writer",
                       "valid_reviews": 16, "verdict": "BLOCKED", "authored": 0, "export_warns": 3, "export_blocks": 0})
    assert row == "| 2026-10-18T20:00Z | abc | 301 s | hermes/proposal-writer | 16/16 | BLOCKED | 0 | 3 warn / 0 block |"


# ---- main() against httpx.MockTransport ----
import httpx
import pytest

from scripts import live_smoke


def _install(monkeypatch, handler):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(live_smoke, "_client",
                        lambda base_url, timeout: httpx.Client(base_url=base_url, transport=httpx.MockTransport(wrapped)))
    monkeypatch.setattr(live_smoke.time, "sleep", lambda s: None)
    return seen


def _api(request: httpx.Request) -> httpx.Response:
    path, m = request.url.path, request.method
    if path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    if path.endswith("/llm/hermes/health"):
        return httpx.Response(200, json={"ok": True, "writer_allowed": True})
    if path.endswith("/adversarial/preflight"):
        return httpx.Response(200, json={"ready": True})
    if path.endswith("/clients") and m == "GET":
        return httpx.Response(200, json=[])
    if path.endswith("/clients"):
        return httpx.Response(201, json={"id": "c1"})
    if path.endswith("/proposals"):
        return httpx.Response(201, json={"id": "p1"})
    if path.endswith("/write-from-input"):
        return httpx.Response(200, json={"id": "r1", "status": "completed", "model_used": "hermes/proposal-writer"})
    if path.endswith("/automatic-review"):
        return httpx.Response(200, json={"terminal": False, "status": "running", "valid_reviews": 4, "verdict": None, "authored_count": 0})
    if path.endswith("/documents/check"):
        return httpx.Response(200, json={"findings": [{"severity": "warn"}]})
    if path.endswith("/documents/pdf"):
        return httpx.Response(200, content=b"%PDF")
    return httpx.Response(404, text="nope")


def test_health_503_refuses_and_writes_no_log(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, lambda r: httpx.Response(503))
    log = tmp_path / "log.md"
    assert live_smoke.main(["--log", str(log)]) == 2
    assert not log.exists()


def test_health_connect_error_refuses(monkeypatch, tmp_path) -> None:
    def boom(request):
        raise httpx.ConnectError("down")
    _install(monkeypatch, boom)
    assert live_smoke.main(["--log", str(tmp_path / "log.md")]) == 2


def test_happy_path_skip_review_writes_one_row(monkeypatch, tmp_path) -> None:
    seen = _install(monkeypatch, _api)
    log = tmp_path / "log.md"
    assert live_smoke.main(["--skip-review", "--log", str(log)]) == 0
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# Live smoke log" and len(lines) == 5
    assert "-/16" in lines[-1] and "1 warn / 0 block" in lines[-1]
    assert any(r.url.path.endswith("/documents/pdf") for r in seen)


def test_review_timeout_returns_3_and_skips_export(monkeypatch, tmp_path) -> None:
    seen = _install(monkeypatch, _api)
    log = tmp_path / "log.md"
    assert live_smoke.main(["--timeout", "0", "--log", str(log)]) == 3
    assert "TIMEOUT" in log.read_text(encoding="utf-8").splitlines()[-1]
    assert not any(r.url.path.endswith("/documents/pdf") for r in seen)


def test_client_error_status_exits_1(monkeypatch, tmp_path) -> None:
    _install(monkeypatch, lambda r: httpx.Response(500, text="boom") if r.url.path.endswith("/hermes/health") else _api(r))
    with pytest.raises(SystemExit) as exc:
        live_smoke.main(["--log", str(tmp_path / "log.md")])
    assert exc.value.code == 1


def test_failed_review_returns_5_and_skips_export(monkeypatch, tmp_path) -> None:
    def handler(r):
        if r.url.path.endswith("/automatic-review"):
            return httpx.Response(200, json={"terminal": True, "status": "failed", "valid_reviews": 0, "expected_reviews": 16,
                                             "verdict": None, "authored_count": 0})
        return _api(r)
    seen = _install(monkeypatch, handler)
    log = tmp_path / "log.md"
    assert live_smoke.main(["--log", str(log)]) == 5
    assert "FAILED" in log.read_text(encoding="utf-8").splitlines()[-1]
    assert not any(r.url.path.endswith("/documents/pdf") for r in seen)
