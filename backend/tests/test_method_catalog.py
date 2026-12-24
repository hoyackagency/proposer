import shutil

import pytest
import yaml
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel

from app.core.db import make_engine
from app.estimation.methods.catalog_loader import CatalogError, catalog_paths, load_catalog
from app.estimation.registry import default_paths, registry
from app.services.engine_runs.service import constants_hash
from app.services.estimation_evidence import artifacts

# constants_hash() at 96fd408 (Phase 1 head); the catalogs must not change it.
CONSTANTS_SHA256_AT_96FD408 = "5e153fc0ffce4c6ab98193830832120caa0ea4e104837db0fff3f46b47d7e03f"


@pytest.fixture
def db():
    engine = make_engine("sqlite://", poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _copy(tmp_path):
    for path in catalog_paths():
        shutil.copy(str(path), tmp_path / path.name)
    return tmp_path


def _paths(folder):
    return sorted(folder.glob("*.yaml"))


def _edit(folder, name, change):
    target = folder / name
    data = yaml.safe_load(target.read_text())
    change(data)
    target.write_text(yaml.safe_dump(data, sort_keys=False))


def test_catalog_loads():
    catalog = load_catalog()
    assert catalog.policy.version == "methods.v1"
    assert catalog.version == "methods.v1+coverage.v1+cohorts.v2+conversions.v1"
    assert len(catalog.keys) == 23
    assert set(catalog.lanes) == {"software_implementation", "modernization_integration"}
    assert catalog.cohorts[0].includes[:2] == ("functional.plan", "functional.specify")
    assert catalog.conversions[("sfp", "ufp")].factor_constant == "sfp.ufp_factor"
    assert catalog.policy.decisions["check_divergence_threshold"].value == "0.15"


def test_unknown_key_in_catalog_rejected(tmp_path):
    folder = _copy(tmp_path)
    _edit(folder, "coverage.yaml", lambda d: d["keys"][0].update(extra="x"))
    with pytest.raises(CatalogError, match="extra"):
        load_catalog(_paths(folder))


def test_unknown_coverage_key_in_includes_rejected(tmp_path):
    folder = _copy(tmp_path)
    _edit(folder, "cohorts.yaml", lambda d: d["cohorts"][0]["includes"].append("delivery.nope"))
    with pytest.raises(CatalogError, match="delivery.nope"):
        load_catalog(_paths(folder))


def test_float_rejected(tmp_path):
    folder = _copy(tmp_path)
    _edit(folder, "policy.yaml", lambda d: d["decisions"][1].update(value=0.15))
    with pytest.raises(CatalogError, match="value"):
        load_catalog(_paths(folder))
    second = tmp_path / "second"
    second.mkdir()
    folder2 = _copy(second)
    _edit(folder2, "cohorts.yaml", lambda d: d["cohorts"][0].update(priority=1.5))
    with pytest.raises(CatalogError, match="priority"):
        load_catalog(_paths(folder2))


def test_missing_file_rejected(tmp_path):
    folder = _copy(tmp_path)
    (folder / "conversions.yaml").unlink()
    with pytest.raises(CatalogError, match="conversions"):
        load_catalog(_paths(folder))


def test_cohort_constants_exist():
    reg = registry()
    catalog = load_catalog()
    for cohort in catalog.cohorts:
        if cohort.constants_prefix is not None:
            for q in ("p25", "p50", "p75"):
                assert f"{cohort.constants_prefix}.{q}" in reg
        p50 = f"{cohort.constants_prefix}.p50" if cohort.constants_prefix else f"pdr.{cohort.cohort_id.removeprefix('isbsg_')}.s.p50"
        assert cohort.source_id == reg.constant(p50).source_id, cohort.cohort_id
        assert cohort.min_constant in reg
        assert cohort.max_constant in reg
        if not cohort.selectable:
            assert cohort.not_selectable_reason
    for conversion in catalog.conversions.values():
        assert conversion.factor_constant in reg


def test_lane_required_keys_known():
    catalog = load_catalog()
    for lane in catalog.lanes.values():
        assert set(lane.required) <= set(catalog.keys)
    assert set(catalog.lanes["software_implementation"].required) < set(
        catalog.lanes["modernization_integration"].required
    )


def test_catalog_outside_constants_registry():
    registry_names = {p.name for p in default_paths()}
    assert not registry_names & {p.name for p in catalog_paths()}
    assert constants_hash() == CONSTANTS_SHA256_AT_96FD408


def test_catalog_archive_roundtrip(db):
    manifest = {"method_files": artifacts.archive_catalog(db)}
    assert [f["name"] for f in manifest["method_files"]] == [p.name for p in catalog_paths()]
    assert artifacts.catalog_from_artifacts(db, manifest) == load_catalog()
    assert "method_files" in artifacts.artifact_manifest(db)


def test_missing_archived_catalog_file(db):
    manifest = {"method_files": [{"name": "cohorts.yaml", "sha256": "0" * 64}]}
    with pytest.raises(LookupError, match="cohorts.yaml"):
        artifacts.catalog_from_artifacts(db, manifest)
