import json
from typing import Literal, TypedDict


DocumentKind = Literal[
    "lean_canvas",
    "brd",
    "frd",
    "nfr",
    "ux",
    "backend",
    "openapi",
    "database",
    "jira_register",
    "jira_plan",
    "creative_brief",
    "service_catalog",
    "assessment_scope",
    "service_levels",
    "raci",
    "delivery_plan",
    "governance",
    "incident_response",
    "compliance_mapping",
    "risk_register",
]
DocumentProfile = Literal["general", "software_development", "planning", "gov"]
BiddingMethodology = Literal["sfp", "story_points", "bottom_up", "mixed"]


class DocumentCatalogEntry(TypedDict):
    title: str
    order: int
    formats: tuple[str, ...]
    dependencies: tuple[DocumentKind, ...]
    description: str  # one plain line, shown to customers as a tip
    retired: bool  # no longer offered for new plans; stored documents still read, review and download


class ProfileDefaults(TypedDict):
    kinds: tuple[DocumentKind, ...]
    methodology: BiddingMethodology
    max_block_hours: int | None


DOCUMENT_CATALOG: dict[DocumentKind, DocumentCatalogEntry] = {
    "lean_canvas": {
        "title": "Lean canvas",
        "order": 10,
        "formats": ("markdown", "json"),
        "dependencies": (),
        "description": "A one-page summary of the problem, customers, solution and how the business makes money.",
        "retired": False,
    },
    "brd": {
        "title": "Business requirements document (BRD)",
        "order": 20,
        "formats": ("markdown", "json"),
        "dependencies": ("lean_canvas",),
        "description": "What the client's business needs from the work: goals, scope, exclusions, constraints and how "
                       "success is measured.",
        "retired": False,
    },
    "frd": {
        "title": "Functional requirements document (FRD)",
        "order": 30,
        "formats": ("markdown", "json"),
        "dependencies": ("brd",),
        "description": "What the solution must do, step by step, with acceptance criteria for each requirement.",
        "retired": False,
    },
    "nfr": {
        "title": "Nonfunctional requirements document (NFR)",
        "order": 40,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "frd"),
        "description": "Quality targets such as performance, security, availability and compliance, and how each is "
                       "checked.",
        "retired": False,
    },
    "ux": {
        "title": "User experience (UX) document",
        "order": 50,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "frd"),
        "description": "Who uses the solution, their journeys and the screens or views they need.",
        "retired": False,
    },
    "backend": {
        "title": "Backend specification",
        "order": 60,
        "formats": ("markdown", "json"),
        "dependencies": ("frd", "nfr"),
        "description": "The server-side components, integrations, jobs and controls, traced to the requirements.",
        "retired": False,
    },
    "openapi": {
        "title": "OpenAPI specification",
        "order": 70,
        "formats": ("markdown", "json", "yaml"),
        "dependencies": ("frd", "backend"),
        "description": "A machine-readable API description. No longer offered for new plans; existing documents "
                       "still open.",
        "retired": True,  # FB-18: kept so stored offerings, proposals and documents still open
    },
    "database": {
        "title": "Database specification with ERD",
        "order": 80,
        "formats": ("markdown", "json", "svg"),
        "dependencies": ("frd", "nfr", "backend"),
        "description": "The data the solution stores, with entities, keys, relationships and a diagram.",
        "retired": False,
    },
    "jira_plan": {
        "title": "Jira plan",
        "order": 90,
        "formats": ("markdown", "json", "csv"),
        "dependencies": ("brd", "frd", "nfr", "ux", "backend", "openapi", "database"),
        "description": "Epics, tasks and story points grouped into delivery blocks; used to price automatically when "
                       "story points are on.",
        "retired": False,
    },
    "jira_register": {
        "title": "Jira register",
        "order": 100,
        "formats": ("markdown", "json", "csv"),
        "dependencies": ("jira_plan",),
        "description": "A flat task list made from the Jira plan, ready to import.",
        "retired": False,
    },
    # Documents service businesses plan with (OD-7): reusable building blocks of the MSP, MSSP, consulting, agency and
    # government templates. None of them carries a price; pricing stays with the pricing method and the quote.
    "creative_brief": {
        "title": "Creative brief",
        "order": 105,
        "formats": ("markdown", "json"),
        "dependencies": (),
        "description": "The goal, audience, key message, tone, deliverables and must-haves of the creative work.",
        "retired": False,
    },
    "service_catalog": {
        "title": "Service catalog",
        "order": 110,
        "formats": ("markdown", "json"),
        "dependencies": (),
        "description": "The services offered, what each includes and excludes, coverage hours and how each is counted "
                       "(per user, device or site). No prices.",
        "retired": False,
    },
    "assessment_scope": {
        "title": "Assessment scope",
        "order": 115,
        "formats": ("markdown", "json"),
        "dependencies": ("service_catalog",),
        "description": "What is assessed at the start: systems in scope, methods, access needed, rules and what the "
                       "assessment delivers.",
        "retired": False,
    },
    "service_levels": {
        "title": "Service level matrix",
        "order": 120,
        "formats": ("markdown", "json"),
        "dependencies": ("service_catalog",),
        "description": "Priority levels with response and resolution targets, availability targets, escalation and how "
                       "performance is reported.",
        "retired": False,
    },
    "raci": {
        "title": "Roles and responsibilities (RACI)",
        "order": 125,
        "formats": ("markdown", "json"),
        "dependencies": ("service_catalog",),
        "description": "Who is responsible, accountable, consulted and informed for each activity, on your side and the "
                       "client's.",
        "retired": False,
    },
    "delivery_plan": {
        "title": "Delivery plan and milestones",
        "order": 130,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "creative_brief", "service_catalog", "assessment_scope"),
        "description": "The phases or milestones of the work, with activities, deliverables and exit criteria.",
        "retired": False,
    },
    "governance": {
        "title": "Governance and reporting plan",
        "order": 135,
        "formats": ("markdown", "json"),
        "dependencies": ("service_levels", "raci"),
        "description": "Meetings, reports, measures of success, change control and how the engagement ends or is handed "
                       "over.",
        "retired": False,
    },
    "incident_response": {
        "title": "Incident response runbook outline",
        "order": 140,
        "formats": ("markdown", "json"),
        "dependencies": ("service_levels", "raci"),
        "description": "Severity levels, response phases, roles, who is told and when, and short playbooks for likely "
                       "incidents.",
        "retired": False,
    },
    "compliance_mapping": {
        "title": "Compliance mapping",
        "order": 145,
        "formats": ("markdown", "json"),
        "dependencies": ("service_catalog", "raci", "nfr"),
        "description": "How the services meet the controls of the frameworks the client named, and who is responsible "
                       "for each.",
        "retired": False,
    },
    "risk_register": {
        "title": "Risk register",
        "order": 150,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "delivery_plan"),
        "description": "Risks to the work, their likelihood and impact, mitigations and owners.",
        "retired": False,
    },
}

