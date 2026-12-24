"""The identity an export is written under, and the signature and address matchers built from it.

An export runs inside ``identity_scope``: the writers and renderers read ``current_identity()`` instead of taking the
identity as an argument. Unbound, the scope is the seed (the Hoyack identity), so code outside an export renders what
it rendered before identity was a setting. The matchers know the current signature, every earlier one and the legacy
Hoyack block, so a draft written under an earlier signature (or before migration 0028) is still recognised and
stripped; the address scrubber tries today's variants first, so today's excerpts stay the same.
"""

import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import ParamSpec, TypeVar
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlmodel import Session

from app.core.config import get_settings
from app.models import Proposal
from app.schemas.org_settings import IdentitySettings, SignatureBlock
from app.services.org_settings_seed import HOYACK_SIGNATURE, LEGACY_ADDRESS_VARIANTS, seed_identity
from app.services.settings_store import get_org_settings, organization_for

P = ParamSpec("P")
R = TypeVar("R")


@dataclass(frozen=True)
class ExportIdentity:
    settings: IdentitySettings
    organization_id: UUID | None


_CURRENT: ContextVar[ExportIdentity | None] = ContextVar("export_identity", default=None)


def identity_for(session: Session, *, proposal: Proposal | None = None,
                 organization_id: UUID | None = None) -> ExportIdentity:
    """The identity of the proposal's organization, else of the given organization, else of the session's (or the
    null row). It never writes."""
    of = proposal if proposal is not None else organization_id
    resolved = organization_for(session, of)
    return ExportIdentity(get_org_settings(session, of).identity, resolved)


def seed_identity_scope() -> ExportIdentity:
    """The seed identity, with no organization: what an unbound scope reads."""
    return ExportIdentity(seed_identity(), None)


@contextmanager
def identity_scope(identity: ExportIdentity) -> Iterator[ExportIdentity]:
    token = _CURRENT.set(identity)
    try:
        yield identity
    finally:
        _CURRENT.reset(token)


def current_identity() -> ExportIdentity:
    bound = _CURRENT.get()
    return bound if bound is not None else seed_identity_scope()


def with_export_identity(fn: Callable[P, R]) -> Callable[P, R]:
    """Runs `fn(session, proposal_id, ...)` inside the scope of the proposal's identity. A missing proposal runs
    unbound, so `fn` reports it as it did before."""
    @wraps(fn)
    def wrapper(session, proposal_id, *args, **kwargs):
        proposal = session.get(Proposal, proposal_id) if proposal_id is not None else None
        if proposal is None:
            return fn(session, proposal_id, *args, **kwargs)
        with identity_scope(identity_for(session, proposal=proposal)):
            return fn(session, proposal_id, *args, **kwargs)
    return wrapper


@contextmanager
def _bound_for_proposal(engine: Engine, proposal_id: UUID) -> Iterator[ExportIdentity]:
    with Session(engine) as session:
        proposal = session.get(Proposal, proposal_id)
        identity = identity_for(session, proposal=proposal) if proposal is not None else seed_identity_scope()
    from app.services import runtime_resolver

    # Code bound to a proposal's identity also calls Hermes for it: its owner's runtime (staging 04).
    with identity_scope(identity), runtime_resolver.bind_proposal(proposal_id):
        yield identity


def bound_for_proposal(engine: Engine, proposal_id: UUID) -> AbstractContextManager[ExportIdentity]:
    """The scope of the proposal's identity, resolved on a session of its own (for code without the caller's session,
    such as the adversarial worker). A missing proposal binds the seed."""
    return _bound_for_proposal(engine, proposal_id)


def _block_lines(block: SignatureBlock) -> list[str]:
    lines = [f"-{block.name}"]
    if block.title:
        lines.append(block.title)
    if block.email:
        lines.append(block.email)
    lines += [f"{phone.number} - {phone.label}" if phone.label else phone.number for phone in block.phones]
    if block.scheduling_url:
        lines += ["", "Schedule a meeting:", block.scheduling_url]
    return lines


def render_signature(block: SignatureBlock | None) -> str:
    """The executive signature block; "" for none."""
    return "\n".join(_block_lines(block)) if block is not None else ""


def render_upwork_signature(block: SignatureBlock | None) -> str:
    """The short Upwork signature: the name and the title when set; "" for none."""
    if block is None:
        return ""
    return "\n".join([f"-{block.name}"] + ([block.title] if block.title else []))


def known_signatures(identity: ExportIdentity) -> tuple[SignatureBlock, ...]:
    """The current block (when set), every earlier one, then the legacy Hoyack block, without repeats."""
    settings = identity.settings
    candidates = ([settings.signature] if settings.signature is not None else []) + list(settings.signature_history)
    known: list[SignatureBlock] = []
    for block in [*candidates, HOYACK_SIGNATURE]:
        if block not in known:
            known.append(block)
    return tuple(known)


def signature_first_lines(identity: ExportIdentity) -> frozenset[str]:
    return frozenset(f"-{block.name}" for block in known_signatures(identity))


