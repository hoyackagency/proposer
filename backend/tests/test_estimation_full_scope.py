"""Full-scope engagements end to end (Phase 2, Task 14): two synthetic bids sized like real Hoyack work
(tests/fixtures/estimation/pilots.py FULL_SCOPE) driven through every Phase 2 feature, over the service layer and the
/api/v1 routes on SQLite. socket.connect is closed for every test, so nothing here can reach a network."""

import json
import socket
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.db import get_session
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.schemas import FunctionList
from app.estimation.methods.catalog_loader import load_catalog
from app.estimation.methods.trace_mixed import reconcile_mixed
from app.estimation.registry import registry
from app.main import app
from app.models import Client, Proposal
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace
from app.models.proposal_source import ProposalDefinitionSnapshot
from app.services import engine_pricing_render as render
from app.services.company_profile import get_profile, save_profile
from app.services.engine_pricing import engine_offer_view, payment_terms_text
from app.services.engine_runs import service
from app.services.proposal_definition import definition_digest
from tests.fixtures.estimation.pilots import FULL_SCOPE, independent_check, snapshot_text

MCP = {"X-Proposer-Channel": "mcp"}
RATES = {"project_management": 60, "senior": 90, "engineer_qa": 65, "devops": 75}
INTERNAL_WORDS = ("cost", "margin", "markup", "labor", "economics", "correlated_diagnostic", "internal")
FUNCTIONAL = {f"functional.{a}" for a in ("plan", "specify", "design", "build", "test", "implement")}


@dataclass(frozen=True)
class Expected:
    """What each engagement must show, written out by hand (not read back from the implementation)."""

    size: tuple[Decimal, Decimal]       # the brief's range for the SFP-sized scope
    sfp_r_ids: tuple[str, ...]
    cohort: str
    package_bases: dict[str, Decimal]  # every non-SFP package, hand-summed from the fixture's lines and comparables
    owned: frozenset[str]
    excluded: frozenset[str]
    not_in_lane: frozenset[str]        # taxonomy keys this engagement neither owns nor excludes (none lane-required)
    offered_row: str                   # recommended: selectable and meets the target
    short_row: str                     # needs owner review: short of senior hours
    judged: tuple[str, ...]            # non-SFP packages resting on judgment
    external: str
    allowances: str


EXPECTED = {
    "full_software_implementation": Expected(
        size=(Decimal(300), Decimal(450)),
        sfp_r_ids=tuple(f"R-{i:03d}" for i in range(1, 13)),
        cohort="isbsg_sar2010_t7_team_1_4",
        package_bases={
            "WP-002": Decimal(3 * 12 + 2 * 20 + 4 * 6 + 3 * 8),   # environments, CI/CD, hand-off, training = 124
            "WP-003": Decimal(180 + (220 - 20)) / 2,               # mean of two reviewed actuals, one adjusted = 190
            "WP-004": Decimal(60),                                 # performance, judgment likely hours
            "WP-005": Decimal(48),                                 # accessibility, judgment likely hours
            "WP-006": Decimal(12 * 2 + 12 * 4 + 12 * 3),           # orchestration, review, rework = 108
        },
        owned=frozenset(FUNCTIONAL | {"delivery.project_management", "delivery.environments", "delivery.ci_cd",
                                      "delivery.handoff", "delivery.training", "nfr.security", "nfr.performance",
                                      "nfr.accessibility", "ai_oversight.orchestration", "ai_oversight.review",
                                      "ai_oversight.rework"}),
        excluded=frozenset({"delivery.warranty", "nfr.compliance"}),
        not_in_lane=frozenset({"nfr.availability", "nfr.usability", "delivery.data_migration", "delivery.discovery"}),
        offered_row="R3@30", short_row="R4@30",
        judged=("WP-002", "WP-004", "WP-005", "WP-006"),
        external="2400.00", allowances="3000.00",
    ),
    "full_modernization": Expected(
        size=(Decimal(120), Decimal(200)),
        sfp_r_ids=tuple(f"R-{i:03d}" for i in range(1, 8)),
        cohort="isbsg_enh2021",
        package_bases={
            "WP-002": Decimal(1 * 6 + 3 * 10 + 3 * 4 + 1 * 4),     # the R-008 export, task by task = 52
            "WP-003": Decimal(6 * 14 + 3 * 10),                    # data migration = 114
            "WP-004": Decimal(90),                                 # discovery, one reviewed comparable
            "WP-005": Decimal(2 * 10 + 1 * 16 + 2 * 6),            # environments, CI/CD, hand-off = 48
            "WP-006": Decimal(2 * 12),                             # security reviews = 24
        },
        owned=frozenset(FUNCTIONAL | {"delivery.project_management", "delivery.environments", "delivery.ci_cd",
                                      "delivery.handoff", "delivery.data_migration", "delivery.discovery",
                                      "nfr.security"}),
        excluded=frozenset({"delivery.training", "delivery.warranty"}),
        not_in_lane=frozenset({"nfr.performance", "nfr.availability", "nfr.accessibility", "nfr.usability",
                               "nfr.compliance", "ai_oversight.orchestration", "ai_oversight.review",
                               "ai_oversight.rework"}),
        offered_row="R2@30", short_row="R3@30",
        judged=("WP-002", "WP-003", "WP-005", "WP-006"),
        external="0.00", allowances="0.00",
    ),
}
ENGAGEMENTS = list(FULL_SCOPE)


