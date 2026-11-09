"""Evidence findings for an engine run, shown when it is offered (observe mode: only ``block`` stops an offer)."""

import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Literal

import yaml
from sqlmodel import Session

from app.estimation.canonical import sha256_of
from app.estimation.registry import registry
from app.estimation.trace import CalculationNode, reconcile
from app.models.engine_run import EngineRun
from app.models.estimation_evidence import EngineRunTrace
from app.services.engine_runs.schemas import AdoptRun, EngineRunInput
from app.services.estimation_evidence.replay import verify_run


@dataclass
class Finding:
    code: str
    severity: Literal["block", "warn", "info"]
    message: str
    ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _constant_registry(session: Session, run: EngineRun):
    """(registry, note): the run's archived constants when it has them, else the live ones (said in the message)."""
    if run.schema_version >= 2 and run.artifacts_json:
        from app.services.estimation_evidence.artifacts import registry_from_artifacts

        try:
            return registry_from_artifacts(session, json.loads(run.artifacts_json)), ""
        except LookupError:
            return registry(), " (read from the live constants registry: this run's archived constants are missing)"
        except (TypeError, ValueError, AttributeError, yaml.YAMLError):  # RegistryError is a ValueError
            return registry(), " (read from the live constants registry: this run's archived constants do not load)"
    return registry(), " (read from the live constants registry: this run's constants were not archived)"


def load_trace(trace: EngineRunTrace) -> tuple[list[dict] | None, str | None]:
    """(nodes, None) when the stored trace parses, validates and matches its recorded sha256; else (None, reason)."""
    try:
        nodes = json.loads(trace.nodes_json)
    except ValueError:
        return None, "the stored trace is not valid JSON"
    try:
        digest = sha256_of(nodes)
    except (TypeError, ValueError):
        return None, "the stored trace cannot be canonicalised"
    if digest != trace.sha256:
        return None, "the stored trace no longer matches its recorded sha256"
    if not isinstance(nodes, list):
        return None, "the stored trace is not a list of nodes"
    try:
        for node in nodes:
            CalculationNode.model_validate(node)
            for value in (node["output"], node.get("display")):
                if value is not None:
                    Decimal(value["value"])
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:  # InvalidOperation is an ArithmeticError
        return None, f"a stored trace node is malformed ({type(exc).__name__})"
    return nodes, None


def _cell(issue: dict) -> str:
    key, scope = issue.get("coverage_key"), issue.get("scope")
    if key is None:
        return str(scope)
    return key if scope in (None, "*") else f"{key}@{scope}"


def _issue_finding(code: str, severity: str, issues: list[dict], what: str) -> Finding:
    ids = sorted({_cell(i) for i in issues})
    return Finding(code, severity, f"{len(ids)} coverage cell(s) {what}: {issues[0].get('message', '')}", ids)


def _method_findings(session: Session, run: EngineRun) -> list[Finding]:
    """Coverage, method and check findings (Phase 2). A run without a coverage ledger is a legacy-path run."""
    from app.services.estimation_evidence.checks import list_checks  # checks imports the run service, which imports this

    outputs = run.outputs or {}
    found: list[Finding] = []
    coverage = outputs.get("coverage")
    if coverage is None:
        if run.schema_version >= 2:
            found.append(Finding("no_coverage_ledger", "info",
                                 "The run has no work packages, so no coverage ledger records who owns each part of the scope."))
        return found
    issues = [i for i in coverage.get("issues", []) if isinstance(i, dict)]
    for code, severity, what in (("gap", "warn", "have no owner or exclusion"),
                                 ("incremental_overlap", "warn", "are owned by more than one package"),
                                 ("excluded", "info", "are excluded from the quote")):
        matching = [i for i in issues if i.get("code") == code]
        if matching:
            name = "coverage_" + code if code != "incremental_overlap" else code
            found.append(_issue_finding(name, severity, matching, what))
    packages = [p for p in outputs.get("packages", []) if isinstance(p, dict)]
    judged = [p["package_id"] for p in packages
              if p.get("evidence_status") == "judgment" and p.get("method") != "sfp_parametric"]
    if judged:
        found.append(Finding("judgment_packages", "warn",
                             f"{len(judged)} work package(s) rest on judgment, not on measured or published evidence.",
                             judged))
    unreviewed = [(p.get("package_id"), w) for p in packages for w in p.get("warnings", []) if "not reviewed" in w]
    if unreviewed:
        found.append(Finding("analogy_unreviewed_actuals", "warn",
                             f"{len(unreviewed)} analogy comparable(s) use actual effort that has not been reviewed: "
                             f"{unreviewed[0][1]}", sorted({str(pid) for pid, _ in unreviewed})))
    if (outputs.get("estimate") or {}).get("method") == "mixed":
        checks = list_checks(session, run.proposal_id, run.id)
        if not checks:
            found.append(Finding("no_independent_check", "info", "No independent check has been recorded for this run."))
        divergent = [c["id"] for c in checks if c["state"] == "divergent_unreconciled"]
        if divergent:
            found.append(Finding("check_divergent_unreconciled", "warn",
                                 "commitment is held until the divergence is reconciled (spec 9.3); Phase 4 enforces this",
                                 divergent))
        by_agent = [c["id"] for c in checks if c.get("channel") == "mcp"]
        if by_agent:
            found.append(Finding("check_recorded_by_agent", "warn",
                                 "An independent check was recorded by an agent over MCP; its independence is "
                                 "self-attested, not confirmed by the owner.", by_agent))
        reconciled_by_agent = [c["id"] for c in checks if (c.get("latest_reconciliation") or {}).get("channel") == "mcp"]
        if reconciled_by_agent:
            found.append(Finding("check_reconciled_by_agent", "warn",
                                 "A check divergence was reconciled by an agent over MCP, not confirmed by the owner.",
                                 reconciled_by_agent))
        rows = ((outputs.get("internal") or {}).get("economics")) or []
        uncalculated = [r for r in rows if isinstance(r, dict) and r.get("status") == "not_calculated"]
        if uncalculated:
            found.append(Finding("labor_cost_not_calculated", "info",
                                 f"Labor cost and margin are not calculated: {uncalculated[0].get('reason')}",
                                 [str(r.get("row_id")) for r in uncalculated]))
    return found


