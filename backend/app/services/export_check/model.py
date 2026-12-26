# backend/app/services/export_check/model.py
"""Value types for the export check."""

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.payment_terms import PaymentTerms
from app.services.layout.report import LayoutReport
from app.services.quote import QuoteSummary, QuoteTotals

Severity = Literal["block", "warn", "off"]


@dataclass(frozen=True)
class Hit:
    section: str
    message: str
    excerpt: str = ""
    amount: str = ""  # the amount of money the hit is about, as written


@dataclass(frozen=True)
class Section:
    heading: str
    top: str
    text: str
    in_contract: bool = False
    in_sow: bool = False
    leading_headings: tuple[str, ...] = ()  # consecutive headings before the first paragraph

    @property
    def authored(self) -> bool:
        """Text the writer or owner wrote: everything outside the MSA, plus its Statement of Work."""
        return not self.in_contract or self.in_sow


@dataclass(frozen=True)
class ExportText:
    sections: list[Section]
    pdf_pages: list[str] | None = None


@dataclass(frozen=True)
class ExportFacts:
    format: str  # "md" | "docx" | "pdf"
    upwork_safe: bool = False
    is_gov: bool = False
    expired_on: date | None = None  # the expiration date the files state, when it has passed
    client_budget: float | None = None
    client_monthly_budget: float | None = None
    budget_over: bool = False
    monthly_figure: float | None = None  # what a month of the plan costs, as the budget sentence names it
    pricing_total: float | None = None
    payment_terms: PaymentTerms | None = None
    contract_gaps: list[tuple[str, list[str], list[str]]] = field(default_factory=list)
    contract_titles: list[str] = field(default_factory=list)
    msa_missing: list[str] = field(default_factory=list)
    msa_placeholders: list[str] = field(default_factory=list)
    client_address: str | None = None
    engine_stale: str | None = None
    engine_run_changed: bool = False
    advance_wording_wide: bool = False
    chart_omissions: list[tuple[str, str]] = field(default_factory=list)
    delivery_block_cap_hours: Decimal | None = None
    delivery_blocks: list[dict] = field(default_factory=list)
    visual_pending: list[str] = field(default_factory=list)
    visual_ready: dict[str, int] = field(default_factory=dict)
    quote_totals: QuoteTotals | None = None  # computed from the bound export draft; None when the proposal has no stored lines
    quote_summary: QuoteSummary | None = None  # the summary and the offer table as they must print; only with an offer
    prices_hidden: bool = False  # the owner chose not to show prices in this document; never inferred from a total of 0
    # The draft still shows a price worked out from hours, and the rate is now 0 at this level.
    price_choice: Literal["proposal", "client", "workspace"] | None = None
    planning_fee: bool = False  # the price is a planning engagement's fee, which cannot be hidden
    # The person types the prices as quote items: the amounts they typed, and those the client's own words name. None: not typed.
    typed_amounts: frozenset[float] | None = None
    unsaid_quantities: tuple[tuple[str, str], ...] = ()  # (item, unit) of each price per unit whose quantity nobody saved
    # Where prices are hidden: the amounts that may be named outside Pricing (quote items, the client's own words).
    known_amounts: frozenset[float] | None = None


class Finding(BaseModel):
    id: str
    severity: Literal["block", "warn"]
    section: str
    message: str
    excerpt: str = ""


class CheckReport(BaseModel):
    checked_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    format: str
    forced: bool = False
    findings: list[Finding] = []
    overridden: list[str] = []
    # The PDF export's layout report (fill per page, repairs, pages left): data on the report, never a finding.
    layout: LayoutReport | None = None
    # What the file says of the prices (quote_view.prices_mark), to know later whether they changed since: never a finding.
    prices: str | None = None
    # The same in words, to tell two files of one proposal apart.
    price_words: str | None = None
    # The picture on the file's cover (placement.cover_mark), to know later whether another one was picked since. None for
    # a format without covers, and for a file from before this was kept.
    cover: str | None = None

    @property
    def blocking(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == "block"]


class ExportBlocked(Exception):
    def __init__(self, report: CheckReport) -> None:
        super().__init__("export blocked")
        self.report = report


def excerpt(text: str, start: int, end: int, width: int = 80) -> str:
    """About `width` characters around text[start:end], whitespace collapsed to single spaces."""
    pad = max(0, (width - (end - start)) // 2)
    return " ".join(text[max(0, start - pad):min(len(text), end + pad)].split())
