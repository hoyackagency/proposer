"""The kind of work of a workspace, and the planning method that comes with it.

A source may say what kind of work the business does. It is asked, never saved by itself, and one yes saves the kind and
its method together. The method is never taken from a source: with some kinds it turns automatic prices on."""
import re
import unicodedata

from app.services.planning_documents.templates import READY_MADE
from app.services.setup_fill.visible import visible

_DEFAULTS = "proposal.defaults."
KIND, METHOD, FORMAL = (_DEFAULTS + key for key in ("document_profile", "bidding_methodology", "proposal_template"))
# How the business works. A person says yes to each of these, whatever a source says and in every way of setup.
ASKED = frozenset((KIND, METHOD, FORMAL, _DEFAULTS + "pricing_method"))
# "gov" is chosen for one proposal and "planning" is a paid plan, so neither is what a business does.
OFFERED = ("general", "software_development", "msp", "mssp", "it_integration", "cloud_devops", "ai_automation",
           "data_engineering", "erp_crm", "consulting", "agency")
NOT_YET = "We don't have your kind of work yet, so we did not save one."
# Other names for a kind, compared without case, "/", "&" and other signs. A name that fits two kinds is in none of them,
# except the names Settings showed before 2026-12-24 ("Software product", "Consulting and professional services"): each of
# them kept its key, and the person sees the new name before the yes.
_NAMES = {
    "software_development": ("software", "software company", "software product", "custom software", "web development",
                             "app development"),
    "msp": ("managed it", "msp managed it", "managed it services", "managed service provider", "managed services provider",
            "managed services", "it support"),
    "mssp": ("managed security", "mssp cybersecurity", "managed security services", "managed security service provider",
             "managed security services provider", "cybersecurity", "cyber security", "cybersecurity services"),
    "it_integration": ("it consulting", "it consultancy", "it consulting systems integration", "it consulting and integration",
                       "it integration", "systems integration", "system integration", "systems integrator", "system integrator"),
    "cloud_devops": ("cloud", "devops", "cloud services", "cloud consulting", "cloud engineering", "cloud infrastructure"),
    "ai_automation": ("ai", "artificial intelligence", "ai and automation", "ai consulting", "ai development"),
    "data_engineering": ("data", "data and analytics", "data analytics", "analytics", "data services", "data consulting"),
    "erp_crm": ("erp", "crm", "erp consulting", "crm consulting", "erp implementation", "crm implementation"),
    "consulting": ("business consultancy", "management consulting", "management consultancy", "strategy consulting",
                   "consulting and professional services"),
    "agency": ("creative agency", "marketing agency", "design agency"),
}


def _plain(name):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", visible(name)).casefold().replace("_", " ")))


_KEYS = {_plain(name): key for key in OFFERED for name in (key, READY_MADE[key].name, *_NAMES.get(key, ()))}


def known(value):
    """The key of an offered kind, by its key or its name, or the key of a template the workspace made. Else None."""
    if not isinstance(value, str):
        return None
    return value if value.startswith("ws_") else _KEYS.get(_plain(value))


def method_of(key, settings):
    """The planning method of a kind that was chosen, or None for a template that is gone."""
    template = READY_MADE.get(key) or next((one for one in settings.planning_templates.templates if one.key == key), None)
    return template and template.methodology


def _gone(key, settings):
    """Whether a key looks like a template the workspace made, and there is none."""
    return key.startswith("ws_") and all(one.key != key for one in settings.planning_templates.templates)


def settle(defaults, settings):
    """The proposal defaults of a document with the kind as its key and with the method of that kind. Says too which kind
    we do not have, if it is one. A method stands or falls with the kind that is named beside it."""
    said = defaults.get("document_profile") if isinstance(defaults, dict) else None
    if said is None:
        return defaults, None
    rest = {key: value for key, value in defaults.items() if key not in ("document_profile", "bidding_methodology")}
    if (key := known(said)) is None or _gone(key, settings):
        return rest, said if isinstance(said, str) else str(said)
    method = method_of(key, settings)
    return {**rest, "document_profile": key, **({"bidding_methodology": method} if method else {})}, None


def one_kind(findings):
    """The findings of several sources, with each kind as its key. A kind we do not have, or General, is no side of a
    dispute with one that we have, and no source says what the planning method is."""
    said = [(one, known(one.value)) for one in findings if one.path == KIND]
    if not said:
        return findings
    best = [(one, key) for one, key in said if key not in (None, "general")] or [(one, key) for one, key in said if key] or said[:1]
    kept = [one.model_copy(update={"value": key or one.value}) for one, key in best]
    return [one for one in findings if one.path not in (KIND, METHOD)] + kept


class NotOffered(ValueError):
    """The person chose a kind of work that setup does not offer."""


def with_method(paths, edits, proposed, settings):
    """A yes to a kind is a yes to its method. `proposed` is the kind that the review shows, for a yes without an edit."""
    if KIND not in paths:
        return paths, edits
    key = known(edits.get(KIND, proposed))
    if key is None or _gone(key, settings):
        raise NotOffered(NOT_YET)
    edits = {**edits, KIND: key} if KIND in edits else edits
    if (method := method_of(key, settings)) and METHOD not in edits:
        paths, edits = [*(path for path in paths if path != METHOD), METHOD], {**edits, METHOD: method}
    return paths, edits
