from decimal import Decimal as D

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.software_development.config import SoftwareDevelopmentConfig
from app.offer_templates.software_development.evidence import (
    assessment_first,
    repository_evidence,
)
from tests.sd_fixtures import hoyack_config, raw_config


def q(value, source):
    return QuantityInput(value=D(value) if value is not None else None, source=source)


def qs(repos=("3", "confirmed"), access=("1", "confirmed")):
    out = {}
    if repos:
        out["repos_or_locations"] = q(*repos)
    if access:
        out["repository_access"] = q(*access)
    return out


def test_confirmed_repos_and_access_is_evidence():
    config = hoyack_config()
    assert repository_evidence(config, qs())
    assert repository_evidence(config, qs(repos=("2", "inventory")))
    assert not assessment_first(config, "brownfield", qs())


def test_estimated_repo_count_is_not_evidence():
    config = hoyack_config()
    assert not repository_evidence(config, qs(repos=("3", "estimated")))
    assert not repository_evidence(config, qs(repos=("0", "confirmed")))
    assert assessment_first(config, "brownfield", qs(repos=("3", "estimated")))


def test_extracted_access_is_not_evidence():
    config = hoyack_config()
    assert not repository_evidence(config, qs(access=("1", "extracted")))
    assert not repository_evidence(config, qs(access=("0", "confirmed")))


def test_unknown_access_is_not_evidence():
    config = hoyack_config()
    assert not repository_evidence(config, qs(access=None))
    assert not repository_evidence(config, qs(access=(None, "unknown")))
    assert assessment_first(config, "brownfield", qs(access=None))


def test_greenfield_never_assessment_first():
    config = hoyack_config()
    assert not assessment_first(config, "greenfield", {})
    assert not assessment_first(config, "audit", {})


def test_config_without_access_flag_has_no_evidence():
    raw = raw_config(("greenfield",))
    raw["drivers"] = [d for d in raw["drivers"] if d["key"] != "repository_access"]
    stripped = SoftwareDevelopmentConfig.model_validate(raw)
    assert not repository_evidence(stripped, qs())
