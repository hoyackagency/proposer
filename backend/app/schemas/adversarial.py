"""Versioned contracts for independent, evidence-grounded reviews."""

from typing import ClassVar, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Finding(Contract):
    severity: Literal["critical", "high", "medium", "low"]
    category: str = Field(min_length=1)
    proposal_quote: str = Field(min_length=1)
    proposal_location: str = Field(min_length=1)
    source_quote: str | None
    source_location: str | None
    explanation: str = Field(min_length=1)
    client_impact: str = Field(min_length=1)
    required_fix: str = Field(min_length=1)
    verification_step: str = Field(min_length=1)


class ReviewResult(Contract):
    """The reviewer contract: exactly what a reviewer is asked to return."""

    # True only for VerifiedReviewResult, whose unverified findings were dropped (see below).
    findings_may_be_dropped: ClassVar[bool] = False

    verdict: Literal["PASS", "REVISE", "UNVERIFIED"]
    summary: str = Field(min_length=1)
    findings: list[Finding]
    verified_checks: list[str]
    missing_evidence: list[str]

    @model_validator(mode="after")
    def coherent_verdict(self):
        material = any(f.severity != "low" for f in self.findings)
        if any(not x.strip() for x in self.verified_checks + self.missing_evidence):
            raise ValueError("Checks and evidence questions must be nonempty")
        if self.verdict == "PASS" and (
            material or self.missing_evidence or not self.verified_checks
        ):
            raise ValueError(
                "PASS contradicts findings, evidence gaps, or empty checks"
            )
        if self.verdict == "REVISE" and not material and not self.findings_may_be_dropped:
            raise ValueError("REVISE requires a material finding")
        if self.verdict == "UNVERIFIED" and (material or not self.missing_evidence):
            raise ValueError(
                "UNVERIFIED requires evidence gaps and no demonstrated material finding"
            )
        return self


class VerifiedFinding(Finding):
    """A reviewer finding after the per-finding citation check (packet.verify_citations). Never
    part of the reviewer contract: a reviewer that sends source_unverified fails the schema.

    source_unverified: the reviewer cited a source that did not resolve in the evidence packet;
    its source fields were cleared and the finding was kept on its verified proposal quote."""

    source_unverified: bool = False


class VerifiedReviewResult(ReviewResult):
    """A schema-valid review after the per-finding citation check: what is stored and
    consolidated. Findings whose proposal quote did not resolve were dropped, so a REVISE review
    can be left without a material finding; it stays a valid review (controller ruling C1,
    2026-10-12) and keeps the reviewer's verdict, which never becomes PASS."""

    findings_may_be_dropped: ClassVar[bool] = True

    findings: list[VerifiedFinding]


class Reviewer(Contract):
    role: Literal["ceo", "cfo", "coo", "cto"]
    profile: str = Field(pattern=r"^adversary-[a-z0-9-]+$")
    expected_model: str = Field(min_length=1)


def default_reviewers():
    """The 16 panel seats. Profile names stay fixed. expected_model comes from the merged Hermes harness
    (profiles.yaml plus state/profile-overrides.yaml), so a per-profile model change does not need a second list
    here."""
    from app.services.llm_roles import FALLBACK_REVIEWER_MODELS, reviewer_model_map

    models = reviewer_model_map()
    return [
        Reviewer(
            role=role,
            profile=f"adversary-{role}-{family}",
            expected_model=models.get(f"adversary-{role}-{family}") or FALLBACK_REVIEWER_MODELS[f"adversary-{role}-{family}"],
        )
        for family in ("sol", "astra", "deepseek", "grok")
        for role in ("ceo", "cfo", "coo", "cto")
    ]