def _phase3_findings(inputs: EngineRunInput | None, outputs: dict) -> list[Finding]:
    found: list[Finding] = []
    ai = outputs.get("ai")
    if isinstance(ai, dict):
        adjustments = [item for item in ai.get("adjustments", []) if isinstance(item, dict)]
        if ai.get("use_status") == "scenario_only":
            ids = sorted({str(item.get("assumption_id")) for item in adjustments
                          if item.get("use_status") == "scenario_only" and item.get("assumption_id")})
            found.append(Finding(
                "ai_scenario_only", "warn",
                "AI adjustments are scenario-only; ordinary affected capacity rows need owner review and the existing "
                "explicit offer exception. Sensitivity comparison runs remain non-offerable.",
                ids,
            ))
        unknown = sorted({str(item.get("assumption_id")) for item in adjustments
                          if any("Benchmark AI inclusion is unknown" in warning
                                 for warning in item.get("warnings", [])) and item.get("assumption_id")})
        if unknown:
            found.append(Finding(
                "benchmark_ai_inclusion_unknown", "warn",
                "The benchmark's AI inclusion is unknown, so the adjustment cannot be treated as an approved "
                "incremental person-hour saving.",
                unknown,
            ))
    if inputs is not None and inputs.ai is not None:
        oversight: dict[str, set[str]] = {
            "source_included": set(), "package": set(), "not_applicable": set(),
        }
        for application in inputs.ai.applications:
            for entry in application.oversight:
                identifier = entry.package_id if entry.disposition == "package" else f"{application.assumption_id}:{entry.key}"
                oversight[entry.disposition].add(identifier)
        messages = {
            "source_included": "AI oversight is included in the stated source measurement boundary and is not added again.",
            "package": "AI oversight is owned by the named work packages and counted once.",
            "not_applicable": "AI oversight is marked not applicable; the rationale remains in the immutable run inputs.",
        }
        for disposition, ids in oversight.items():
            if ids:
                found.append(Finding(f"ai_oversight_{disposition}", "info", messages[disposition], sorted(ids)))

    risk = outputs.get("risk")
    if isinstance(risk, dict):
        if risk.get("converged") is False:
            convergence = risk.get("convergence") or {}
            found.append(Finding(
                "simulation_not_converged", "warn",
                "Monte Carlo batch quantiles did not meet the provisional convergence threshold "
                f"{convergence.get('threshold')}; rows remain scenario-only and trials were not increased silently.",
            ))
        model = risk.get("model") or {}
        events = [item for item in model.get("events", []) if isinstance(item, dict)]
        event_ids = {str(item.get("risk_id")) for item in events if item.get("risk_id")}
        covered = {str(risk_id) for allowance in model.get("allowances", []) if isinstance(allowance, dict)
                   for risk_id in allowance.get("risk_ids", [])}
        duplicates = sorted(event_ids & covered)
        unknown = sorted({str(item.get("risk_id")) for item in events
                          if item.get("overlap") == "unknown" and item.get("risk_id")})
        if duplicates:
            found.append(Finding(
                "duplicate_contingency", "block",
                "A risk event and an allowance cover the same risk; duplicate contingency invalidates the calculation.",
                duplicates,
            ))
        elif unknown:
            found.append(Finding(
                "duplicate_contingency", "warn",
                "Risk overlap with the baseline or allowances is unknown; possible duplicate contingency remains "
                "scenario-only pending review.",
                unknown,
            ))

    incomplete_compute = [budget for budget in (outputs.get("internal") or {}).get("compute", [])
                          if isinstance(budget, dict) and budget.get("status") == "not_calculated"]
    if incomplete_compute:
        reasons = [f"{budget.get('purpose')}: {reason}" for budget in incomplete_compute
                   for reason in budget.get("reasons", [])]
        found.append(Finding(
            "compute_not_calculated", "info",
            "Compute budget totals are not calculated; missing quantities or prices are not treated as zero. "
            + ("; ".join(reasons) or "See the internal compute reasons."),
            sorted({str(budget.get("purpose")) for budget in incomplete_compute}),
        ))

    scenario = outputs.get("scenario")
    if isinstance(scenario, dict):
        comparison_id = scenario.get("comparison_id")
        found.append(Finding(
            "sensitivity_scenario_only", "info",
            "This is an immutable sensitivity scenario. It cannot be adopted or offered, and an owner exception "
            "cannot waive that isolation.",
            [str(comparison_id)] if comparison_id else [],
        ))
    return found


