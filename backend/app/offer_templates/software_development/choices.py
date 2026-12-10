"""The named choices a software development quote takes (engagement kind, planning tier, billing mode)."""
from dataclasses import dataclass
from typing import get_args

from app.offer_templates.contracts import Issue, QuoteRequest
from app.offer_templates.software_development.config import (
    BillingMode,
    EngagementKind,
    PlanningTier,
    SoftwareDevelopmentConfig,
)

_TIERS = get_args(PlanningTier)
_BILLING = get_args(BillingMode)
_DEFAULT_BILLING: BillingMode = "catalog_tier"
_KEYS = ("engagement_kind", "tier", "billing")


@dataclass(frozen=True)
class ResolvedChoices:
    kind: EngagementKind
    tier: PlanningTier | None  # None: the calculator chooses
    billing: BillingMode
    issues: list[Issue]

    @property
    def ok(self) -> bool:
        return not any(issue.severity == "error" for issue in self.issues)


def _issue(key: str, code: str, message: str, remediation: str) -> Issue:
    return Issue(path=f"choices/{key}", code=code, severity="error", message=message, remediation=remediation)


def resolve_choices(request: QuoteRequest, config: SoftwareDevelopmentConfig) -> ResolvedChoices:
    """An erroring choice falls back to its default, so a caller can still compute; it must treat the quote as invalid."""
    issues: list[Issue] = []
    kind: EngagementKind = config.default_engagement_kind
    tier: PlanningTier | None = None
    billing: BillingMode = _DEFAULT_BILLING
    for key in sorted(request.choices):
        value = request.choices[key]
        if key not in _KEYS:
            issues.append(_issue(key, "unknown_choice", f"This template takes no choice named '{key}'.", f"Remove choices/{key} from the request."))
        elif key == "engagement_kind":
            if value in config.engagement_kinds:
                kind = value  # type: ignore[assignment]
            else:
                issues.append(_issue(key, "choice_not_allowed", "This offering does not allow the engagement kind chosen.",
                                     f"Choose one of the engagement kinds the offering lists, or remove choices/{key}."))
        elif key == "tier":
            if value in _TIERS:
                tier = value  # type: ignore[assignment]
            else:
                issues.append(_issue(key, "unknown_choice", "The tier chosen is not one this template knows.",
                                     f"Choose one of {', '.join(_TIERS)}, or remove choices/{key}."))
        else:
            if value in _BILLING:
                billing = value  # type: ignore[assignment]
            else:
                issues.append(_issue(key, "unknown_choice", "The billing mode chosen is not one this template knows.",
                                     f"Choose one of {', '.join(_BILLING)}, or remove choices/{key}."))
    return ResolvedChoices(kind=kind, tier=tier, billing=billing, issues=issues)
