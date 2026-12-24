"""The allowed setup scopes, an example for each section, and their destinations."""
from copy import deepcopy
from dataclasses import dataclass

from pydantic import JsonValue

from app.schemas.setup_fill import SETUP_FORMAT, SETUP_VERSION

STEPS = {
    "account": "About you", "business": "Your business", "services": "Services and pricing",
    "experience": "Your experience", "facts": "Rules and facts", "contracts": "Contracts",
    "proposal": "Your first proposal",
}


@dataclass(frozen=True)
class Section:
    id: str
    title: str
    description: str
    target: str
    card: str
    example: JsonValue
    # Details that are read too, and have no example: how a business works shown as one could come back as its answer.
    no_example: tuple[str, ...] = ()

    @property
    def shape(self):
        """The example of one item, with every detail the section has. For the names and kinds of its details only."""
        one = self.example[0] if isinstance(self.example, list) else self.example
        return {**one, **dict.fromkeys(self.no_example, "")} if self.no_example else one

    @property
    def step(self):
        return self.id.split(".")[0]

    @property
    def key(self):
        return self.id.split(".")[1]


SECTIONS = {item.id: item for item in (
    Section("account.person", "Proposal signer", "Provide the name and contact details to use when signing proposals.",
            "identity", "signature", {
                "full_name": "Rowan Pine", "title": "Director", "email": "rowan@pinemill.example",
                "phones": [{"number": "+1 202 555 0142", "label": "Office"}],
                "scheduling_url": "https://pinemill.example/meet",
            }),
    Section("business.identity", "Company details", "Give the business name, address and brand colors for documents.",
            "identity", "identity", {
                "prepared_by": "Pinemill Studio", "legal_name": "Pinemill Studio LLC",
                "address_lines": ["10 Pine Lane", "Fiction Falls, OR 97000"],
                "website": "https://pinemill.example", "footer": "Pinemill Studio · Confidential",
                "colors": {"primary": "#132F3D", "accent": "#146045", "highlight": "#B36D21"},
            }),
    Section("services.commercial", "Payment and pricing defaults",
            "Give client rates, payment terms and the number of hours you can deliver each week.",
            "commercial", "commercial", {
                "default_billing_rate": 150, "default_support_annual_percent": 10,
                "weekly_pace_hours": 24, "max_pace_hours": 36, "short_bid_budget_max": 1500, "validity_days": 30,
                "payment_terms": {"hourly": {"advance_percent": 10, "net_days": 15},
                                  "fixed_price": {"deposit_percent": 30, "net_days": 15},
                                  "subscription": {"net_days": 30}},
                "quote_defaults": {"term_months": 12, "renewal": "renew", "deposit_basis": "recurring_periods",
                                   "deposit_period": "month"},
            }),
    Section("services.offerings", "Offerings", "List each service, who it helps, what is included and its known price.",
            "offerings", "offerings", [{
                "name": "Website review", "description": "Review navigation and accessibility.",
                "target_client_profile": "Local retailers", "deliverables": ["Findings", "Action plan"],
                "exclusions": ["Implementation"], "win_themes": ["Practical recommendations"],
                "default_pricing_method": "fixed_price", "default_billing_rate": 150,
                "pricing_table": [{"milestone": "Review", "scope": "Five pages", "hours": 8,
                                   "estimate": 1200, "notes": "One review call"}],
                "match_criteria": {"description": "Retail website assessments", "include_signals": ["website audit"],
                                   "exclude_signals": ["new build"], "example_titles": ["Store site review"]},
            }]),
    Section("experience.past_performance", "Past performance",
            "Describe completed work and outcomes, naming a client only with permission.",
            "writer", "past_performance", [{
                "title": "Shop navigation review", "client_type": "Independent retailer",
                "client_name": "Birch Market", "may_name_client": True, "summary": "Reviewed the checkout journey.",
                "outcomes": ["Identified two missing links", "Simplified checkout"],
                "tags": ["retail", "usability"], "offerings": ["Website review"],
            }]),
    Section("facts.rules", "Writing rules", "List instructions for writing every proposal.",
            "writer", "policies", ["Use short sentences."]),
    Section("facts.facts", "Business facts", "List verified facts that can appear in proposals.",
            "writer", "facts", ["We deliver reports in English."]),
    Section("contracts.details", "Contract details", "Give the standard terms and contacts already approved for contracts.",
            "contract", "contract", {
                "governing_law_state": "Oregon", "forum_location": "Fiction Falls", "initial_term_months": 12,
                "renewal_term_months": 6, "termination_notice_days": 30, "transition_assistance_days": 15,
                "strategic_extension_months": 3, "material_transition_percent": 20, "project_manager": "Ellis Lake",
            }),
    Section("contracts.library", "Contract library", "Copy only contract text I provide, without rewriting it.",
            "contracts", "contracts", [{"kind": "nda", "title": "Confidentiality agreement",
                                        "body_markdown": "Both parties agree to protect confidential information.",
                                        "include_by_default": False}]),
    Section("proposal.defaults", "Document defaults", "Choose the usual proposal format, pricing and visual elements.",
            "document_defaults", "document_defaults", {
                "proposal_template": "default", "include_charts": True, "include_glance": True, "include_visuals": False,
            }, ("document_profile", "bidding_methodology", "pricing_method")),
    Section("proposal.visual_style", "Cover style", "Describe the preferred look of proposal covers.",
            "visuals", "visuals", "Natural light and warm wood textures."),
    Section("proposal.brief", "First proposal brief", "Describe the work the first proposal should cover.",
            "brief", "brief", "Review five pages of a local store website."),
)}
SCOPES = ("master", *(f"step:{step}" for step in STEPS), *(f"section:{key}" for key in SECTIONS))

