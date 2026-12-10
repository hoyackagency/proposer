"""Repository evidence: whether a brownfield engagement may be priced beyond assessment (AC-13).

Only a confirmed or inventoried repository count and confirmed access are evidence; an estimate,
an extraction, an unknown or a missing driver never is.
"""
from decimal import Decimal

from app.offer_templates.contracts import QuantityInput
from app.offer_templates.software_development.config import (
    EngagementKind,
    SoftwareDevelopmentConfig,
)


def repository_evidence(config: SoftwareDevelopmentConfig, quantities: dict[str, QuantityInput]) -> bool:
    keys = {driver.key for driver in config.drivers}
    repos_key, access_key = config.assessment.repos_driver, config.assessment.access_flag
    if repos_key not in keys or access_key not in keys:
        return False
    repos, access = quantities.get(repos_key), quantities.get(access_key)
    if repos is None or access is None:
        return False
    return (
        repos.source in ("confirmed", "inventory") and repos.value is not None and repos.value > 0
        and access.source == "confirmed" and access.value == Decimal(1)
    )


def assessment_first(config: SoftwareDevelopmentConfig, kind: EngagementKind, quantities: dict[str, QuantityInput]) -> bool:
    return kind == "brownfield" and not repository_evidence(config, quantities)
