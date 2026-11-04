"""Calculation trace (BOE-05): node contract, evidence propagation, reconciliation and persistence."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.engine.estimate import EstimateOptions, build_estimate
from app.estimation.engine.schemas import ElementaryProcess, FunctionList, ItemClassification, LogicalFile, Requirement
from app.estimation.registry import Registry, registry
from app.estimation.trace import CalculationNode, build_trace, reconcile
from app.models import Client, EngineRunTrace, Proposal
from app.services.engine_runs import pipeline, service
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import CapacitySettings, EngineRunInput, EstimateSettings, Maturity, RequirementInput
from tests.engine_run_fixtures import lmi_available, lmi_input, synthetic_input
from tests.estimation_fixtures import appendix_b

FIXTURE = Path(__file__).parent / "fixtures" / "estimation" / "synthetic_outputs.json"
ACTIVITIES = ("plan", "specify", "design", "build", "test", "implement")
AI_ACTIVITIES = ("specify", "design", "build")


def by_id(trace) -> dict[str, dict]:
    return {n["node_id"]: n for n in trace}


def out(node: dict) -> Decimal:
    return Decimal(node["output"]["value"])


# --- reconciliation --------------------------------------------------------------------------------------------

def test_trace_reconciles_with_outputs():
    result = run_engines(synthetic_input())
    assert result.status == "complete" and result.trace
    assert reconcile(result.trace, result.outputs) == []
    # the nodes round-trip through the contract model
    assert all(CalculationNode.model_validate(n).node_id == n["node_id"] for n in result.trace)


@pytest.mark.skipif(not lmi_available(), reason="LMI mechanics are gitignored local docs")
def test_trace_reconciles_with_outputs_lmi():
    result = run_engines(lmi_input())
    assert result.trace
    assert reconcile(result.trace, result.outputs) == []
    sizes = [n for n in result.trace if n["node_id"].startswith("size.item.")]
    assert sizes and all(n["inputs"][0]["assertion_id"] == "identification.run-3" for n in sizes)


def test_reconcile_names_the_node_and_both_values():
    result = run_engines(synthetic_input())
    broken = [dict(n) for n in result.trace]
    for n in broken:
        if n["node_id"] == "effort.base_total":
            n["output"] = {"value": "0.5", "unit": "person_hour"}
    problems = reconcile(broken, result.outputs)
    assert problems and all("effort.base_total" in p for p in problems)
    assert any("1096.5256" in p and "= 0.5" in p for p in problems)


def test_trace_does_not_change_outputs():
    result = run_engines(synthetic_input())
    assert result.trace is not None
    assert canonical_json(result.outputs) == FIXTURE.read_text(encoding="utf-8")


def test_no_trace_when_the_run_stops_before_the_estimate():
    stopped = run_engines(synthetic_input().model_copy(update={"classifications": [[], [], []]}))
    assert stopped.status == "needs_review" and stopped.trace is None and stopped.trace_error is None


# --- hand-computed small case -------------------------------------------------------------------------------------

def small_input() -> EngineRunInput:
    """One requirement, one ILF and four EIs (new development, maturity rc).

    One EP and one ILF size 4.6 + 7.0 = 11.6 SFP, below pdr.t7.valid_min (25), which has no table: four EPs make
    4 x 4.6 + 7.0 = 25.4 SFP, just above it."""
    quote = "The client said so."
    ilf = LogicalFile(lf_id="ILF1", name="orders", kind="ILF", r_ids=["R-001"], quote=quote, provenance="client_stated")
    names = ["create order", "amend order", "cancel order", "approve order"]
    eps = [ElementaryProcess(ep_id=f"EP{i}", name=names[i - 1], subtype="EI", maintains=["ILF1"], r_ids=["R-001"],
                             quote=quote, provenance="client_stated") for i in range(1, 5)]
    fl = FunctionList(logical_files=[ilf], elementary_processes=eps)
    classes = [ItemClassification(item_id=i, ai_activity_class="feature_code", complexity="nominal")
               for i in ("ILF1", "EP1", "EP2", "EP3", "EP4")]
    return EngineRunInput(
        requirements=[RequirementInput(requirement=Requirement(r_id="R-001", provenance="client_stated"), title="Orders")],
        runs=[fl] * 3,
        classifications=[classes] * 3,
        maturity=Maturity(state="rc", evidence="Signed requirements.", sources=["test"]),
        estimate=EstimateSettings(),
        capacity=CapacitySettings(start_date=date(2026, 11, 2), paces=[Decimal("30")], resources_min=1, resources_max=1),
    )


def test_hand_computed_small_case():
    reg = registry()
    result = run_engines(small_input())
    assert result.status == "complete", result.reason
    nodes = by_id(result.trace)
    w_ep, w_lf, p50 = reg["sfp.weight.ep"], reg["sfp.weight.lf"], reg["pdr.t7.team_1_4.p50"]

    # 6.2: baseline effort = functional size x PDR, per item
    assert nodes["size.item.EP1"]["output"]["value"] == str(w_ep)
    assert nodes["size.item.ILF1"]["output"]["value"] == str(w_lf)
    assert out(nodes["size.total"]) == 4 * w_ep + w_lf == Decimal("25.4")
    assert out(nodes["pdr.selected"]) == p50
    assert out(nodes["effort.item.EP1.level1"]) == w_ep * p50
    assert out(nodes["effort.item.ILF1.level1"]) == w_lf * p50

    # activity split: level1 x ratio_a / sum(ratios); the AI cut is baseline x r on specify, design, build
    ratios = {a: reg[f"activity.new.{a}"] for a in ACTIVITIES}
    ratio_sum = sum(ratios.values(), Decimal(0))
    vintage = reg.constant("pdr.t7.team_1_4.p50").extra["vintage_end"]
    r = reg["ai.r.anchor"] if Decimal(vintage) < reg["ai.vintage_cutoff_year"] else Decimal(0)
    expected_base = {}
    for item, weight in (("EP1", w_ep), ("EP2", w_ep), ("EP3", w_ep), ("EP4", w_ep), ("ILF1", w_lf)):
        level1 = weight * p50
        adjusted = {}
        for a in ACTIVITIES:
            split = level1 * ratios[a] / ratio_sum
            assert out(nodes[f"effort.item.{item}.{a}"]) == split
            cut = split * r if a in AI_ACTIVITIES else Decimal(0)
            if a in AI_ACTIVITIES:
                assert out(nodes[f"ai.item.{item}.{a}"]) == cut
            adjusted[a] = split - cut
        expected_base[item] = adjusted
        assert out(nodes[f"effort.item.{item}.base"]) == sum(adjusted.values(), Decimal(0))
    base_total = sum((sum(v.values(), Decimal(0)) for v in expected_base.values()), Decimal(0))
    tolerance = Decimal("1e-20")
    assert abs(out(nodes["effort.requirement.R-001.base"]) - base_total) < tolerance
    assert abs(out(nodes["effort.base_total"]) - base_total) < tolerance

    # 6.4 / 6.7.2: split lognormal, m_p = exp(z_p ln(high) / z90) for p >= 50; rc cone
    m70 = (reg["z.p70"] * reg["cone.rc.high"].ln() / reg["z.p90"]).exp()
    assert abs(out(nodes["uncertainty.multiplier.P70"]) - m70) < tolerance
    assert out(nodes["uncertainty.multiplier.P50"]) == 1
    assert abs(out(nodes["effort.total.P70"]) - base_total * m70) < Decimal("1e-18")
    # one requirement takes the whole allowance; its display is the rounded total
    assert abs(out(nodes["effort.requirement.R-001.P70"]) - base_total * m70) < Decimal("1e-18")
    quantum = reg["rounding.hours_quantum"]
    shown = (base_total * m70).quantize(quantum, rounding="ROUND_HALF_UP")
    assert Decimal(nodes["effort.requirement.R-001.P70"]["display"]["value"]) == shown
    assert Decimal(result.outputs["estimate"]["hours"]["P70"]) == shown

    # K-ROLE-MAP (all nominal, no cloud build): plan -> PM; specify + design -> senior; build + test -> engineer; implement -> DevOps
    def role(acts):
        return sum((expected_base[i][a] for i in expected_base for a in acts), Decimal(0))
    for name, acts in (("project_management", ["plan"]), ("senior", ["specify", "design"]),
                       ("engineer_qa", ["build", "test"]), ("devops", ["implement"])):
        assert abs(out(nodes[f"roles.{name}"]) - role(acts)) < tolerance

    # identification-derived inputs carry the adopted assertion and are inferred
    size_input = nodes["size.item.EP1"]["inputs"][0]
    assert size_input["constant_id"] == "sfp.weight.ep" and size_input["assertion_id"] == "identification.majority"
    assert nodes["size.item.EP1"]["evidence_status"] == "inferred"
    assert nodes["pdr.selected"]["evidence_status"] == "published"
    assert [i["constant_id"] for i in nodes["pdr.selected"]["inputs"] if i["constant_id"]] == [
        "pdr.t7.team_1_4.p25", "pdr.t7.team_1_4.p50", "pdr.t7.team_1_4.p75"]
    assert "rule 3" in nodes["pdr.selected"]["note"]
    assert reconcile(result.trace, result.outputs) == []


# --- AI reasons, evidence ---------------------------------------------------------------------------------------

def test_ai_node_records_reason_when_ineligible():
    nodes = by_id(run_engines(synthetic_input()).trace)
    for a in AI_ACTIVITIES:
        node = nodes[f"ai.item.EP-R-002-1.{a}"]  # rated CPLX High in the Appendix B fixture
        assert out(node) == 0 and node["note"] == "complexity_high"
        r_input = next(i for i in node["inputs"] if i["name"] == "r")
        assert r_input["value"] == "0" and r_input["constant_id"] is None
        assert node["use_status"] == "committed" and node["calibration_status"] == "not_validated"
    eligible = nodes["ai.item.EP-R-001-1.build"]
    r_input = next(i for i in eligible["inputs"] if i["name"] == "r")
    assert r_input["constant_id"] == "ai.r.anchor" and eligible["note"] is None and out(eligible) > 0


def _estimate(reg: Registry):
    requirements, function_list, classes = appendix_b()
    estimate = build_estimate(requirements, function_list, classes, reg, EstimateOptions(priced_state="apd"))
    return estimate, {c.item_id: c for c in classes}


def test_evidence_status_propagates_weakest():
    reg = registry()
    estimate, classes = _estimate(reg)
    nodes = {n.node_id: n for n in build_trace(estimate, reg, classes, "apd")}
    assert nodes["effort.base_total"].evidence_status == "inferred"  # sizes rest on the identification
    assert nodes["pdr.selected"].evidence_status == "published"
    # reclassify the PDR row's median as POLICY: the PDR node and everything derived from it become judgment
    selected = [i.constant_id for i in nodes["pdr.selected"].inputs if i.constant_id]
    constants = {cid: reg.constant(cid) for cid in reg.ids()}
    constants[selected[1]] = replace(constants[selected[1]], provenance_class="POLICY")
    policy_reg = Registry(constants)
    nodes = {n.node_id: n for n in build_trace(estimate, policy_reg, classes, "apd")}
    assert nodes["pdr.selected"].evidence_status == "judgment"
    assert nodes["effort.base_total"].evidence_status == "judgment"
    assert nodes["effort.requirement.R-001.base"].evidence_status == "judgment"
    assert nodes["size.total"].evidence_status == "inferred"  # upstream of the PDR: unaffected


def test_percentile_mapping_is_policy_judgment():
    """The cone-to-percentile mapping is Hoyack policy (spec 6.4): every multiplier and total P<p> is judgment."""
    reg = registry()
    estimate, classes = _estimate(reg)
    nodes = {n.node_id: n for n in build_trace(estimate, reg, classes, "apd")}
    for p in estimate.multipliers:
        multiplier = nodes[f"uncertainty.multiplier.P{p}"]
        mapping = next(i for i in multiplier.inputs if i.name == "percentile_mapping")
        assert mapping.value == "split_lognormal_cone.v1" and mapping.unit == "policy"
        assert mapping.constant_id is None and mapping.assertion_id == "policy.cone_percentile_mapping"
        assert multiplier.evidence_status == "judgment"
        assert nodes[f"effort.total.P{p}"].evidence_status == "judgment"
    assert nodes["effort.total.P70"].evidence_status == "judgment"
    assert nodes["effort.requirement.R-001.P70"].evidence_status == "judgment"
    assert "policy.cone_percentile_mapping" not in reg.ids()  # not a registry constant: constants_sha256 unchanged


def test_node_contract_is_strict():
    with pytest.raises(ValueError):
        CalculationNode.model_validate({"node_id": "x", "formula_id": "f", "inputs": [], "output": {"value": "1", "unit": "sfp"},
                                        "display": None, "evidence_status": "owner_judgment", "use_status": "committed",
                                        "calibration_status": "not_validated", "note": None})
    with pytest.raises(ValueError):
        CalculationNode.model_validate({"node_id": "x", "formula_id": "f", "inputs": [], "output": {"value": "1", "unit": "sfp"},
                                        "evidence_status": "inferred", "extra": 1})


# --- persistence ------------------------------------------------------------------------------------------------

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        client = Client(company_name="Acme")
        session.add(client); session.commit()
        proposal = Proposal(client_id=client.id, title="Acme build")
        session.add(proposal); session.commit(); session.refresh(proposal)
        yield session, proposal


def test_create_run_stores_the_trace(db):
    session, proposal = db
    run = service.create_run(session, proposal.id, synthetic_input())
    stored = session.get(EngineRunTrace, run.id)
    assert stored is not None
    nodes = json.loads(stored.nodes_json)
    assert stored.node_count == len(nodes) > 0
    assert stored.sha256 == sha256_of(nodes) and stored.nodes_json == canonical_json(nodes)
    assert reconcile(nodes, run.outputs) == []
    assert "trace_error" not in json.loads(run.artifacts_json)


def test_trace_error_is_a_warning_not_a_failure(db, monkeypatch):
    session, proposal = db
    golden = service.create_run(session, proposal.id, synthetic_input())

    def boom(*args, **kwargs):
        raise RuntimeError("trace exploded")

    monkeypatch.setattr(pipeline, "build_trace", boom)
    run = service.create_run(session, proposal.id, synthetic_input())
    assert run.status == golden.status == "complete"
    assert run.outputs_sha256 == golden.outputs_sha256
    assert "trace exploded" in json.loads(run.artifacts_json)["trace_error"]
    assert session.exec(select(EngineRunTrace).where(EngineRunTrace.run_id == run.id)).first() is None


def test_reconcile_tolerates_role_sum_rounding_on_a_larger_scope():
    """Each role is a sum over every item, so the roles-vs-base-total gap can exceed the role count in ulps (synthetic pilot)."""
    from tests.fixtures.estimation.pilots import feature_implementation

    result = run_engines(feature_implementation())
    assert result.status == "complete"
    assert reconcile(result.trace, result.outputs) == []


def test_vintage_guard_node_reads_the_policy_cutoff():
    """r = 0 under the vintage guard rests on the POLICY cutoff year: it is an input, and the node is judgment."""
    reg = registry()
    constants = {cid: reg.constant(cid) for cid in reg.ids()}
    constants["ai.vintage_cutoff_year"] = replace(constants["ai.vintage_cutoff_year"], value=Decimal("1990"))
    guard_reg = Registry(constants)
    estimate, classes = _estimate(guard_reg)
    guarded = [i for i in estimate.items if i.ai_reason == "vintage_guard"]
    assert guarded, "the lowered cutoff should put every item under the vintage guard"
    nodes = {n.node_id: n for n in build_trace(estimate, guard_reg, classes, "apd")}
    for a in AI_ACTIVITIES:
        node = nodes[f"ai.item.{guarded[0].item_id}.{a}"]
        cutoff = next(i for i in node.inputs if i.constant_id == "ai.vintage_cutoff_year")
        assert cutoff.value == "1990" and cutoff.unit == "year"
        assert node.note == "vintage_guard" and node.evidence_status == "judgment"
