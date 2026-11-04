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
    return found
