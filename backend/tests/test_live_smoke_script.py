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


ROLE_STATUS = [{"role": "estimator", "profile": "proposal-estimator"}, {"role": "pricing", "profile": "proposal-pricing"},
               {"role": "writer", "profile": "proposal-writer"}, {"role": "revision", "profile": "revision-editor"}]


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
    if path.endswith("/llm/usage/calls"):
        return httpx.Response(200, json=[{"caller": "writer.draft", "usage_source": "gateway", "outcome": "ok", "total_tokens": 1200,
                                          "profile": "proposal-writer"},
                                         {"caller": "review.attempt", "usage_source": "gateway", "outcome": "ok", "total_tokens": 100,
                                          "profile": "adversary-ceo-sol"}])
    if path.endswith("/llm/status"):
        return httpx.Response(200, json={"roles": ROLE_STATUS})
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


def test_happy_path_reads_the_ledger_for_the_smoke_proposal(monkeypatch, tmp_path, capsys) -> None:
    seen = _install(monkeypatch, _api)
    assert live_smoke.main(["--skip-review", "--log", str(tmp_path / "log.md")]) == 0
    calls = [r for r in seen if r.url.path.endswith("/llm/usage/calls")]
    assert len(calls) == 1 and calls[0].url.params["proposal_id"] == "p1"
    assert "ledger writer.draft: 1 call(s), outcomes ok, 1200 gateway tokens" in capsys.readouterr().out


@pytest.mark.parametrize("rows", [
    [],
    [{"caller": "review.attempt", "usage_source": "gateway", "outcome": "ok", "total_tokens": 100}],
    [{"caller": "writer.draft", "usage_source": "none", "outcome": "ok", "total_tokens": None}],
])
def test_no_writer_gateway_row_returns_6(monkeypatch, tmp_path, rows) -> None:
    seen = _install(monkeypatch, lambda r: httpx.Response(200, json=rows) if r.url.path.endswith("/llm/usage/calls") else _api(r))
    log = tmp_path / "log.md"
    assert live_smoke.main(["--skip-review", "--log", str(log)]) == 6
    assert len(log.read_text(encoding="utf-8").splitlines()) == 5  # the row is still logged


def test_has_writer_gateway_usage_needs_both_caller_and_source() -> None:
    assert live_smoke.has_writer_gateway_usage([{"caller": "writer.draft", "usage_source": "gateway"}])
    assert not live_smoke.has_writer_gateway_usage([{"caller": "writer.draft", "usage_source": "none"}])
    assert not live_smoke.has_writer_gateway_usage([{"caller": "writer.section", "usage_source": "gateway"}])


def test_a_caller_on_another_roles_profile_returns_7(monkeypatch, tmp_path, capsys) -> None:
    rows = [{"caller": "writer.draft", "usage_source": "gateway", "outcome": "ok", "total_tokens": 10, "profile": "proposal-estimator"},
            {"caller": "writer.draft", "usage_source": "gateway", "outcome": "ok", "total_tokens": 10, "profile": "proposal-writer"},
            {"caller": "review.revision", "usage_source": "gateway", "outcome": "ok", "total_tokens": 10, "profile": "proposal-writer"}]
    _install(monkeypatch, lambda r: httpx.Response(200, json=rows) if r.url.path.endswith("/llm/usage/calls") else _api(r))
    log = tmp_path / "log.md"
    assert live_smoke.main(["--skip-review", "--log", str(log)]) == 7
    out = capsys.readouterr().out
    assert "profile writer.draft: proposal-estimator,proposal-writer (expected proposal-estimator,proposal-pricing,proposal-writer)" in out
    assert "profile review.revision: proposal-writer (expected revision-editor) MISMATCH proposal-writer" in out
    assert len(log.read_text(encoding="utf-8").splitlines()) == 5  # the row is still logged


def test_the_caller_check_uses_llm_roles_caller_map() -> None:
    from app.services.llm_roles import CALLER_ROLES

    table, ok = live_smoke.caller_profiles([{"caller": "review.attempt", "profile": "adversary-ceo-sol"},
                                            {"caller": "visuals.scenes", "profile": "art-director"}],
                                           {"art": "art-director"}, CALLER_ROLES)
    assert ok and "review.attempt: adversary-ceo-sol (not a role caller; not checked)" in table
    _, ok = live_smoke.caller_profiles([{"caller": "visuals.scenes", "profile": "proposal-writer"}], {"art": "art-director"}, CALLER_ROLES)
    assert not ok


def test_exit_codes_are_documented() -> None:
    for code in range(8):
        assert f"{code} " in live_smoke.__doc__


def test_by_default_the_smoke_waits_out_a_healthy_panel_that_uses_its_whole_budget(monkeypatch, tmp_path) -> None:
    """The panel may run for its whole max_duration_seconds (5400 s since Phase A, the master revision alone up to
    1800 s): the default review wait covers it plus a margin, so such a panel is not reported as a timeout (exit 3)."""
    from app.schemas.adversarial import PanelConfig

    budget = PanelConfig().max_duration_seconds
    assert live_smoke.DEFAULT_TIMEOUT_SECONDS > budget
    clock = [0.0]

    def handler(r):
        if r.url.path.endswith("/automatic-review"):
            done = clock[0] >= budget  # still running until the panel's budget has gone by
            return httpx.Response(200, json={"terminal": done, "status": "completed" if done else "running",
                                             "valid_reviews": 16, "expected_reviews": 16, "verdict": "CONCERNS",
                                             "authored_count": 0})
        return _api(r)

    _install(monkeypatch, handler)
    monkeypatch.setattr(live_smoke.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(live_smoke.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    log = tmp_path / "log.md"
    assert live_smoke.main(["--log", str(log)]) == 0
    assert "TIMEOUT" not in log.read_text(encoding="utf-8")
    clock[0] = 0.0  # the wait before Phase A: the same healthy panel read as a timeout
    assert live_smoke.main(["--timeout", "1800", "--log", str(log)]) == 3


def test_the_client_sends_the_machine_key_when_set(monkeypatch):
    from scripts import live_smoke

    monkeypatch.setenv("PROPOSER_API_KEY", " prop_smoke ")
    assert live_smoke._client("http://test", 5).headers["Authorization"] == "Bearer prop_smoke"
    monkeypatch.delenv("PROPOSER_API_KEY")
    assert "Authorization" not in live_smoke._client("http://test", 5).headers
