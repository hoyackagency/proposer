"""Evidence findings for an engine run, shown when it is offered (observe mode: only ``block`` stops an offer)."""

import json
from dataclasses import asdict, dataclass, field
from typing import Literal

from sqlmodel import Session

from app.estimation.registry import registry
from app.estimation.trace import reconcile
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
        except (TypeError, ValueError):
            pass
    return registry(), " (read from the live constants registry: this run's constants were not archived)"


def evidence_findings(session: Session, run: EngineRun) -> list[Finding]:
    found: list[Finding] = []
    if verify_run(run).status == "altered":
        found.append(Finding("payload_altered", "block",
                             "The run's stored inputs or outputs no longer match their recorded hash; it cannot be offered."))
    if run.baseline_id is None:
        found.append(Finding("no_baseline", "warn", "The run is not bound to a frozen requirements baseline."))
    if run.schema_version < 2 or run.legacy_evidence_status == "not_assessed":
        found.append(Finding("legacy_not_assessed", "info",
                             "The run predates evidence capture; its calculation trace and constants were not assessed."))
    trace = session.get(EngineRunTrace, run.id)
    nodes = json.loads(trace.nodes_json) if trace is not None else []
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
    try:
        adopt = EngineRunInput.model_validate_json(run.inputs_json).adopt
    except ValueError:
        adopt = None
    if isinstance(adopt, AdoptRun):
        found.append(Finding("adopted_single_run", "warn",
                             f"Repeatability override: run {adopt.run} was adopted alone ({adopt.reason}). "
                             "Agreement is repeatability, not validation."))
    return found
