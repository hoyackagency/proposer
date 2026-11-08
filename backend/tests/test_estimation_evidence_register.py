"""Phase 0 artifacts: the evidence source register and the provisional Phase 1 policy."""

from __future__ import annotations

import pytest

from app.estimation.evidence import register as register_module
from app.estimation.evidence.register import SourceVersion, load_sources
from app.estimation.policy import load_policy
from app.estimation.registry import RegistryError, registry


def test_every_constant_source_id_is_registered():
    sources = load_sources()
    reg = registry()
    missing = sorted(
        {reg.constant(cid).source_id for cid in reg.ids() if reg.constant(cid).source_id} - set(sources)
    )
    assert missing == []


def test_spec_sources_are_registered():
    assert {f"S{n:02d}" for n in range(1, 13)} <= load_sources().keys()


def test_cui_record_keeps_the_version_caveat():
    cui = load_sources()["cui-2026"]
    assert "February 2025" in cui.edition
    assert cui.access_depth == "partial"


def test_isbsg_entries_state_the_redistribution_limit():
    isbsg = [s for sid, s in load_sources().items() if sid.startswith("isbsg-") or sid == "S05"]
    assert isbsg
    assert all("dataset redistribution not licensed" in s.usage_rights for s in isbsg)


def test_no_unretrieved_source_claims_review_or_a_date():
    for s in load_sources().values():
        assert isinstance(s, SourceVersion)
        if s.access_depth == "not_retrieved":
            assert s.review_status == "unreviewed"
            assert s.retrieved_on is None


def test_policy_is_observe_mode_and_provisional():
    policy = load_policy()
    assert policy.gate_mode == "observe"
    assert policy.purposes == ("indicative", "budget", "commitment")
    assert policy.actor_model == "unauthenticated_channel"
    assert policy.retention_note
    assert policy.decisions and all(d.status == "provisional" and d.rationale for d in policy.decisions)


def test_counting_edition_review_is_recorded_as_open():
    decision = {d.id: d for d in load_policy().decisions}["counting_edition"]
    assert "ifpug-sfp-pm-2.1" in decision.value
    assert decision.open_item


def test_unknown_and_missing_source_keys_are_refused(tmp_path):
    good = {
        "source_id": "x", "title": "t", "publisher": "p", "url": None, "edition": "e", "retrieved_on": None,
        "access_depth": "not_retrieved", "usage_rights": "u", "review_status": "unreviewed",
        "applicability_note": "n",
    }
    import yaml

    def write(entry):
        path = tmp_path / "s.yaml"
        path.write_text(yaml.safe_dump({"sources": [entry]}))
        return path

    assert register_module.load_sources(write(good))["x"].source_id == "x"
    with pytest.raises(RegistryError):
        register_module.load_sources(write({**good, "surprise": 1}))
    with pytest.raises(RegistryError):
        register_module.load_sources(write({k: v for k, v in good.items() if k != "title"}))
    with pytest.raises(RegistryError):
        register_module.load_sources(write({**good, "access_depth": "skimmed"}))
