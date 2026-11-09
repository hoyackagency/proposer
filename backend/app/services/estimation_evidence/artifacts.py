"""Archive the constants, method and opt-in Phase 3 catalogs used by a run for replay (BOE-04)."""

import hashlib
import io
import os
import platform
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.estimation.ai.catalog_loader import AiCatalog, catalog_paths as ai_catalog_paths, load_ai_catalog
from app.estimation.compute.catalog_loader import (
    ComputePriceCatalog,
    catalog_paths as compute_catalog_paths,
    load_compute_prices,
)
from app.estimation.methods.catalog_loader import MethodCatalog, catalog_paths, load_catalog
from app.estimation.registry import Registry, default_paths, load_registry
from app.estimation.risk.catalog_loader import RiskPolicy, catalog_paths as risk_catalog_paths, load_risk_policy
from app.models.estimation_evidence import EstimationArtifact

_BACKEND_ROOT = Path(__file__).resolve().parents[3]
PRECISION = {"formula": 50, "result": 28, "rounding": "ROUND_HALF_EVEN"}


def _store(session: Session, name: str, content: bytes) -> str:
    sha = hashlib.sha256(content).hexdigest()
    if session.get(EstimationArtifact, sha) is None:
        try:
            with session.begin_nested():
                session.add(EstimationArtifact(sha256=sha, name=name, content=content))
        except IntegrityError:  # a concurrent run archived the same bytes first
            pass
    return sha


def archive_constants(session: Session) -> list[dict]:
    files = [{"name": p.name, "sha256": _store(session, p.name, p.read_bytes())} for p in default_paths()]
    return sorted(files, key=lambda f: f["name"])


def archive_catalog(session: Session) -> list[dict]:
    files = [{"name": p.name, "sha256": _store(session, p.name, p.read_bytes())} for p in catalog_paths()]
    return sorted(files, key=lambda f: f["name"])


def _archive_paths(session: Session, paths) -> list[dict]:
    files = [{"name": p.name, "sha256": _store(session, p.name, p.read_bytes())} for p in paths]
    return sorted(files, key=lambda f: f["name"])


def archive_phase3_catalogs(session: Session) -> dict[str, list[dict]]:
    return {
        "ai_files": _archive_paths(session, ai_catalog_paths()),
        "risk_files": _archive_paths(session, risk_catalog_paths()),
        "compute_price_files": _archive_paths(session, compute_catalog_paths()),
    }


def _uv_lock_sha256() -> str | None:
    try:
        return hashlib.sha256((_BACKEND_ROOT / "uv.lock").read_bytes()).hexdigest()
    except OSError:
        return None


def artifact_manifest(session: Session, phase3: bool = False) -> dict:
    from app.services.engine_runs.service import ENGINE_VERSION, PLAN_VERSION  # service imports this module

    manifest = {
        "files": archive_constants(session),
        "method_files": archive_catalog(session),
        "engine_version": ENGINE_VERSION,
        "plan_version": PLAN_VERSION,
        "git_commit": os.environ.get("PROPOSER_GIT_COMMIT", "unknown"),
        "python": platform.python_version(),
        "uv_lock_sha256": _uv_lock_sha256(),
        "precision": dict(PRECISION),
    }
    if phase3:
        manifest.update(archive_phase3_catalogs(session))
    return manifest


class _ArchivedFile:
    """The two members of a Path the registry loader uses."""

    def __init__(self, name: str, content: bytes):
        self.name = name
        self._content = content

    def read_text(self, encoding: str = "utf-8") -> str:
        # Path.read_text translates \r\n and \r to \n (universal newlines); match it exactly.
        return io.TextIOWrapper(io.BytesIO(self._content), encoding=encoding).read()

    def __str__(self) -> str:
        return self.name


def registry_from_artifacts(session: Session, manifest: dict[str, Any]) -> Registry:
    paths = []
    for entry in manifest["files"]:
        row = session.get(EstimationArtifact, entry["sha256"])
        if row is None:
            raise LookupError(f"archived constants file {entry['name']} ({entry['sha256']}) is missing")
        paths.append(_ArchivedFile(entry["name"], row.content))
    return load_registry(paths)


def catalog_from_artifacts(session: Session, manifest: dict[str, Any]) -> MethodCatalog:
    paths = []
    for entry in manifest["method_files"]:
        row = session.get(EstimationArtifact, entry["sha256"])
        if row is None:
            raise LookupError(f"archived catalog file {entry['name']} ({entry['sha256']}) is missing")
        paths.append(_ArchivedFile(entry["name"], row.content))
    return load_catalog(paths)


def _phase3_from_artifacts(session: Session, manifest: dict[str, Any], key: str, loader):
    paths = []
    for entry in manifest[key]:
        row = session.get(EstimationArtifact, entry["sha256"])
        if row is None:
            raise LookupError(f"archived Phase 3 catalog file {entry['name']} ({entry['sha256']}) is missing")
        paths.append(_ArchivedFile(entry["name"], row.content))
    return loader(paths)


def ai_from_artifacts(session: Session, manifest: dict[str, Any]) -> AiCatalog:
    return _phase3_from_artifacts(session, manifest, "ai_files", load_ai_catalog)


def risk_from_artifacts(session: Session, manifest: dict[str, Any]) -> RiskPolicy:
    return _phase3_from_artifacts(session, manifest, "risk_files", load_risk_policy)


def compute_prices_from_artifacts(session: Session, manifest: dict[str, Any]) -> ComputePriceCatalog:
    return _phase3_from_artifacts(session, manifest, "compute_price_files", load_compute_prices)
