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
]
DocumentProfile = Literal["general", "software_development", "planning", "gov"]
BiddingMethodology = Literal["sfp", "story_points", "bottom_up", "mixed"]


class DocumentCatalogEntry(TypedDict):
    title: str
    order: int
    formats: tuple[str, ...]
    dependencies: tuple[DocumentKind, ...]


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
    },
    "brd": {
        "title": "Business requirements document (BRD)",
        "order": 20,
        "formats": ("markdown", "json"),
        "dependencies": ("lean_canvas",),
    },
    "frd": {
        "title": "Functional requirements document (FRD)",
        "order": 30,
        "formats": ("markdown", "json"),
        "dependencies": ("brd",),
    },
    "nfr": {
        "title": "Nonfunctional requirements document (NFR)",
        "order": 40,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "frd"),
    },
    "ux": {
        "title": "User experience (UX) document",
        "order": 50,
        "formats": ("markdown", "json"),
        "dependencies": ("brd", "frd"),
    },
    "backend": {
        "title": "Backend specification",
        "order": 60,
        "formats": ("markdown", "json"),
        "dependencies": ("frd", "nfr"),
    },
    "openapi": {
        "title": "OpenAPI specification",
        "order": 70,
        "formats": ("markdown", "json", "yaml"),
        "dependencies": ("frd", "backend"),
    },
    "database": {
        "title": "Database specification with ERD",
        "order": 80,
        "formats": ("markdown", "json", "svg"),
        "dependencies": ("frd", "nfr", "backend"),
    },
    "jira_plan": {
        "title": "Jira plan",
        "order": 90,
        "formats": ("markdown", "json", "csv"),
        "dependencies": ("brd", "frd", "nfr", "ux", "backend", "openapi", "database"),
    },
    "jira_register": {
        "title": "Jira register",
        "order": 100,
        "formats": ("markdown", "json", "csv"),
        "dependencies": ("jira_plan",),
    },
}

PROFILES: dict[DocumentProfile, ProfileDefaults] = {
    "general": {
        "kinds": ("lean_canvas", "brd"),
        "methodology": "bottom_up",
        "max_block_hours": None,
    },
    "software_development": {
        "kinds": tuple(DOCUMENT_CATALOG),
        "methodology": "story_points",
        "max_block_hours": 100,
    },
    "planning": {
        "kinds": ("lean_canvas", "brd", "frd", "nfr", "ux"),
        "methodology": "bottom_up",
        "max_block_hours": None,
    },
    "gov": {
        "kinds": ("brd", "frd", "nfr", "backend", "openapi", "database"),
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
