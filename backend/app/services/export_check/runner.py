# backend/app/services/export_check/runner.py
"""Run every registered check at its effective severity."""

from app.services.export_check.checks import REGISTRY
from app.services.export_check.extract import mark_contract_sections
from app.services.export_check.model import (
    CheckReport,
    ExportFacts,
    ExportText,
    Finding,
)

MAX_FINDINGS_PER_CHECK = 25


def run(text: ExportText, facts: ExportFacts, severities: dict[str, str] | None = None) -> CheckReport:
    text = mark_contract_sections(text, facts.contract_titles)
    overrides = severities or {}
    findings: list[Finding] = []
    for check_id, check in REGISTRY.items():
        severity = overrides.get(check_id, check.default)
        if severity == "off" or facts.format not in check.formats:
            continue
        hits = check.fn(text, facts)
        for hit in hits[:MAX_FINDINGS_PER_CHECK]:
            findings.append(Finding(id=check_id, severity=severity, section=hit.section, message=hit.message, excerpt=hit.excerpt))
        if len(hits) > MAX_FINDINGS_PER_CHECK:
            findings.append(Finding(id=check_id, severity=severity, section=hits[MAX_FINDINGS_PER_CHECK].section,
                                    message=f"...and {len(hits) - MAX_FINDINGS_PER_CHECK} more"))
    return CheckReport(format=facts.format, findings=findings)