class PanelConfig(Contract):
    schema_version: Literal["1.0", "2.0"] = "2.0"
    enabled: bool = False
    auto_review_on_draft: bool = True
    shots_per_role_model: Literal[1, 3] = 1
    # Legacy field, ignored by the worker: every draft gets exactly one review round and then
    # one writer master revision. Values 1..3 still parse so stored configurations stay readable.
    max_rounds: int = Field(default=1, ge=1, le=3)
    # Owner switch: false reviews only (revision_status "skipped").
    master_revision: bool = True
    revision_timeout_seconds: int = Field(
        default=1800,
        ge=30,
        le=3600,
        description="Longest wait for the writer's master revision. The effective wait is the "
        "smallest of this value, the panel's remaining max_duration_seconds and, when the writer "
        "provider is hermes, HERMES_TIMEOUT_SECONDS (the Hermes call itself gives up then). The commitment audit "
        "that follows shares whatever time remains in max_duration_seconds.",
    )
    max_attempts_per_job: int = Field(default=2, ge=1, le=2)
    job_timeout_seconds: int = Field(default=600, ge=5, le=900)
    max_duration_seconds: int = Field(default=5400, ge=30, le=10800)
    token_budget: int = Field(default=1500000, ge=1000, le=3000000)
    max_packet_bytes: int = Field(default=100000, ge=1000, le=500000)
    context_window_tokens: int = Field(default=32768, ge=4096, le=1000000)
    max_output_tokens: int = Field(default=6000, ge=512, le=12000)
    concurrency: int = Field(default=3, ge=1, le=16)
    reviewers: list[Reviewer] = Field(default_factory=default_reviewers)

    @model_validator(mode="after")
    def complete_matrix(self):
        # Frozen v1 panels remain readable as a 3×3 rectangle. v2 keeps 16 isolated profiles and four of each
        # lens. Seats may share a model id; one seat's model may change without the other fifteen.
        if self.schema_version == "2.0":
            counts: dict[str, int] = {}
            for reviewer in self.reviewers:
                counts[reviewer.role] = counts.get(reviewer.role, 0) + 1
            if (
                len(self.reviewers) != 16
                or len({reviewer.profile for reviewer in self.reviewers}) != 16
                or counts != {"ceo": 4, "cfo": 4, "coo": 4, "cto": 4}
            ):
                raise ValueError(
                    "The review panel needs 16 isolated profiles, four each of CEO, CFO, COO and CTO."
                )
            return self
        roles = {"ceo", "cfo", "coo"}
        models = {r.expected_model for r in self.reviewers}
        pairs = {(r.role, r.expected_model) for r in self.reviewers}
        expected = {(role, model) for role in roles for model in models}
        if (
            len(models) != len(roles)
            or pairs != expected
            or len(self.reviewers) != len(expected)
            or len({r.profile for r in self.reviewers}) != len(expected)
        ):
            raise ValueError(
                f"Exactly {len(roles)} distinct models × {len(roles)} roles "
                f"with {len(roles) ** 2} isolated profiles are required"
            )
        return self


class StartReview(Contract):
    """One review round, then (unless switched off) one writer master revision."""

    shots_per_role_model: Literal[1, 3] = 1
    master_revision: bool = True


class FindingAnswer(Contract):
    answer: str = Field(min_length=1, max_length=10000)


class ClusterAnswer(Contract):
    """The owner's answer to one claim, stored on every member finding. Empty clears it."""

    answer: str = Field(max_length=10000)


# The master revision is one structured call by the writer. These models are deliberately
# lenient about extra keys and over-long text (one sloppy field must not discard the whole
# revision); the server normalises decisions and guards every edit separately.
class _WriterOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


def _clip(limit):
    def clip(value):
        return value[:limit] if isinstance(value, str) else value

    return clip


class FindingDecision(_WriterOutput):
    # WS11: one decision per clustered claim (the class name stays: the schema title routes calls).
    cluster_key: str = Field(min_length=1)
    decision: Literal["apply", "decline_outside_offer", "owner_needed"]
    rationale: str = Field(min_length=1, max_length=2000)
    offer_basis: str | None = Field(
        default=None,
        max_length=2000,
        description="Required for decline_outside_offer: cite the campaign deliverable or exclusion, "
        "owner constraint, budget, scope limitation or deferred item that puts the fix outside the offer.",
    )

    _clip_rationale = field_validator("rationale", mode="before")(_clip(2000))
    _clip_basis = field_validator("offer_basis", mode="before")(_clip(2000))