def evidence_findings(session: Session, run: EngineRun, offer: dict | None = None) -> list[Finding]:
    """``offer`` is the offer being set (set_offer); by default the proposal's stored offer is read."""
    found: list[Finding] = []
    if verify_run(run).status == "altered":
        found.append(Finding("payload_altered", "block",
                             "The run's stored inputs or outputs no longer match their recorded hash; it cannot be offered."))
    try:
        hashed_inputs = EngineRunInput.model_validate_json(run.inputs_json)
    except ValueError:
        hashed_inputs = None
    # The hashed inputs are authoritative: run.baseline_id is SET NULL when a baseline is deleted.
    if hashed_inputs is None or hashed_inputs.baseline_id is None:
        found.append(Finding("no_baseline", "warn", "The run is not bound to a frozen requirements baseline."))
    if run.schema_version < 2 or run.legacy_evidence_status == "not_assessed":
        found.append(Finding("legacy_not_assessed", "info",
                             "The run predates evidence capture; its calculation trace and constants were not assessed."))
    trace = session.get(EngineRunTrace, run.id)
    nodes: list[dict] = []
    if trace is not None:
        loaded, problem = load_trace(trace)
        if loaded is None:
            found.append(Finding("trace_altered", "block",
                                 f"The calculation trace cannot be trusted: {problem}; the run cannot be offered."))
        else:
            nodes = loaded
    elif run.schema_version >= 2:
        try:
            trace_error = (json.loads(run.artifacts_json or "{}") or {}).get("trace_error")
        except (ValueError, AttributeError):
            trace_error = None
        found.append(Finding("trace_missing", "warn",
                             "The run has no calculation trace" + (f": {trace_error}" if trace_error else ".")))
    if nodes:
        reg, note = _constant_registry(session, run)
        weak: set[str] = set()
        for node in nodes:
            for item in node.get("inputs", []):
                constant_id = item.get("constant_id")
                if not constant_id:
                    continue
                try:
                    constant = reg.constant(constant_id)
                except (LookupError, KeyError, ValueError):  # an id the registry does not know is itself not verified
                    weak.add(constant_id)
                    continue
                if constant.verification == "unverified" or constant.open_item:
                    weak.add(constant_id)
        if weak:
            found.append(Finding("unverified_constants", "warn",
                                 f"{len(weak)} constant(s) read by this run are unverified or have an open item{note}.",
                                 sorted(weak)))
        problems = reconcile(nodes, run.outputs)
        if problems:
            found.append(Finding("trace_reconciliation", "block",
                                 "The calculation trace does not reconcile with the run outputs: " + "; ".join(problems[:5]),
                                 problems[:5]))
    adopt = hashed_inputs.adopt if hashed_inputs is not None else None
    if isinstance(adopt, AdoptRun):
        found.append(Finding("adopted_single_run", "warn",
                             f"Repeatability override: run {adopt.run} was adopted alone ({adopt.reason}). "
                             "Agreement is repeatability, not validation."))
    if offer is None:
        offer = run.proposal.engine_offer if run.proposal is not None else None
    exception = (offer or {}).get("exception") if (offer or {}).get("run_id") == str(run.id) else None
    if isinstance(exception, dict) and exception.get("channel") == "mcp":
        found.append(Finding("exception_by_agent", "warn",
                             "The owner-review exception was recorded by an agent over MCP, not confirmed by the owner."))
    found.extend(_method_findings(session, run))
    found.extend(_phase3_findings(hashed_inputs, run.outputs or {}))
    return found