PROFILES: dict[DocumentProfile, ProfileDefaults] = {
    "general": {
        "kinds": ("lean_canvas", "brd"),
        "methodology": "bottom_up",
        "max_block_hours": None,
    },
    "software_development": {
        # Named, not tuple(DOCUMENT_CATALOG): the catalog also holds the service kinds and the retired openapi.
        "kinds": ("lean_canvas", "brd", "frd", "nfr", "ux", "backend", "database", "jira_plan", "jira_register"),
        "methodology": "story_points",
        "max_block_hours": 100,
    },
    "planning": {
        "kinds": ("lean_canvas", "brd", "frd", "nfr", "ux"),
        "methodology": "bottom_up",
        "max_block_hours": None,
    },
    "gov": {
        "kinds": ("brd", "frd", "nfr", "backend", "database"),
        "methodology": "sfp",
        "max_block_hours": None,
    },
}


def profile_defaults(profile: DocumentProfile) -> dict:
    defaults = PROFILES[profile]
    return {
        "profile": profile,
        "kinds": list(defaults["kinds"]),
        "methodology": defaults["methodology"],
        "max_block_hours": defaults["max_block_hours"],
    }


def planning_settings(proposal) -> dict:
    return {
        "profile": proposal.document_profile,
        "kinds": json.loads(proposal.planning_document_kinds_json or "[]"),
        "methodology": proposal.bidding_methodology,
        "max_block_hours": proposal.max_block_hours,
    }
