"""Verify and replay stored engine runs from archived artifacts (BOE-04, NFR-02, NFR-03).

Replay never calls create_run or current_commercial: it re-runs the engines over the run's own stamped inputs.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

import yaml
from sqlmodel import Session

from app.estimation.canonical import canonical_json, sha256_of
from app.estimation.methods.economics import ECONOMICS_CURRENCY
from app.estimation.registry import registry
from app.models.engine_run import EngineRun
from app.services.engine_runs.pipeline import run_engines
from app.services.engine_runs.schemas import EngineRunInput
from app.services.estimation_evidence.artifacts import ArtifactIntegrityError
from app.services.pricing.sliding_rate import load_plan

MAX_DIFFERENCES = 50


@dataclass
class VerifyResult:
    status: Literal["intact", "altered", "legacy_unhashed"]
    mismatches: list[str] = field(default_factory=list)


@dataclass
class ReplayResult:
    status: Literal["reproduced", "differs", "not_replayable"]
    reason: str | None = None
    basis: Literal["archived_artifacts", "legacy_constants_hash_match"] | None = None
    recorded_sha256: str | None = None
    replayed_sha256: str | None = None
    differences: list[str] = field(default_factory=list)


# The constants before the published range of software estimates got its second source (17-15 section 2.4): the labels
# changed, not one value, so a run saved with them is still reproduced exactly.
SAME_VALUES_SHA256 = "31a2257c5a5322ed66d77ee3a8f673f2bfd87c4bd0a2d9f8f2dd19bd0f93560b"

def _matches(recorded: str, *payloads: str | None) -> bool:
    """True when the JSON payload(s) parse and hash to ``recorded``; a payload that no longer parses does not match."""
    try:
        values = [json.loads(p) if p is not None else None for p in payloads]
        if len(values) == 2:  # versions + artifacts (R10)
            from app.services.engine_runs.service import artifacts_hash

            return artifacts_hash(*values) == recorded
        return sha256_of(values[0]) == recorded
    except (TypeError, ValueError):  # JSONDecodeError and canonicalisation errors are ValueError / TypeError
        return False


def verify_run(run: EngineRun) -> VerifyResult:
    if run.inputs_sha256 is None or run.outputs_sha256 is None:
        return VerifyResult("legacy_unhashed")
    mismatches = []
    if not _matches(run.inputs_sha256, run.inputs_json):
        mismatches.append("inputs")
    if not _matches(run.outputs_sha256, run.outputs_json):
        mismatches.append("outputs")
    # Runs recorded before artifacts_sha256 existed keep the inputs/outputs check only.
    if run.artifacts_sha256 is not None and not _matches(run.artifacts_sha256, run.versions_json, run.artifacts_json):
        mismatches.append("artifacts")
    return VerifyResult("altered" if mismatches else "intact", mismatches)


def _diff(recorded: Any, replayed: Any, path: str, out: list[str]) -> None:
    if len(out) >= MAX_DIFFERENCES:
        return
    if isinstance(recorded, dict) and isinstance(replayed, dict):
        for key in sorted(set(recorded) | set(replayed)):
            _diff(recorded.get(key), replayed.get(key), f"{path}.{key}" if path else str(key), out)
            if len(out) >= MAX_DIFFERENCES:
                return
    elif isinstance(recorded, list) and isinstance(replayed, list):
        for i in range(max(len(recorded), len(replayed))):
            a = recorded[i] if i < len(recorded) else None
            b = replayed[i] if i < len(replayed) else None
            _diff(a, b, f"{path}[{i}]", out)
            if len(out) >= MAX_DIFFERENCES:
                return
    elif canonical_json(recorded) != canonical_json(replayed):
        out.append(path or "$")


def _not_replayable(reason: str) -> ReplayResult:
    return ReplayResult("not_replayable", reason=reason)


def replay_run(session: Session, proposal_id: UUID, run_id: UUID) -> ReplayResult:
    from app.services.engine_runs.service import ENGINE_VERSION, METHODS_ENGINE, SCENARIO_ENGINE, constants_hash, get_run

    run = get_run(session, proposal_id, run_id)
    if verify_run(run).status == "altered":
        return _not_replayable("payload altered")
    try:
        versions = json.loads(run.versions_json)
        manifest = json.loads(run.artifacts_json) if run.artifacts_json else {}
        recorded = json.loads(run.outputs_json)
    except ValueError:
        return _not_replayable("the run's stored versions, artifact manifest or outputs are not valid JSON")
    if not isinstance(versions, dict) or not isinstance(manifest, dict):
        return _not_replayable("the run's archived artifact manifest is missing or malformed")
    if versions.get("engine") != ENGINE_VERSION:
        commit = manifest.get("git_commit", "unknown")
        return _not_replayable(f"run used engine {versions.get('engine')}, current is {ENGINE_VERSION}; "
                               f"replay with the image built from {commit}")
    if run.schema_version >= 2:
        from app.services.estimation_evidence.artifacts import registry_from_artifacts

        from app.estimation.registry import RegistryError

        try:
            reg, basis = registry_from_artifacts(session, manifest), "archived_artifacts"
        except (KeyError, TypeError):  # KeyError is a LookupError: catch it first
            return _not_replayable("the run's archived artifact manifest is missing or malformed")
        except ArtifactIntegrityError as exc:
            return _not_replayable(str(exc))
        except LookupError as exc:
            return _not_replayable(str(exc))
        except (RegistryError, yaml.YAMLError, ValueError) as exc:
            return _not_replayable(f"the run's archived constants do not load: {type(exc).__name__}")
    elif versions.get("constants_sha256") in (constants_hash(), SAME_VALUES_SHA256):
        reg, basis = registry(), "legacy_constants_hash_match"
    else:
        return _not_replayable("legacy run: constants were not archived and have changed since")
    catalog = None
    if "methods_engine" in versions:  # a mixed run: its own archived method catalog, never the image's
        if versions["methods_engine"] != METHODS_ENGINE:
            commit = manifest.get("git_commit", "unknown")
            return _not_replayable(f"run used methods engine {versions['methods_engine']}, current is {METHODS_ENGINE}; "
                                   f"replay with the image built from {commit}")
        from app.services.estimation_evidence.artifacts import catalog_from_artifacts

        try:
            catalog = catalog_from_artifacts(session, manifest)
        except (KeyError, TypeError):  # KeyError is a LookupError: catch it first
            return _not_replayable("the run's archived artifact manifest is missing or malformed")
        except ArtifactIntegrityError as exc:
            return _not_replayable(str(exc))
        except LookupError as exc:
            return _not_replayable(str(exc))
        except (yaml.YAMLError, ValueError) as exc:  # CatalogError is a ValueError
            return _not_replayable(f"the run's archived method catalog does not load: {type(exc).__name__}")
    ai_catalog = risk_policy = compute_prices = None
    if "scenario_engine" in versions:
        if versions["scenario_engine"] != SCENARIO_ENGINE:
            commit = manifest.get("git_commit", "unknown")
            return _not_replayable(
                f"run used scenario engine {versions['scenario_engine']}, current is {SCENARIO_ENGINE}; "
                f"replay with the image built from {commit}"
            )
        from app.services.estimation_evidence.artifacts import (
            ai_from_artifacts, compute_prices_from_artifacts, risk_from_artifacts,
        )

        try:
            ai_catalog = ai_from_artifacts(session, manifest)
            risk_policy = risk_from_artifacts(session, manifest)
            compute_prices = compute_prices_from_artifacts(session, manifest)
        except (KeyError, TypeError):
            return _not_replayable("the run's archived Phase 3 artifact manifest is missing or malformed")
        except ArtifactIntegrityError as exc:
            return _not_replayable(str(exc))
        except LookupError as exc:
            return _not_replayable(str(exc))
        except (yaml.YAMLError, ValueError) as exc:
            return _not_replayable(f"the run's archived Phase 3 catalogs do not load: {type(exc).__name__}")
    try:
        inputs = EngineRunInput.model_validate_json(run.inputs_json)
    except ValueError:
        return _not_replayable("the run's stored inputs no longer validate")
    snapshot_text = snapshot_id = None
    economics_currency = ECONOMICS_CURRENCY
    # The hashed inputs are authoritative: run.baseline_id is SET NULL when a baseline is deleted.
    if inputs.baseline_id is not None or run.baseline_id is not None:
        from app.services.estimation_evidence.baselines import bound_snapshot, get_baseline

        if run.baseline_id != inputs.baseline_id:
            return _not_replayable(f"the run's baseline {inputs.baseline_id} is missing")
        try:
            baseline = get_baseline(session, proposal_id, inputs.baseline_id)
        except LookupError:
            return _not_replayable(f"the run's baseline {inputs.baseline_id} is missing")
        try:
            snap = bound_snapshot(session, baseline)  # the same re-hash checks as bind time
        except ValueError as exc:
            return _not_replayable(str(exc))
        snapshot_text, snapshot_id = snap.text, str(snap.id)
        economics_currency = baseline.currency
    result = run_engines(inputs, reg, load_plan(reg), snapshot=snapshot_text, snapshot_id=snapshot_id, catalog=catalog,
                         ai_catalog=ai_catalog, risk_policy=risk_policy, compute_prices=compute_prices,
                         economics_currency=economics_currency)
    recorded_sha, replayed_sha = sha256_of(recorded), sha256_of(result.outputs)
    if canonical_json(recorded) == canonical_json(result.outputs):
        return ReplayResult("reproduced", basis=basis, recorded_sha256=recorded_sha, replayed_sha256=replayed_sha)
    differences: list[str] = []
    _diff(recorded, json.loads(json.dumps(result.outputs)), "", differences)
    return ReplayResult("differs", basis=basis, recorded_sha256=recorded_sha, replayed_sha256=replayed_sha,
                        differences=differences)