def signature_closing_lines(identity: ExportIdentity) -> frozenset[str]:
    """The last line of each known block as rendered."""
    return frozenset(_block_lines(block)[-1] for block in known_signatures(identity))


def _alternatives(values) -> str:
    # Longest first, so a name that is a prefix of another does not win the alternation.
    return "|".join(re.escape(value) for value in sorted(set(values), key=lambda value: (-len(value), value)))


def executive_signature_re(identity: ExportIdentity) -> re.Pattern:
    """A trailing executive signature: an optional "Warm regards", one of the known names, then up to the block's
    closing line (or the end of the text)."""
    blocks = known_signatures(identity)
    names = _alternatives(block.name for block in blocks)
    closings = _alternatives(_block_lines(block)[-1] for block in blocks)
    return re.compile(rf"(?is)(warm regards,?\s*)?[-\s]*(?:{names}).*?(?:{closings}|$)")


def scrub_addresses(identity: ExportIdentity) -> tuple[str, ...]:
    """The addresses the leak check looks for, in the order it tries them: today's variants, the current address
    joined then line by line, then each earlier address the same way; without repeats."""
    settings = identity.settings
    needles: list[str] = list(LEGACY_ADDRESS_VARIANTS)
    for lines in [settings.address_lines, *settings.address_history]:
        if lines:
            needles.append(", ".join(lines))
            needles.extend(lines)
    return tuple(dict.fromkeys(needle for needle in needles if needle))


def cover_lines(identity: ExportIdentity, *, upwork_safe: bool) -> list[str]:
    """The cover's sender lines: the legal name when set, then the address unless the export is Upwork-safe."""
    settings = identity.settings
    lines = [settings.legal_name] + ([] if upwork_safe else list(settings.address_lines))
    return [line for line in lines if line]


def cover_url(identity: ExportIdentity) -> str:
    """The cover link of the website: ``http://{website}/`` for one without a scheme, "" when there is none."""
    website = (identity.settings.website or "").strip()
    if not website:
        return ""
    return website if re.match(r"(?i)^https?://", website) else f"http://{website}/"


def export_name(identity: ExportIdentity) -> str:
    """The name export prose gives the organization: "Hoyack" under the seed's legal name (so the seed's text stays
    byte for byte), else the legal name; "" when there is none, and the prose then reads without a name."""
    legal_name = identity.settings.legal_name.strip()
    if legal_name == seed_identity().legal_name:
        return "Hoyack"
    return legal_name


# Proposer's own template sentences name the organization as "Hoyack" before one of these verbs (payment terms, scope
# and support sentences). "we" takes the plain verb.
_VOICE_RE = re.compile(r"\bHoyack (will|bills|expands|provides)\b")
_PLAIN_VERB = {"will": "will", "bills": "bill", "expands": "expand", "provides": "provide"}


_PLAIN_LABELS = {"| Blended billing rate | ": "| Hourly rate | ", "| Recommended weekly burn | ": "| Work each week | "}


def in_plain_words(line: str, identity: ExportIdentity | None = None) -> str:
    """A line of the Pricing summary with its label in plain words. The seed keeps its own labels, as with the voice; a
    draft of another organization that holds the older ones reads plain too, since every file passes here."""
    line = line.replace("| Estimated timeline | 1 weeks |", "| Estimated timeline | 1 week |")
    old = next((label for label in _PLAIN_LABELS if line.startswith(label)), None)
    if old is None or export_name(identity if identity is not None else current_identity()) == "Hoyack":
        return line
    return _PLAIN_LABELS[old] + line[len(old):]


def in_export_voice(text: str, identity: ExportIdentity | None = None) -> str:
    """Proposer's template sentences in the export identity's voice. The seed keeps "Hoyack" (byte for byte); another
    organization reads its legal name, or "we" ("We" opening a sentence) when it has none. Only the template phrases
    ("Hoyack will", "Hoyack bills", "Hoyack expands", "Hoyack provides") change."""
    name = export_name(identity if identity is not None else current_identity())
    if name == "Hoyack" or not text or "Hoyack" not in text:
        return text

    def voice(match: re.Match[str]) -> str:
        verb = match.group(1)
        if name:
            return f"{name} {verb}"
        before = text[:match.start()].rstrip(" \t*_")
        opening = not before or before[-1] in ":.!?\n>|"
        return f"{'We' if opening else 'we'} {_PLAIN_VERB[verb]}"

    return _VOICE_RE.sub(voice, text)


SEED_VENDOR = "Hoyack"
NEUTRAL_VENDOR = "the vendor"
# The structural form of the vendor in block labels and delimiters ("HOYACK OFFER" -> "VENDOR OFFER"). Never the
# workspace's own name: owner-entered text stays out of the labels a prompt's blocks are delimited by (T-11-08).
NEUTRAL_VENDOR_LABEL = "VENDOR"
_VENDOR_WORD_RE = re.compile(r"\bHoyack\b")
_VENDOR_LABEL_RE = re.compile(r"\bHOYACK\b")
_VENDOR_ATTRIBUTIVE_RE = re.compile(r"\bHoyack\s+(?=[A-Za-z])")