@dataclass
class Env:
    session: Session
    proposal: Proposal
    http: TestClient

    @property
    def base(self) -> str:
        return f"/api/v1/proposals/{self.proposal.id}"


@pytest.fixture
def env(monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("a full-scope test touched the network")

    monkeypatch.setattr(socket.socket, "connect", no_network)  # before anything is estimated, checked or replayed
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        save_profile(session, get_profile(session).model_copy(update={"labor_cost_rates": RATES}))
        client = Client(company_name="Synthetic Full Scope Co")
        session.add(client)
        session.commit()
        proposal = Proposal(client_id=client.id, title="Full-scope engagement (synthetic)")
        session.add(proposal)
        session.commit()
        session.refresh(proposal)
        app.dependency_overrides[get_session] = lambda: session
        try:
            yield Env(session, proposal, TestClient(app))
        finally:
            app.dependency_overrides.clear()


def ok(response, status: int = 200) -> dict:
    assert response.status_code == status, response.text
    return response.json()


def bound_run(env: Env, name: str) -> dict:
    """Snapshot of the engagement's text, baseline create -> review -> freeze, then a run bound to it (all routes but
    the snapshot row)."""
    data = FULL_SCOPE[name]()
    snapshot_text_ = snapshot_text(data)
    snap = ProposalDefinitionSnapshot(proposal_id=env.proposal.id, text=snapshot_text_, manifest_json="[]",
                                      definition_hash=definition_digest(snapshot_text_, []))
    env.session.add(snap)
    env.session.commit()
    baseline = ok(env.http.post(f"{env.base}/estimate-baselines", json={
        "purpose": "budget", "maturity": "apd", "validity_conditions": "90 days", "owner": "Synthetic owner",
        "boundary": "The synthetic engagement's application", "definition_snapshot_id": str(snap.id),
        "requirements": [r.model_dump(mode="json") for r in data.requirements]}), 201)
    reviewed = ok(env.http.post(f"{env.base}/estimate-baselines/{baseline['id']}/review",
                                json={"expected_version": baseline["version"]}))
    assert reviewed["status"] == "reviewed"
    frozen = ok(env.http.post(f"{env.base}/estimate-baselines/{baseline['id']}/freeze",
                              json={"expected_sha256": reviewed["preview_sha256"]}))
    assert frozen["status"] == "frozen"
    payload = data.model_dump(mode="json")
    payload["baseline_id"] = frozen["id"]
    run = ok(env.http.post(f"{env.base}/engine-runs", json=payload), 201)
    assert run["status"] == "complete", run["reason"]
    assert run["baseline_id"] == frozen["id"]
    return run


def _uuid(run: dict) -> UUID:
    return UUID(run["id"])


def adopt(env: Env, run: dict) -> None:
    assert ok(env.http.post(f"{env.base}/engine-runs/{run['id']}/adopt"))["adopted"] is True


def row(run: dict, row_id: str) -> dict:
    return next(r for r in run["outputs"]["client"]["menu"] if r["row_id"] == row_id)


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_complete_and_reconciles(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    out = run["outputs"]
    assert out["estimate"]["method"] == "mixed"
    sfp = next(p for p in out["packages"] if p["method"] == "sfp_parametric")
    low, high = expected.size
    assert low <= Decimal(sfp["size_sfp"]) <= high
    assert low <= Decimal(out["estimate"]["size_sfp"]) <= high  # the whole in-scope list, the bottom-up R-id included
    assert out["benchmarks"]["decision"]["selected"] == expected.cohort
    assert tuple(sfp["r_ids"]) == expected.sfp_r_ids
    assert run["versions"]["methods_engine"] == "mm-1"

    trace = env.session.get(EngineRunTrace, _uuid(run))
    assert trace is not None
    assert reconcile_mixed(json.loads(trace.nodes_json), out) == []
    calc = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/calculations?limit=1"))
    assert calc["trace_status"] == "recorded" and calc["reconciliation"] == []

    data = FULL_SCOPE[name]()
    locators = json.loads(env.session.get(EngineRun, _uuid(run)).artifacts_json)["quote_locators"]
    assert set(locators) == {i.item_id for i in data.runs[0].items()}  # every quote resolves into the frozen snapshot


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_ledger_closed(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    shown = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}"))  # the JSON the UI coverage panel reads
    coverage = shown["outputs"]["coverage"]
    issues = coverage["issues"]
    assert [i for i in issues if i["code"] == "gap"] == []
    assert [i for i in issues if i["severity"] == "block"] == []
    owned = {c["coverage_key"] for c in coverage["cells"]}
    excluded = {i["coverage_key"] for i in issues if i["code"] == "excluded"}
    assert owned == expected.owned and excluded == expected.excluded and not owned & excluded

    catalog = load_catalog()
    lane = FULL_SCOPE[name]().estimate.lane
    assert coverage["lane"] == lane
    for key in catalog.lanes[lane].required:
        assert key in owned or key in excluded, f"lane {lane} requires {key}"
    # the taxonomy keys neither owned nor excluded are exactly the hand-listed ones, and the three sets partition it
    unclaimed = set(catalog.keys) - owned - excluded
    assert unclaimed == expected.not_in_lane
    assert owned | excluded | expected.not_in_lane == set(catalog.keys)
    assert len(owned) + len(excluded) + len(expected.not_in_lane) == len(catalog.keys)
    # each in-scope requirement is owned by exactly one functional package, at every functional key
    for r_id in (i.requirement.r_id for i in FULL_SCOPE[name]().requirements):
        for key in FUNCTIONAL:
            owners = {c["owner"] for c in coverage["cells"] if c["coverage_key"] == key and c["scope"] == r_id}
            assert len(owners) == 1, f"{key}@{r_id} owned by {owners}"


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_totals_hand_checked(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    out = run["outputs"]
    data = FULL_SCOPE[name]()
    ids = set(expected.sfp_r_ids)
    function_list = FunctionList(
        logical_files=[lf for lf in data.runs[0].logical_files if lf.primary_r_id in ids],
        elementary_processes=[ep for ep in data.runs[0].elementary_processes if ep.primary_r_id in ids])
    sfp_estimate = build_estimate([i.requirement for i in data.requirements if i.requirement.r_id in ids],
                                  function_list, data.classifications[0], registry(),
                                  EstimateOptions(development_type=data.estimate.development_type,
                                                  priced_state=data.maturity.state))
    prefix = {"isbsg_sar2010_t7_team_1_4": "pdr.t7.team_1_4", "isbsg_enh2021": "pdr.enh2021"}[expected.cohort]
    assert f"{prefix}.p50" in sfp_estimate.pdr.constant_ids
    by_id = {p["package_id"]: p for p in out["packages"]}
    assert Decimal(by_id["WP-001"]["base_hours"]) == sfp_estimate.base
    for package_id, hours in expected.package_bases.items():
        assert Decimal(by_id[package_id]["base_hours"]) == hours, package_id
    assert set(by_id) == {"WP-001", *expected.package_bases}
    assert Decimal(out["estimate"]["base_hours"]) == sfp_estimate.base + sum(expected.package_bases.values())
    # the displayed P50 is the base, rounded; every priced line is shown
    assert abs(Decimal(out["estimate"]["hours"]["P50"]) - Decimal(out["estimate"]["base_hours"])) <= Decimal("0.1")
    assert set(out["estimate"]["requirement_hours"]["P70"]) == {*expected.sfp_r_ids, *expected.package_bases}


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_offer_flow(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    offered, short = row(run, expected.offered_row), row(run, expected.short_row)
    assert offered["priced"] and offered["selectable"] and offered["recommended"] and offered["meets_target"]
    assert short["priced"] and short["selectable"] is False and short["advice"] == "Needs owner review before signature"
    shorts = [r["row_id"] for r in run["outputs"]["internal"]["rows"] if r.get("role_capacity_short")]
    assert shorts == [expected.short_row]  # exactly one row is short of a role
    assert next(r for r in run["outputs"]["internal"]["rows"] if r["row_id"] == expected.short_row)[
        "role_capacity_short"] == ["senior"]
    adopt(env, run)

    offer = ok(env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": expected.offered_row}))
    assert offer == {"run_id": run["id"], "row_id": expected.offered_row}
    status = ok(env.http.get(f"{env.base}/engine-offer"))
    assert status["stale_reason"] is None and "exception" not in status
    assert "exception_by_agent" not in {f["code"] for f in status["findings"]}

    refused = env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": expected.short_row})
    assert refused.status_code == 409 and "needs owner review: send exception_reason" in refused.text

    excepted = ok(env.http.put(f"{env.base}/engine-offer", headers=MCP, json={
        "run_id": run["id"], "row_id": expected.short_row,
        "exception_reason": "The client accepts a senior contractor for the busiest weeks."}))
    assert excepted["exception"]["channel"] == "mcp"
    status = ok(env.http.get(f"{env.base}/engine-offer"))
    assert status["offer"]["row_id"] == expected.short_row and status["exception"]["channel"] == "mcp"
    agent = [f for f in status["findings"] if f["code"] == "exception_by_agent"]
    assert [f["severity"] for f in agent] == ["warn"]  # R11: the agent may record it, and it is visible
    assert not [f for f in status["findings"] if f["severity"] == "block"]


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_checks(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    p50 = Decimal(run["outputs"]["estimate"]["hours"]["P50"])
    checks = f"{env.base}/engine-runs/{run['id']}/checks"
    independent = ok(env.http.post(checks, json=independent_check(p50)), 201)
    assert (independent["independence"], independent["status"]) == ("independent", "within_threshold")
    dependent = ok(env.http.post(checks, json=independent_check(
        p50, "1.40", authored_independently=False,
        shared_inputs=["requirements_baseline", "function_list", "primary_estimate"])), 201)
    assert (dependent["independence"], dependent["status"]) == ("dependent", "divergent")
    assert Decimal(dependent["divergence"]) > Decimal(dependent["threshold"]) == Decimal("0.15")

    findings = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/findings"))["findings"]
    held = [f for f in findings if f["code"] == "check_divergent_unreconciled"]
    assert [(f["severity"], f["ids"]) for f in held] == [("warn", [dependent["id"]])]

    ok(env.http.post(f"{env.base}/estimate-checks/{dependent['id']}/reconcile", json={
        "explanation": "The dependent check reused the primary function list and doubled the testing effort.",
        "action": "accept_primary"}), 201)
    states = {c["id"]: c["state"] for c in ok(env.http.get(checks))}
    assert states == {independent["id"]: "within_threshold", dependent["id"]: "reconciled"}

    shown = ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/findings"))
    by_code = {f["code"]: f for f in shown["findings"]}
    assert set(by_code) == {"unverified_constants", "judgment_packages", "coverage_excluded"}
    assert not [f for f in shown["findings"] if f["severity"] == "block"]
    assert by_code["judgment_packages"]["ids"] == list(expected.judged)
    assert by_code["coverage_excluded"]["ids"] == sorted(expected.excluded)
    assert by_code["unverified_constants"]["severity"] == "warn"


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_pricing_feeds_documents(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    adopt(env, run)
    ok(env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": expected.offered_row}))
    env.session.refresh(env.proposal)
    view = engine_offer_view(env.session, env.proposal)
    assert view is not None and view.run_id == run["id"] and view.row["row_id"] == expected.offered_row
    amounts = view.row["milestone_amounts"]
    assert list(amounts) == [m["id"] for m in view.milestones]
    assert sum((Decimal(a) for a in amounts.values()), Decimal(0)) == Decimal(view.row["fee"])
    assert view.uses_premium is False

    client = run["outputs"]["client"]
    titles = {r["r_id"]: r["title"] for r in client["requirements"]}
    data = FULL_SCOPE[name]()
    for package in data.packages:
        if package.method != "sfp_parametric":
            assert titles[package.package_id] == package.title  # package lines are priced under their titles (P3)
    for item in data.requirements:
        if item.requirement.r_id in expected.sfp_r_ids:
            assert titles[item.requirement.r_id] == item.title

    block = render.standard_pricing(view, {}, payment_terms_text(env.session, env.proposal))
    assert render.money(view.row["fee"]) in block
    for package in data.packages:
        if package.method != "sfp_parametric":
            assert package.title in block, f"{package.title} is missing from the pricing block"
    for word in ("margin", "markup", "labor cost", "delivery cost"):
        assert word not in block.lower()


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_economics_internal_only(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    economics = {e["row_id"]: e for e in run["outputs"]["internal"]["economics"]}
    priced = [r["row_id"] for r in run["outputs"]["client"]["menu"] if r["priced"]]
    assert list(economics) == priced
    for row_id, e in economics.items():
        assert e["status"] == "calculated", (row_id, e["reason"])
        assert (e["external_total"], e["allowances_total"]) == (expected.external, expected.allowances)
        price, cost = Decimal(e["price"]), Decimal(e["delivery_cost"])
        assert cost == Decimal(e["labor"]["total"]) + Decimal(expected.external) + Decimal(expected.allowances)
        assert Decimal(e["margin"]) == ((price - cost) / price).quantize(Decimal("0.0001"))
        assert Decimal(e["markup"]) == ((price - cost) / cost).quantize(Decimal("0.0001"))
        assert {r: Decimal(v["rate"]) for r, v in e["labor"]["by_role"].items()} == {
            r: Decimal(RATES[r]) for r in e["labor"]["by_role"]}
    assert run["outputs"]["internal"]["correlated_diagnostic"]["independence"] == "correlated_diagnostic"

    views = [run["outputs"]["client"], ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/client-view"))]
    for view in views:
        dumped = json.dumps(view).lower()
        for word in INTERNAL_WORDS:
            assert word not in dumped, f"the client view carries {word!r}"
    assert views[0] == views[1]


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_replay_reproduced(env, name):
    run = bound_run(env, name)
    assert ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/verify"))["status"] == "intact"
    replay = ok(env.http.post(f"{env.base}/engine-runs/{run['id']}/replay"))
    assert replay["status"] == "reproduced", replay
    assert replay["recorded_sha256"] == replay["replayed_sha256"] == run["outputs_sha256"]


@pytest.mark.parametrize("name", ENGAGEMENTS)
def test_full_scope_tamper_detected(env, name):
    expected = EXPECTED[name]
    run = bound_run(env, name)
    adopt(env, run)
    ok(env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": expected.offered_row}))

    outputs = dict(run["outputs"])
    outputs["estimate"] = {**outputs["estimate"], "hours": {**outputs["estimate"]["hours"], "P70": "1"}}
    env.session.connection().execute(text("UPDATE engine_run SET outputs_json = :o WHERE id = :i"),
                                     {"o": json.dumps(outputs), "i": _uuid(run).hex})
    env.session.commit()
    env.session.expire_all()

    assert ok(env.http.get(f"{env.base}/engine-runs/{run['id']}/verify"))["status"] == "altered"
    status = ok(env.http.get(f"{env.base}/engine-offer"))
    assert "altered" in status["stale_reason"]
    assert "payload_altered" in {f["code"] for f in status["findings"] if f["severity"] == "block"}
    refused = env.http.put(f"{env.base}/engine-offer", json={"run_id": run["id"], "row_id": expected.offered_row})
    assert refused.status_code == 409 and "altered" in refused.text
    assert ok(env.http.post(f"{env.base}/engine-runs/{run['id']}/replay"))["status"] != "reproduced"
