"""Which plan features a workspace has (phase 3, plan 09: D-04, BILL-12).

Adversarial AI review and graphical covers are Founder Edition features; a Sales Rep workspace has neither. MCP access
is in both plans (OD-2): spine migration 0031 took ``mcp_access`` off `starter`, so it is refused only where no plan is
in force (no subscription or trial, or one that ended) or a payment failed. Editing and exporting are for both plans
and never come here. The plans carry the answer as limit keys (spine migration 0023): ``adversarial_reviews`` and
``graphical_covers`` are 0 on `starter`; none of the three keys is on `founder` or on any older plan.

The rule, in one place: a feature is refused when the workspace's plan sets its key to 0, or when the plan in force is
`none` (no subscription, a canceled one, or a failed payment). A plan with no such key keeps the feature, as for every
plan limit: that is the internal workspace, enterprise, and the older `free` and `founders` plans (`founders` is the
lifetime plan of a few existing customers; `founder` is Founder Edition; neither has a feature key). An internal
workspace keeps every feature whatever its plan says, and so does an installation where sign-in is off.

The answer is read from the plan in force (app.core.auth.organization_entitlement, asked on every call, so a change of
plan applies to the next request) and never from the request: ``allows`` and ``require`` take a workspace and a
feature, nothing else. Work already admitted finishes when the plan changes; only the next request is judged again.

A refusal is HTTP 403 ``feature_not_in_plan``, or HTTP 402 ``payment_required`` when the plan is `none` because the
subscription's payment failed (the code the generation limits use), with a body the clients already read: ``{"detail":
{"code", "message", "feature", "plan", "plan_name"}}``.
"""

import logging
from uuid import UUID

from app.core import auth

LOG = logging.getLogger(__name__)

REVIEW = "adversarial_reviews"
COVERS = "graphical_covers"
MCP = "mcp_access"
NO_PLAN = "none"  # the plan key of a workspace with no plan in force
CODE = "feature_not_in_plan"
PAYMENT_REQUIRED = "payment_required"

# The feature, as the customer reads it, by its limit key (which is also the name this module takes).
FEATURES = {
    REVIEW: "Adversarial AI review",
    COVERS: "Graphical covers",
    MCP: "MCP access",
}

_malformed_logged = False  # a plan row with a limit that is not a whole number is said once per process


class FeatureNotInPlan(Exception):
    """The workspace's plan does not include the feature (HTTP 403, or 402 when a failed payment is why). Not a
    ValueError: a service that turns a ValueError into a 409 must not turn this one into one."""

    def __init__(self, feature: str, plan_key: str | None, plan_name: str | None, payment_failed: bool = False) -> None:
        self.feature, self.plan_key, self.plan_name, self.payment_failed = feature, plan_key, plan_name, payment_failed
        label = FEATURES[feature]
        if payment_failed:
            message = (f"Payment for this workspace's subscription has failed, so {label} is paused. Update the payment "
                       "method in Billing and it resumes once the payment is confirmed. Proposals already written can "
                       "still be read, edited and exported.")
        elif plan_key == NO_PLAN:
            message = f"This workspace has no plan that includes {label}. Choose a plan in Billing to use it."
        else:
            plan = f"the {plan_name} plan" if plan_name else "this workspace's plan"
            message = f"{label} is not included in {plan}. Upgrade the plan in Billing to use it."
        super().__init__(message)

    @property
    def status_code(self) -> int:
        return 402 if self.payment_failed else 403

    @property
    def code(self) -> str:
        return PAYMENT_REQUIRED if self.payment_failed else CODE

    def detail(self) -> dict:
        """The body of the refusal: a code a client can act on, the message, which feature, and the plan."""
        return {"code": self.code, "message": str(self), "feature": self.feature, "plan": self.plan_key,
                "plan_name": self.plan_name}


def _refusal(organization_id: UUID | None, feature: str) -> FeatureNotInPlan | None:
    """The refusal for the workspace, or None when its plan includes the feature. A database error propagates, as
    for every plan read; a limit that is not a whole number refuses (and is said once), never reads as "included"."""
    global _malformed_logged
    if feature not in FEATURES:
        raise KeyError(feature)
    if organization_id is None or auth.is_internal(organization_id):
        return None
    plan = auth.organization_entitlement(organization_id)
    if plan is None:  # sign-in is off, or `core` is older than plans: nothing sets a plan
        return None
    if plan.key == NO_PLAN:
        from app.services.generation_usage import PAYMENT_FAILED_STATUSES  # one list of the failed statuses

        status = getattr(plan, "subscription_status", None) or plan.status
        return FeatureNotInPlan(feature, plan.key, plan.name, payment_failed=status in PAYMENT_FAILED_STATUSES)
    try:
        refused = plan.limit(feature) == 0
    except ValueError:
        if not _malformed_logged:
            _malformed_logged = True
            LOG.warning("plan_features.malformed_limit: plan %s sets %s to something that is not a whole number; the "
                        "feature is refused until the plan row is fixed", plan.key, feature)
        refused = True
    return FeatureNotInPlan(feature, plan.key, plan.name) if refused else None


def allows(organization_id: UUID | None, feature: str) -> bool:
    """Whether the workspace's plan includes the feature. No workspace (the unscoped case) allows it."""
    return _refusal(organization_id, feature) is None


def require(organization_id: UUID | None, feature: str) -> None:
    """Raise FeatureNotInPlan unless the workspace's plan includes the feature. Call it before anything is written or
    queued, so a refusal leaves nothing behind."""
    refusal = _refusal(organization_id, feature)
    if refusal is not None:
        raise refusal