def vendor_name(identity: ExportIdentity | None = None) -> str:
    """The noun Proposer's own prompt templates call the vendor by: "Hoyack" under the seed identity; else the legal
    name; else Prepared by unless it is the neutral seed ("Proposal team"); else "the vendor"."""
    from app.services.org_settings_seed import NEUTRAL_PROFILE

    settings = (identity if identity is not None else current_identity()).settings
    legal_name = " ".join(settings.legal_name.split())
    if legal_name == seed_identity().legal_name:
        return SEED_VENDOR
    if legal_name:
        return legal_name
    prepared_by = " ".join((settings.prepared_by or "").split())
    if prepared_by and prepared_by != NEUTRAL_PROFILE.prepared_by:
        return prepared_by
    return NEUTRAL_VENDOR


def vendor_text(text: str, identity: ExportIdentity | None = None, *, attributive: bool = False) -> str:
    """One of Proposer's own prompt templates with the vendor named for the bound identity (Phase 11, 11-03).

    Under the seed the text is returned as is (byte for byte). Otherwise "Hoyack" (and so "Hoyack's") becomes
    vendor_name(), "The vendor" when it opens a sentence or a list item, and the label form "HOYACK" becomes "VENDOR".
    `attributive` is for templates that use the name as a modifier ("a Hoyack proposal", "Hoyack Proposal Writer"):
    with no name the modifier is dropped instead of reading "the vendor". Only template text may be passed: client,
    discovery, campaign or draft text is never rewritten."""
    if not text or ("Hoyack" not in text and "HOYACK" not in text):
        return text
    name = vendor_name(identity)
    if name == SEED_VENDOR:
        return text
    text = _VENDOR_LABEL_RE.sub(NEUTRAL_VENDOR_LABEL, text)
    if attributive and name == NEUTRAL_VENDOR:
        text = _VENDOR_ATTRIBUTIVE_RE.sub("", text)

    def noun(match: re.Match[str]) -> str:
        if name != NEUTRAL_VENDOR:
            return name
        before = match.string[:match.start()].rstrip(" \t*_")
        opening = not before or before[-1] in ".!?\n>|" or before == "-" or before.endswith("\n-")
        return "The vendor" if opening else name

    return _VENDOR_WORD_RE.sub(noun, text)


_SEED_VENDOR_NAME_RE = re.compile(r"(?i)\bHoyack\b(?:,?\s+LLC\b)?")
_OWN_TEAM = "our team"


def without_seed_vendor(text: str, identity: ExportIdentity | None = None) -> str:
    """Text a model wrote for a client document, with the maker of this app never named as the vendor: "Hoyack" becomes
    the workspace's own name, or "our team" when it has none. Unchanged for the Hoyack workspace. The caller decides
    first that the proposal itself does not state the name (it may be about Hoyack)."""
    if "hoyack" not in text.lower():
        return text
    name = vendor_name(identity)
    if SEED_VENDOR.lower() in name.lower():
        return text
    if name != NEUTRAL_VENDOR:
        return _SEED_VENDOR_NAME_RE.sub(lambda _: name, text)

    def team(match: re.Match[str]) -> str:
        before = text[:match.start()].rstrip(" \t*_")
        return "Our team" if not before or before[-1] in ".!?\n>|" else _OWN_TEAM

    return _SEED_VENDOR_NAME_RE.sub(team, text)


def _uploaded(value: str | None) -> Path | None:
    """An uploaded logo's file: the setting is its path under client_assets_dir (app.services.settings_store.store_logo).
    A value that leads outside that directory is no logo, and so is a stored SVG: uploads are PNG only now, and an SVG
    stored before that passed only a pattern check, so it is never embedded."""
    if not value or not value.lower().endswith(".png"):
        return None
    root = Path(get_settings().client_assets_dir)
    path = root / value
    try:
        inside = path.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        inside = False
    return path if inside else None


def logo_paths(identity: ExportIdentity) -> tuple[Path | None, Path | None]:
    """The (light, dark) logo files of an export: each uploaded file under client_assets_dir; else, only under Hoyack's
    legal name (the seed's), the bundled document_service.LOGO_PATH and its logo-dark.png sibling when it exists;
    otherwise None, and the export prints no logo. An uploaded file may still have to be fetched from the bucket
    (file_store.materialize) before it is read."""
    from app.services import document_service  # document_service imports this module

    settings = identity.settings
    light, dark = _uploaded(settings.logo_light), _uploaded(settings.logo_dark)
    if settings.legal_name == seed_identity().legal_name:
        bundled = Path(document_service.LOGO_PATH)
        bundled_dark = bundled.with_name("logo-dark.png")
        light = light or bundled
        dark = dark or (bundled_dark if bundled_dark.exists() else None)
    return light, dark