# What one list item is called on its review card, and the detail that names it.
ITEMS = {
    "services.offerings": ("Service", "name"), "experience.past_performance": ("Past project", "title"),
    "contracts.library": ("Contract", "title"), "facts.rules": ("Writing rule", None),
    "facts.facts": ("Business fact", None),
}
# Details a list item cannot be saved without, each with the help shown where the owner adds it.
# An item that lacks one is still reviewed: the owner sees what was read and what to add.
REQUIRED = {
    "services.offerings": {"name": "A short name for the service."},
    "experience.past_performance": {
        "title": "A short name for the work.",
        "client_type": ("The kind of client the work was for, such as a regional distributor or a city council. "
                        "Leave out the client's name."),
        "summary": "What you did, in a sentence or two.",
    },
}


def for_scope(scope: str) -> list[Section]:
    if scope not in SCOPES:
        raise ValueError("Choose one of " + ", ".join(SCOPES))
    return [item for item in SECTIONS.values() if scope in {"master", f"step:{item.step}", f"section:{item.id}"}]


# "We are an MSP and we charge by the month" is an answer about services, and these are where it is kept.
DEFAULTS = "proposal.defaults"
SAID_WITH_SERVICES = ("document_profile", "pricing_method")


def with_services(ids) -> bool:
    """Whether a scope takes the kind of work and the way of charging too: all of Services and pricing, and not the
    proposal defaults. The rest of those defaults (template, charts, cover) is no answer about services."""
    return {"services.commercial", "services.offerings"} <= set(ids) and DEFAULTS not in ids


def example(scope: str) -> dict:
    result = {"format": SETUP_FORMAT, "version": SETUP_VERSION}
    for item in for_scope(scope):
        result.setdefault(item.step, {})[item.key] = deepcopy(item.example)
    return result


@dataclass(frozen=True)
class CsvTemplate:
    section: str
    headers: tuple[str, ...]

    def example_row(self) -> list[str]:
        values = SECTIONS[self.section].example[0]
        row = []
        for header in self.headers:
            value = values[header] if header in values else values["default_" + header]
            if isinstance(value, list):
                value = "; ".join(value)
            if isinstance(value, bool):
                value = "yes" if value else "no"
            row.append(str(value))
        return row


CSV_TEMPLATES = {
    "past-performance.csv": CsvTemplate("experience.past_performance", (
        "title", "client_type", "client_name", "may_name_client", "summary", "outcomes", "tags", "offerings")),
    "offers.csv": CsvTemplate("services.offerings", (
        "name", "description", "target_client_profile", "deliverables", "exclusions", "win_themes",
        "pricing_method", "billing_rate")),
}
