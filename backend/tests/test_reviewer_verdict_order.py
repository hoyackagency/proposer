"""The reviewer prompt states the verdict order the output contract enforces (ReviewResult.coherent_verdict).

gpt-6-astra reviewers returned UNVERIFIED alongside high findings whenever they listed missing evidence: the prompt said
when to prefer UNVERIFIED over PASS but never that a material finding means REVISE, so the contract rejected the whole
review (7 of 9 failed attempts, 2026-10-15..20)."""

from app.schemas.adversarial import ReviewResult
from app.services.adversarial import transport


def test_policy_states_the_contracts_verdict_order():
    policy = " ".join(transport.POLICY.split())
    assert "REVISE whenever any finding is medium, high or critical, even if evidence is also missing" in policy
    assert "Otherwise UNVERIFIED when you list missing_evidence" in policy
    assert "Otherwise PASS, which requires completed checks" in policy
    assert transport.PROMPT_VERSION == "adversarial-2.1"


def test_the_contract_still_rejects_unverified_with_a_material_finding():
    finding = dict(
        severity="high", category="scope", proposal_quote="q", proposal_location="proposal:line 1",
        source_quote=None, source_location=None, explanation="e", client_impact="i", required_fix="f",
        verification_step="v",
    )
    payload = dict(verdict="UNVERIFIED", summary="s", findings=[finding], verified_checks=["c"], missing_evidence=["g"])
    try:
        ReviewResult.model_validate(payload)
    except ValueError as exc:
        assert "UNVERIFIED requires evidence gaps and no demonstrated material finding" in str(exc)
    else:
        raise AssertionError("the contract accepted UNVERIFIED with a material finding")
    assert ReviewResult.model_validate(dict(payload, verdict="REVISE")).verdict == "REVISE"