class RevisionEdit(_WriterOutput):
    section: str = Field(min_length=1)
    content: str | list[str] = Field(
        description="Full new section text; for scope_limitations the full new list of strings."
    )
    cluster_keys: list[str] = Field(default_factory=list)


class MasterRevision(_WriterOutput):
    decisions: list[FindingDecision] = Field(default_factory=list)
    edits: list[RevisionEdit] = Field(default_factory=list)
    summary: str = Field(min_length=1, max_length=4000)

    _clip_summary = field_validator("summary", mode="before")(_clip(4000))


# WS11: the owner-answer pass's output, the same fields as MasterRevision. Its own class name is the
# schema title the gateway routes the call by.
class OwnerAnswersRevision(_WriterOutput):
    decisions: list[FindingDecision] = Field(default_factory=list)
    edits: list[RevisionEdit] = Field(default_factory=list)
    summary: str = Field(min_length=1, max_length=4000)

    _clip_summary = field_validator("summary", mode="before")(_clip(4000))


# Round 6 (K4), round 7 (A1): the commitment auditor's answer, one verdict for EVERY listed sentence
# id. A missing, repeated or unknown id, or a commitment without a category, makes the audit invalid
# and it fails closed (nothing is saved). Flags are matched by id only: the auditor never echoes the
# sentence, so a sentence cannot steer which text its verdict applies to.
AUDIT_CATEGORIES = (
    "price",
    "payment_terms",
    "discount_or_free",
    "guarantee_or_remedy",
    "quantity_or_duration",
    "scope_expansion",
    "other_commitment",
)


class CommitmentVerdict(_WriterOutput):
    """One auditor verdict. A listed sentence (Sn) answers `commitment`; a removed sentence (Rn,
    round 8) answers `removes_protection`. Which one an id needs is checked against the request."""

    id: str = Field(min_length=1)
    commitment: bool | None = Field(
        default=None, description="For a listed sentence (Sn): does it create a commitment?"
    )
    removes_protection: bool | None = Field(
        default=None,
        description="For a removed sentence (Rn): does removing it remove a protection?",
    )
    category: (
        Literal[
            "price",
            "payment_terms",
            "discount_or_free",
            "guarantee_or_remedy",
            "quantity_or_duration",
            "scope_expansion",
            "other_commitment",
        ]
        | None
    ) = Field(default=None, description="Required when commitment is true.")
    reason: str | None = None

    _clip_reason = field_validator("reason", mode="before")(_clip(1000))

    @model_validator(mode="after")
    def category_when_commitment(self):
        if self.commitment is None and self.removes_protection is None:
            raise ValueError("a verdict needs commitment or removes_protection")
        if self.commitment and self.category is None:
            raise ValueError("category is required when commitment is true")
        return self


class CommitmentAudit(_WriterOutput):
    verdicts: list[CommitmentVerdict]


class WaitingEdit(BaseModel):
    """Sentences of one section as they are (`before`) and as the review's revision has them (`after`). Null `before`:
    the sentences are new. Null `after`: they are taken out. Long ones are cut with "…"."""

    before: str | None = None
    after: str | None = None


class WaitingChange(BaseModel):
    section: str
    title: str = Field(description="The section's name as the document heads it.")
    edits: list[WaitingEdit]
    more: int = Field(default=0, description="Further edits of this section that are not listed.")


class WaitingChanges(BaseModel):
    """What "Use them" would put into the proposal: one change for each section that reads differently. Empty unless
    the revision waits for a press (revision_status held). `suggested_changes` of the automatic review is its length."""

    changes: list[WaitingChange]
