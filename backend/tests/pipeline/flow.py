"""Drive one proposal through the whole pipeline over the public API and collect what the assertions need."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Callable

from fastapi.testclient import TestClient

from app.core import db

API = "/api/v1"
FORMATS = {"pdf": "pdf", "docx": "docx", "markdown": "md"}


def wait_until(fetch: Callable[[], dict], done: Callable[[dict], bool], *, budget: float = 60.0, every: float = 0.1) -> dict:
    """Poll fetch() until done(payload); on timeout raise with the last payload so the failure says where it stuck."""
    deadline = time.monotonic() + budget
    last: dict = {}
    while True:
        last = fetch()
        if done(last):
            return last
        if time.monotonic() >= deadline:
            raise TimeoutError(f"not done after {budget}s; last payload: {last}")
        time.sleep(every)


def write_manifest(directory: Path, reviewer_models: dict[str, str], *, writer: str = "proposal-writer") -> Path:
    """A synthetic review manifest. The gateway attestation lifts the 65,536-character fallback cap a ~100K packet needs."""
    entry = lambda model: dict(model=model, tools_enabled=False, memory_enabled=False, fallback_enabled=False,  # noqa: E731
                               context_tokens=100000, config_sha256="synthetic-config", persona_sha256="synthetic-persona")
    manifest = dict(verified_at=time.time(),
                    profiles={**{p: entry(m) for p, m in reviewer_models.items()}, writer: entry("gpt-6-astra")},
                    gateway={"api_server_max_normalized_text_length": 1_048_576})
    path = directory / "review-manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


@dataclass
class Scenario:
    name: str
    client: dict
    proposal: dict
    draft: dict | None
    visuals: bool
    expected_warns: list[str]
    before_write: Callable[["Pipeline", str], None] | None = None
    layout: bool = True  # the worker prepares a layout kit for a standard proposal; a Gov proposal never gets one
    write_body: dict = field(default_factory=lambda: {"input_text": "Synthetic discovery notes for the pipeline scenario.", "force_llm": True,
                                                       "allow_research_plan": False, "research_mode": "off"})


@dataclass
class Result:
    proposal_id: str
    review: dict
    layout: dict | None
    visuals: dict | None
    checks: dict[str, dict]
    exports: dict[str, Path]
    markdown: str
    print_html: str  # the preview: the print HTML a PDF export renders from, which the export itself does not keep


@dataclass
class Pipeline:
    http: TestClient
    gateway: object
    tmp: Path
    documents_dir: Path
    comfy: object
    set_draft: Callable[[dict | None], None]
    use_script: Callable[[dict], None]


def _ok(response):
    assert response.status_code < 300, f"{response.request.method} {response.url} -> {response.status_code}: {response.text[:500]}"
    return response.json()


def run_pipeline(p: Pipeline, scenario: Scenario) -> Result:
    http = p.http
    client = _ok(http.post(f"{API}/clients", json=scenario.client))
    proposal = _ok(http.post(f"{API}/proposals", json={**scenario.proposal, "client_id": client["id"]}))
    pid = proposal["id"]
    if scenario.before_write:
        scenario.before_write(p, pid)
    p.set_draft(scenario.draft)
    run = _ok(http.post(f"{API}/proposals/{pid}/agents/write-from-input", json=scenario.write_body))
    assert run["status"] in ("completed", "needs_review"), run
    review = wait_until(lambda: _ok(http.get(f"{API}/proposals/{pid}/automatic-review", params={"run_id": run["id"]})),
                        lambda s: bool(s.get("terminal")), budget=90)
    layout = wait_for_kit(http, pid) if scenario.layout else None
    visuals = None
    if scenario.visuals:
        _ok(http.post(f"{API}/proposals/{pid}/visuals/generate"))
        ready = wait_until(lambda: _ok(http.get(f"{API}/proposals/{pid}/visuals")),
                           lambda s: s["counts"]["choose"] == len(s["slots"]) or s["counts"]["failed"], budget=90)
        assert ready["counts"]["failed"] == 0, ready
        for slot in ready["slots"]:
            _ok(http.post(f"{API}/proposals/{pid}/visuals/{slot['slot']}/pick", json={"candidate_id": slot["candidates"][0]["id"]}))
        visuals = _ok(http.get(f"{API}/proposals/{pid}/visuals"))
    checks = {fmt: _ok(http.post(f"{API}/proposals/{pid}/documents/check", params={"format": fmt})) for fmt in FORMATS}
    exports: dict[str, Path] = {}
    for fmt, ext in FORMATS.items():
        record = _ok(http.post(f"{API}/proposals/{pid}/documents/{fmt}"))
        stored = p.documents_dir / record["storage_key"]  # a bare file name in the configured directory
        assert record["storage_key"] == record["filename"] == stored.name and stored.is_file(), record["storage_key"]
        download = http.get(f"{API}/proposals/{pid}/documents/{record['id']}")
        assert download.status_code == 200 and len(download.content) > 1000, (fmt, download.status_code)
        (p.tmp / f"{scenario.name}.{ext}").write_bytes(download.content)
        exports[fmt] = stored
    preview = http.get(f"{API}/proposals/{pid}/documents/preview")
    assert preview.status_code == 200, preview.status_code
    return Result(pid, review, layout, visuals, checks, exports, exports["markdown"].read_text(encoding="utf-8"), preview.text)


PASS_DONE = {"completed", "no_changes", "failed"}
KIT_DONE = {"ready", "failed"}


def wait_for_kit(http: TestClient, pid: str, *, budget: float = 60.0) -> dict:
    """Poll GET /proposals/{pid}/layout until the kit the worker prepares for the current draft is ready or failed."""
    return wait_until(lambda: _ok(http.get(f"{API}/proposals/{pid}/layout")), lambda s: s["state"] in KIT_DONE, budget=budget)


def answer_and_apply(http: TestClient, pid: str, panel_id: str, cluster_key: str, text: str, *, layout: bool = True) -> dict:
    """Answer one claim, queue the owner-answer pass, and poll the automatic-review status until that pass is settled."""
    _ok(http.post(f"{API}/proposals/{pid}/adversarial-reviews/{panel_id}/clusters/{cluster_key}/answer", json={"answer": text}))
    queued = _ok(http.post(f"{API}/proposals/{pid}/adversarial-reviews/{panel_id}/answers/apply"))

    def settled(status: dict) -> bool:
        last = status["answers"]["last_pass"]
        return bool(last) and last["id"] == queued["pass_id"] and last["status"] in PASS_DONE
    status = wait_until(lambda: _ok(http.get(f"{API}/proposals/{pid}/automatic-review")), settled, budget=60)
    if layout and status["answers"]["last_pass"]["status"] == "completed":
        wait_for_kit(http, pid)  # a completed pass re-queues the kit for its draft; the ledger parity at the end would race that call
    return status


def warn_names(check: dict) -> list[str]:
    """Registry names (Finding.id) of the warn findings in a check report, sorted."""
    return sorted(h["id"] for h in check.get("findings", []) if h.get("severity") == "warn")


def block_names(check: dict) -> list[str]:
    return sorted(h["id"] for h in check.get("findings", []) if h.get("severity") == "block")


# Scripted gateway call kind -> the ledger caller that must carry it.
KIND_CALLERS = {
    "review": "review.attempt",
    "master_revision": "review.revision",
    "owner_answers": "review.answers",
    "commitment_audit": "review.audit",
    "scenes": "visuals.scenes",
    "gov_narrative": "gov.narrative",
    "gov_outline": "gov.outline",
    "pricing_cost_model": "gov.cost",
    "milestone_scopes": "engine.milestones",
    "layout_kit": "layout.kit",
    "planning_lean_canvas": "planning.documents",
    "planning_brd": "planning.documents",
    "planning_frd": "planning.documents",
    "planning_nfr": "planning.documents",
    "planning_ux": "planning.documents",
    "planning_backend": "planning.documents",
    "planning_openapi": "planning.documents",
    "planning_database": "planning.documents",
    "planning_jira_plan": "planning.documents",
    "planning_jira_register": "planning.documents",
}


def ledger_rows() -> list:
    """Every llm_call row in the pipeline database (the ledger writes its own session on app.core.db.engine)."""
    from sqlmodel import Session, select

    from app.models.llm_call import LlmCall

    with Session(db.engine) as session:
        rows = list(session.exec(select(LlmCall)).all())
        session.expunge_all()
    return rows


def assert_ledger_parity(p: Pipeline, *, expected_callers: set[str], answer_passes: int = 0) -> None:
    """The ledger holds one row per scripted-gateway POST (GET probes are never recorded or ledgered), none unattributed,
    each gateway call kind under its caller, and every caller the scenario exercises present. The writer's draft sequence
    is stubbed in the pipeline fixture, so no writer.draft row is expected here. Each owner-answer pass is one
    review.answers row. Every call and row went to its caller's profile (WS18): a reviewer for review.attempt, else the
    caller's role profile (llm_roles)."""
    rows = ledger_rows()
    by_caller: dict[str, int] = {}
    for row in rows:
        by_caller[row.caller] = by_caller.get(row.caller, 0) + 1
    assert "unattributed" not in by_caller, by_caller
    kinds: dict[str, int] = {}
    for call in p.gateway.calls:
        kinds[call.kind] = kinds.get(call.kind, 0) + 1
    # SQLite only: the Gov pricing call runs inside the request's open write transaction, so the ledger's own session
    # waits out the busy timeout and logs one WARNING instead of writing (by design; Postgres has no such lock, and
    # the Docker gate runs these scenarios on Postgres, where parity is exact).
    sqlite_locked = {"gov.cost"} if db.engine.dialect.name == "sqlite" else set()
    missing = 0
    expected: dict[str, int] = {}
    for kind, count in kinds.items():
        caller = KIND_CALLERS[kind]
        expected[caller] = expected.get(caller, 0) + count
    for caller, count in expected.items():
        if caller in sqlite_locked:
            assert count - 1 <= by_caller.get(caller, 0) <= count, (caller, count, by_caller)
            missing += count - by_caller.get(caller, 0)
        else:
            assert by_caller.get(caller, 0) == count, (caller, count, by_caller)
    assert len(rows) == len(p.gateway.calls) - missing, (len(rows), len(p.gateway.calls), by_caller)
    assert expected_callers - sqlite_locked <= set(by_caller), (expected_callers, by_caller)
    review = [r for r in rows if r.caller == "review.attempt"]
    assert len(review) == 16 and all(r.usage_source == "gateway" and r.outcome == "ok" for r in review), by_caller
    assert by_caller.get("review.revision") == 1, by_caller
    assert by_caller.get("review.answers", 0) == answer_passes, by_caller
    assert all(r.usage_source == "gateway" for r in rows), [(r.caller, r.usage_source) for r in rows if r.usage_source != "gateway"]
    wrong = [(caller, profile) for caller, profile in [(r.caller, r.profile) for r in rows]
             + [(KIND_CALLERS[c.kind], c.profile) for c in p.gateway.calls]
             if profile not in caller_profiles(caller, p.gateway.reviewer_models)]
    assert not wrong, wrong


def caller_profiles(caller: str, reviewer_models: dict[str, str]) -> set[str]:
    """The profiles a caller's calls may go to: the reviewers for review.attempt, else its roles' profiles."""
    from app.services.llm_roles import CALLER_ROLES, ROLES

    return set(reviewer_models) if caller == "review.attempt" else {ROLES[role] for role in CALLER_ROLES[caller]}
