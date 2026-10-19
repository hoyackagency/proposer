"""Drive one proposal through the whole pipeline over the public API and collect what the assertions need."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Callable

from fastapi.testclient import TestClient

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
    write_body: dict = field(default_factory=lambda: {"input_text": "Synthetic discovery notes for the pipeline scenario.", "force_llm": True,
                                                       "allow_research_plan": False, "research_mode": "off"})


@dataclass
class Result:
    proposal_id: str
    review: dict
    visuals: dict | None
    checks: dict[str, dict]
    exports: dict[str, Path]
    markdown: str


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
        assert Path(record["storage_key"]).resolve().is_relative_to(p.documents_dir.resolve()), record["storage_key"]
        download = http.get(f"{API}/proposals/{pid}/documents/{record['id']}")
        assert download.status_code == 200 and len(download.content) > 1000, (fmt, download.status_code)
        (p.tmp / f"{scenario.name}.{ext}").write_bytes(download.content)
        exports[fmt] = Path(record["storage_key"])  # the stored file (the .print.html sits beside the PDF)
    return Result(pid, review, visuals, checks, exports, exports["markdown"].read_text(encoding="utf-8"))


def warn_names(check: dict) -> list[str]:
    """Registry names (Finding.id) of the warn findings in a check report, sorted."""
    return sorted(h["id"] for h in check.get("findings", []) if h.get("severity") == "warn")


def block_names(check: dict) -> list[str]:
    return sorted(h["id"] for h in check.get("findings", []) if h.get("severity") == "block")
