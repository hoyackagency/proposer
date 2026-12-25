"""The status answers block reads the last pass before the claim statuses (gate flake 2026-11-08).

On Postgres each statement sees what was committed when it ran. Read statuses first and a pass that commits between
the two reads shows "completed" next to a stale "pending"; read the last pass first and a pass shown finished is
always counted in the statuses."""

from types import SimpleNamespace

from app.services.adversarial import answers


def test_summary_reads_the_last_pass_before_the_claim_statuses(monkeypatch):
    order = []
    monkeypatch.setattr(answers, "latest_pass", lambda s, p: order.append("last") or None)
    monkeypatch.setattr(answers, "state", lambda s, p, r=None: order.append("state") or {"statuses": {}})
    monkeypatch.setattr(answers, "blocker", lambda s, p, r: None)
    out = answers.summary(None, SimpleNamespace(id="p"), [])
    assert order == ["last", "state"]
    assert out["pending"] == 0 and out["last_pass"] is None


def test_summary_uses_the_last_pass_it_is_given(monkeypatch):
    monkeypatch.setattr(answers, "latest_pass", lambda s, p: (_ for _ in ()).throw(AssertionError("read again")))
    monkeypatch.setattr(answers, "blocker", lambda s, p, r: None)
    given = SimpleNamespace(id="x", status="completed", run_id=None, record_json="{}", error=None)
    monkeypatch.setattr(answers, "pass_authored", lambda item, record: [])
    out = answers.summary(None, SimpleNamespace(id="p"), [], {"statuses": {"k": "applied"}}, given)
    assert out["last_pass"]["status"] == "completed" and out["pending"] == 0


def test_status_reads_the_last_pass_first():
    import inspect
    from app.services.adversarial import dispatch

    src = inspect.getsource(dispatch.automatic_result)
    assert src.index("answers.latest_pass(session, panel)") < src.index("answers.state(session, panel, report or None)")
