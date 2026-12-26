"""The organization settings store: the only code that reads or writes org_settings and settings_event.

Rows are ``OrgSettingsRow`` (one per organization, plus the null row with no organization) and each version of a row
has one ``SettingsEvent``. A read resolves the organization (a proposal's, the one given, or the session's) and returns
its row's document; an organization with no row reads its starting values, which depend on its kind, and reading never
writes. A write creates the row first when there is none (version 1, a "created" event by the system), then bumps the
version and records one event with each changed field's old and new value. A write that changes nothing writes nothing.

A row may hold groups and keys a newer version of the app wrote (app.services.unknown_settings). A read leaves them out,
every write puts them back unchanged, and a log line only names them. An event records a changed field with what this
version does not know in it, so what goes with a removed signature or project is not lost; ``shown_history``, the
history a caller may see, leaves it out.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from northstar_auth import Principal
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from app.core import auth
from app.core.config import get_settings
from app.core.tenancy import organization_of
from app.models import AgentConfig, OrgSettingsRow, Proposal, SettingsEvent
from app.schemas.company_profile import CompanyProfile
from app.schemas.org_settings import (
    GROUPS, CommercialSettings, EstimationSettings, HourlyTerms, IdentitySettings, OrgSettings, PlanningTemplatesSettings,
    VisualsSettings, from_profile, zone_names,
)
from app.services import file_store, unknown_settings
from app.services.org_settings_seed import (
    NEUTRAL_PROFILE, neutral_contract, neutral_identity, seed_commercial, seed_contract, seed_document_defaults,
    seed_identity, seed_settings, signature_visuals,
)

LOGGER = logging.getLogger(__name__)

PROFILE_AGENT_KEY = "company_profile"  # the agentconfig rows the store replaced (alembic 0025)
CREATED_GROUP = "created"  # settings_group of the event that records a row's first version
SYSTEM_ACTOR_ID = "system"
SYSTEM_ACTOR_NAME = "System"
PROFILE_GROUP = "company_profile"  # settings_group of the event of a whole-profile write
UPGRADE_GROUP = "settings_upgrade"  # settings_group of the events alembic 0028 recorded
# Settings this version no longer has, in events recorded before they went (alembic 0027): still history.
RETIRED_FIELDS = frozenset({"commercial.default_payment_terms"})
_ATTEMPTS = 3


@dataclass(frozen=True)
class Actor:
    """Who a write is recorded as: ``updated_by`` and the event's actor."""

    id: str
    name: str


SYSTEM = Actor(SYSTEM_ACTOR_ID, SYSTEM_ACTOR_NAME)
SIGN_IN_OFF = Actor("sign-in-off", "Sign-in off")

DEFAULT_SETTINGS: OrgSettings = seed_settings(None)
# A client or partner organization: the commercial seed with no support offered, a rate floor of 0, the neutral
# (blank) identity and contract, and the seed's document defaults. Its covers start with the owner's own prompt.
NEUTRAL_SETTINGS: OrgSettings = from_profile(NEUTRAL_PROFILE, seed_commercial(None).model_copy(
    update={"default_billing_rate": None}), base=seed_settings(None).model_copy(
    update={"identity": neutral_identity(), "contract": neutral_contract(), "visuals": signature_visuals()}))


class VersionConflict(Exception):
    """The write expected another version than the stored one; ``current`` is the row as it is now."""

    def __init__(self, current: OrgSettingsRow) -> None:
        super().__init__(f"settings are at version {current.version}")
        self.current = current


def _null_rows(session: Session) -> list[OrgSettingsRow]:
    return list(session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id.is_(None))
                             .order_by(OrgSettingsRow.updated_at, OrgSettingsRow.id)).all())


# The keys added to a group after it was first released, each with the value that says it is not used.
LATER: dict[str, dict] = {"commercial": {"validity_off": False, "time_zone": None, "invoice_days": None}, "document_defaults": {"graphs": None, "notes": None}}
_NO_ESTIMATION = EstimationSettings().model_dump(mode="json")


def _next_estimation(old: EstimationSettings, sent) -> EstimationSettings:
    """A changed method is saved as its next version; estimates made with the version before keep their own copy."""
    if sent.methods is None:
        return old.model_copy(update={"default": sent.default})
    before = {method.key: method for method in old.methods}

    def numbered(method):
        known = before.get(method.key)
        if known is None:
            return method.model_copy(update={"version": 1})
        same = method.model_copy(update={"version": known.version}) == known
        return known if same else method.model_copy(update={"version": known.version + 1})

    return EstimationSettings(methods=[numbered(method) for method in sent.methods], default=sent.default)



def _without_unused(document: dict) -> dict:
    """The document without the later keys and the later group that are not used, so an older version can read it."""
    return {group: {key: value for key, value in values.items() if key not in LATER[group] or value != LATER[group][key]}
            if group in LATER else values
            for group, values in document.items() if group != "estimation" or values != _NO_ESTIMATION}


def _created(session: Session, organization_id, settings: dict) -> OrgSettingsRow:
    """A new row at version 1 and its "created" event by the system; the caller commits."""
    settings = _without_unused(settings)
    row = OrgSettingsRow(organization_id=organization_id, settings=settings, version=1, updated_by=SYSTEM_ACTOR_ID)
    session.add(row)
    session.add(SettingsEvent(organization_id=organization_id, version=1, actor_id=SYSTEM_ACTOR_ID,
                              actor_name=SYSTEM_ACTOR_NAME, settings_group=CREATED_GROUP, changes=[]))
    return row


def _stored_hourly(terms) -> HourlyTerms | None:
    """The hourly terms of a stored default_payment_terms of any type: its advance and due days, as alembic 0027 keeps
    them; None when it holds none that are valid."""
    if not isinstance(terms, dict):
        return None
    try:
        return HourlyTerms(advance_percent=terms.get("advance_percent", 20), net_days=terms.get("net_days"))
    except ValueError:
        return None


def _stored_commercial(session: Session, organization_id, stored: dict) -> dict:
    """The commercial group of a stored profile: the organization's seed, with the profile's support percent and its
    default payment terms (as the hourly terms) when it has them."""
    commercial = seed_commercial(session, organization_id)
    update: dict = {}
    if "default_support_annual_percent" in stored:
        update["default_support_annual_percent"] = stored["default_support_annual_percent"]
    hourly = _stored_hourly(stored.get("default_payment_terms"))
    if hourly is not None:
        update["payment_terms"] = commercial.payment_terms.model_copy(update={"hourly": hourly}).model_dump()
    return CommercialSettings.model_validate({**commercial.model_dump(), **update}).model_dump(mode="json")


def _starting_identity_and_contract(organization_id: UUID | None) -> tuple[IdentitySettings, BaseModel]:
    """The identity and contract a leftover profile's row starts from: the seed for the null row and an internal
    organization, the neutral blanks for any other (as starting_settings decides)."""
    if organization_id is None or auth.organization_kind(organization_id) == "internal":
        return seed_identity(), seed_contract()
    return neutral_identity(), neutral_contract()


def _known_fields(session: Session, profile: AgentConfig) -> dict:
    """A stored profile regrouped, with only the fields the groups have: alembic 0025's rule, on SQLite. The commercial
    group is always whole: what the profile does not hold comes from the organization's seed (alembic 0027's rule).
    So are the identity (beyond what the profile holds), contract and document-defaults groups (alembic 0028's)."""
    try:
        stored = json.loads(profile.settings_json)
    except (TypeError, ValueError):
        stored = None
    if not isinstance(stored, dict):
        LOGGER.warning("org_settings.copy_failed organization_id=%s", profile.organization_id or "none")
        stored = {}
    grouped = {group: {name: stored[name] for name in model.model_fields if name in stored}
               for group, model in GROUPS.items() if group != "commercial"}
    try:
        grouped["commercial"] = _stored_commercial(session, profile.organization_id, stored)
    except ValueError:
        LOGGER.warning("org_settings.copy_failed organization_id=%s", profile.organization_id or "none")
        grouped["commercial"] = seed_commercial(session, profile.organization_id).model_dump(mode="json")
    identity, contract = _starting_identity_and_contract(profile.organization_id)
    grouped["identity"] = {**identity.model_dump(mode="json"), **grouped["identity"]}
    grouped["contract"] = contract.model_dump(mode="json")
    grouped["document_defaults"] = seed_document_defaults().model_dump(mode="json")
    return {group: values for group, values in grouped.items() if values}


def _seed(session: Session) -> None:
    profiles = session.exec(select(AgentConfig).where(AgentConfig.agent_key == PROFILE_AGENT_KEY)).all()
    have = set(session.exec(select(OrgSettingsRow.organization_id)).all())
    for profile in profiles:
        if profile.organization_id not in have:
            _created(session, profile.organization_id, _known_fields(session, profile))
            have.add(profile.organization_id)
        session.delete(profile)
    if None not in have:
        _created(session, None, seed_settings(session).model_dump(mode="json"))
    session.commit()


def ensure_null_row(session: Session) -> OrgSettingsRow:
    """The null row, after the startup seed: every `company_profile` agent-config row left (SQLite never runs 0025)
    is copied into its organization's row unless that row exists, and all of them are deleted; a missing null row is
    created from the seed (app.services.org_settings_seed.seed_settings, which reads the active proposal_writer
    config). Each new row is version 1 with a "created" event. It commits.

    Another process seeding at the same time wins the insert: this one rolls back and reads again. Where two null rows
    exist (SQLite does not hold NULLs unique) the oldest is the one.
    """
    for attempt in range(_ATTEMPTS):
        try:
            _seed(session)
            break
        except IntegrityError:
            session.rollback()
            if attempt == _ATTEMPTS - 1:
                raise
    return _null_rows(session)[0]


def actor_of(principal: Principal | None) -> Actor:
    """The actor of a caller: sign-in off, a person, or a machine key (named by its organization)."""
    if principal is None:
        return SIGN_IN_OFF
    if principal.person is None:
        return Actor("api-key", principal.organization_slug)
    return Actor(str(principal.person.person_id), principal.person.display_name)


def organization_for(session: Session, of: Proposal | UUID | None) -> UUID | None:
    """A proposal's organization (None for a proposal with none: it reads the null row), the one given, or the session's."""
    if isinstance(of, Proposal):
        return of.organization_id
    return organization_of(session) if of is None else of


def _row(session: Session, organization_id: UUID | None) -> OrgSettingsRow | None:
    if organization_id is None:
        return next(iter(_null_rows(session)), None)
    return session.exec(select(OrgSettingsRow).where(OrgSettingsRow.organization_id == organization_id)).first()


# The cover prompt of every workspace that set none: the owner's own (2026-12-25). Until then a client or partner
# workspace started from the neutral one, which its row then holds.
DEFAULT_VISUAL_PRESET: Literal["signature", "neutral"] = "signature"


def _chose_visuals(row: OrgSettingsRow) -> bool:
    """Whether somebody ever saved a cover style there, in Settings, in the setup or by a reset: each is an event of its
    own. The row alone cannot say it: a workspace made before 2026-12-25 was given the neutral prompt in full."""
    session = object_session(row)
    return session is None or session.exec(select(SettingsEvent.id).where(
        SettingsEvent.organization_id == row.organization_id, SettingsEvent.settings_group == "visuals").limit(1)).first() is not None


_reported: set[tuple] = set()  # what _known_document has logged, so a read does not repeat it


def _known_document(row: OrgSettingsRow) -> dict:
    """The row's document without what a newer version of the app added. The names of the keys left out are logged,
    once per organization in a process; their values never are. A time zone this server has no data for is refused when
    it is saved, and reads as none: a stored one must not close the settings."""
    document, unknown = unknown_settings.known(OrgSettings, row.settings)
    zone = document.get("commercial", {}).get("time_zone")
    if zone is not None and zone not in zone_names():
        document["commercial"] = {**document["commercial"], "time_zone": None}
        unknown = [*unknown, "commercial.time_zone"]
    if unknown and (seen := (row.organization_id, *unknown)) not in _reported:
        _reported.add(seen)
        LOGGER.warning("org_settings.unknown_keys_kept organization_id=%s keys=%s", row.organization_id or "none",
                       ",".join(unknown))
    return document


def resolved_settings(row: OrgSettingsRow) -> OrgSettings:
    """Resolve the old neutral cover prompt without modifying stored JSON, versions or history: where nobody chose it, the
    default stands in its place. A workspace that chose Neutral on purpose keeps it, and a customized legacy style keeps
    its palette with neutral direction.
    """
    settings = OrgSettings.model_validate(_known_document(row))
    if settings.visuals == VisualsSettings() and (
            "scene_direction" not in settings.visuals.model_fields_set or not _chose_visuals(row)):
        settings.visuals = signature_visuals()
    return settings


def starting_settings(session: Session, organization_id: UUID) -> OrgSettings:
    """What an organization with no row starts from. An internal organization copies the null row (the defaults when
    there is none); a client, a partner or an organization of unknown kind (sign-in off, an id core does not know)
    starts from the neutral defaults, never from the internal values."""
    if auth.organization_kind(organization_id) == "internal":
        null = _row(session, None)
        initial = resolved_settings(null) if null else DEFAULT_SETTINGS.model_copy(deep=True)
        # Workspace-authored guidance is never inherited from an installation's unscoped settings.
        initial.planning_templates = PlanningTemplatesSettings()
        initial.estimation = EstimationSettings()
        if initial.document_defaults.document_profile.startswith("ws_"):
            initial.document_defaults.document_profile = "general"
        return initial
    return NEUTRAL_SETTINGS.model_copy(deep=True)


def get_org_settings(session: Session, of: Proposal | UUID | None) -> OrgSettings:
    """The settings document of the organization `of` resolves to. It never writes or flushes."""
    organization_id = organization_for(session, of)
    row = _row(session, organization_id)
    if row is not None:
        return resolved_settings(row)
    if organization_id is not None:
        return starting_settings(session, organization_id)
    return DEFAULT_SETTINGS.model_copy(deep=True)


def review_snapshot(session: Session, organization_id: UUID) -> tuple[OrgSettings, int]:
    """Read the reviewed values and their version from one row. New org rows start at version 1."""
    row = _row(session, organization_id)
    if row is None:
        return starting_settings(session, organization_id), 1
    return resolved_settings(row), row.version


def current_version(session: Session, of: Proposal | UUID | None) -> int:
    """The version of the settings row `of` resolves to, following `get_org_settings`: the organization's own row; else
    the null row for an internal organization or none; else 1 (the neutral starting values); 1 when there is no row at
    all. It never writes or flushes."""
    organization_id = organization_for(session, of)
    row = _row(session, organization_id)
    if row is None and (organization_id is None or auth.organization_kind(organization_id) == "internal"):
        row = _row(session, None)
    return row.version if row is not None else 1


def ensure_org_row(session: Session, organization_id: UUID | None) -> OrgSettingsRow:
    """The organization's row (None: the null row), created from its starting values as version 1 with a "created"
    event by the system when there is none. It commits. Another request creating the row at the same time wins the
    insert: this one rolls back its row and event and reads the winner's."""
    if organization_id is None:
        return ensure_null_row(session)
    row = _row(session, organization_id)
    if row is not None:
        return row
    row = _created(session, organization_id, starting_settings(session, organization_id).model_dump(mode="json"))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        row = _row(session, organization_id)
        if row is None:
            raise
    return row


def diff_group(group: str, old: BaseModel, new: BaseModel) -> list[dict]:
    """One change per top-level field of the group that differs, in field order, with JSON values."""
    before, after = old.model_dump(mode="json"), new.model_dump(mode="json")
    return [{"field": f"{group}.{name}", "old": before[name], "new": after[name]}
            for name in GROUPS[group].model_fields if before[name] != after[name]]


def _whole(change: dict, stored: dict, saved: dict) -> dict:
    """The change of one field with the keys this version does not know in its old and its new value."""
    group, _, name = change["field"].partition(".")
    return {"field": change["field"], **{
        side: unknown_settings.keep_field(GROUPS[group], name, document.get(group, {}).get(name), change[side])
        for side, document in (("old", stored), ("new", saved))}}


def _write(session: Session, organization_id: UUID | None, change: Callable[[OrgSettings], OrgSettings],
           settings_group: str, *, expected_version: int | None, actor: Actor,
           unchanged: list[dict] | None = None) -> OrgSettingsRow:
    """Applies `change` to the locked row: a conflict on a stale version, nothing on no change (unless `unchanged`
    gives the changes to record then), else one version and one event. An exception from `change` rolls back."""
    row_id = ensure_org_row(session, organization_id).id
    row = session.exec(select(OrgSettingsRow).where(OrgSettingsRow.id == row_id).with_for_update()
                       .execution_options(populate_existing=True)).one()
    if expected_version is not None and expected_version != row.version:
        session.rollback()
        raise VersionConflict(row)
    from app.services.planning_documents.templates import check_settings_write

    old = resolved_settings(row)
    try:
        new = change(old)
        check_settings_write(old, new)
    except Exception:
        session.rollback()
        raise
    changes = [item for group in GROUPS for item in diff_group(group, getattr(old, group), getattr(new, group))]
    changes = changes or list(unchanged or [])
    if not changes:
        session.rollback()
        return row
    document = _without_unused(new.model_dump(mode="json"))
    # A change to a different group must not silently migrate a legacy cover preference.
    if settings_group != "visuals" and old.visuals == new.visuals:
        if "visuals" in row.settings:
            document["visuals"] = row.settings["visuals"]
        else:
            document.pop("visuals")
    # Not changed: it stays exactly as stored, with all that this version does not read in it.
    if "estimation" in row.settings and old.estimation == new.estimation:
        document["estimation"] = row.settings["estimation"]
    # A stored zone this server does not know was read as none: it stays until another one is chosen.
    zone = row.settings.get("commercial", {}).get("time_zone")
    if zone is not None and old.commercial.time_zone is None and new.commercial.time_zone is None:
        document["commercial"]["time_zone"] = zone
    stored, row.settings = row.settings, unknown_settings.keep(OrgSettings, row.settings, document)
    changes = [_whole(item, stored, row.settings) for item in changes]
    row.version += 1
    row.updated_by = actor.id
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.add(SettingsEvent(organization_id=row.organization_id, version=row.version, actor_id=actor.id,
                              actor_name=actor.name, settings_group=settings_group, changes=changes))
    session.commit()
    session.refresh(row)
    return row


def _without(items: list, current) -> list:
    return [item for item in items if item != current]


def carry_identity_history(old: IdentitySettings, new: IdentitySettings) -> IdentitySettings:
    """The identity a save stores: `new`, with the server's own fields kept. The histories are always the stored ones:
    a signature or address the save replaces is added (unless it is already there, or is no signature or no
    address), and the new current one is taken out. The logos keep their stored paths unless the save sends None
    (the default logo); only the logo upload sets a path."""
    signatures, addresses = list(old.signature_history), list(old.address_history)
    if old.signature is not None and old.signature != new.signature and old.signature not in signatures:
        signatures.append(old.signature)
    if old.address_lines and old.address_lines != new.address_lines and old.address_lines not in addresses:
        addresses.append(list(old.address_lines))
    return new.model_copy(update={
        "signature_history": _without(signatures, new.signature),
        "address_history": _without(addresses, new.address_lines),
        "logo_light": None if new.logo_light is None else old.logo_light,
        "logo_dark": None if new.logo_dark is None else old.logo_dark,
    })


def _merged_group(old: OrgSettings, group: str, update: Callable[[BaseModel], dict]) -> OrgSettings:
    model = GROUPS[group]

    def merge(previous: dict, changes: dict) -> dict:
        result = previous.copy()
        for name, value in changes.items():
            if isinstance(value, dict) and isinstance(previous.get(name), dict):
                value = merge(previous[name], value)
            result[name] = value
        return result

    current = getattr(old, group)
    patch = dict(update(current.model_copy(deep=True)))
    if group == "identity":
        for field in ("logo_light", "logo_dark", "signature_history", "address_history"):
            patch.pop(field, None)
    replacement = model.model_validate(merge(current.model_dump(mode="json"), patch))
    if group == "identity":
        replacement = carry_identity_history(current, replacement)
    return old.model_copy(update={group: replacement})


def _kept_kind(session: Session, organization_id: UUID | None, group: str, settings: BaseModel | dict) -> list[dict]:
    """The change to record for a save that changes nothing: a kind of work that is asked again, and was saved as it is."""
    if group != "document_defaults":
        return []
    from app.services.industries import renamed

    said = settings.get("document_profile") if isinstance(settings, dict) else settings.document_profile
    asked = said == renamed.SPLIT and renamed.asked_again(session, organization_id, get_org_settings(session, organization_id))
    return renamed.same_again() if asked else []


def merge_group(session: Session, organization_id: UUID, group: str,
                update: Callable[[BaseModel], dict], *, actor: Actor) -> OrgSettingsRow:
    """Apply a reviewed partial update to the locked group in one version and event.

    The callback reads a detached copy, so it can compare the latest values with the reviewed
    snapshot without mutating the audit baseline. Lists replace whole fields. Missing leaves survive.
    """
    kept: list[dict] = []

    def change(old: OrgSettings) -> OrgSettings:
        def patch(current: BaseModel) -> dict:
            said = update(current)
            kept.extend(_kept_kind(session, organization_id, group, said))
            return said

        return _merged_group(old, group, patch)

    return _write(session, organization_id, change, group, expected_version=None, actor=actor, unchanged=kept)


def write_group(session: Session, organization_id: UUID | None, group: str, value: BaseModel, *,
                expected_version: int | None, actor: Actor) -> OrgSettingsRow:
    """Replaces one group. KeyError for an unknown group, pydantic.ValidationError for a value the document refuses,
    VersionConflict when `expected_version` is given and is not the stored one. It commits."""
    GROUPS[group]  # noqa: B018  (an unknown group is a KeyError before anything is read or written)
    replacement = GROUPS[group].model_validate(value.model_dump(mode="json", exclude_none=group == "estimation"))

    def change(old: OrgSettings) -> OrgSettings:
        if group == "visuals":
            # Older clients only send style_prompt. Merge into the locked version, and reserve {} for reset.
            patch = value.model_dump(exclude_unset=True)
            if patch:
                return _merged_group(old, group, lambda _: patch)
            return old.model_copy(update={"visuals": signature_visuals()})
        if group == "estimation":  # an older app sends only the choice: the workspace's own methods stay
            return old.model_copy(update={group: _next_estimation(old.estimation, value)})
        if group in LATER:  # an older app does not send the later keys: they stay as they are
            kept = {key: getattr(getattr(old, group), key) for key in LATER[group] if key not in value.model_fields_set}
            return old.model_copy(update={group: replacement.model_copy(update=kept)})
        updated = carry_identity_history(old.identity, replacement) if group == "identity" else replacement
        return old.model_copy(update={group: updated})

    return _write(session, organization_id, change, group, expected_version=expected_version, actor=actor,
                  unchanged=_kept_kind(session, organization_id, group, replacement))


def write_profile(session: Session, organization_id: UUID | None, profile: CompanyProfile, *,
                  expected_version: int | None, actor: Actor) -> OrgSettingsRow:
    """Replaces every group from a company profile, as one version and one "company_profile" event. The fields a
    profile does not hold (most of the commercial and identity groups, the contract and document defaults) keep their
    stored values. ValueError for default payment terms other than
    deposit_monthly (app.schemas.org_settings.hourly_from_profile). It commits."""
    return _write(session, organization_id, lambda old: from_profile(profile, old.commercial, base=old), PROFILE_GROUP,
                  expected_version=expected_version, actor=actor)


LogoVariant = Literal["light", "dark"]
LogoSuffix = Literal[".png", ".svg"]


def logo_file(organization_id: UUID | None, variant: LogoVariant, suffix: LogoSuffix) -> str:
    """Where an uploaded logo lives, relative to client_assets_dir: the value its identity setting holds."""
    return f"branding/{organization_id or 'default'}/logo-{variant}{suffix}"


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)
    file_store.discard(path)


def lock_version(session: Session, organization_id: UUID) -> int:
    """Hold the reviewed settings baseline through a multi-group apply, including commercial saves."""
    row = ensure_org_row(session, organization_id)
    return session.exec(select(OrgSettingsRow.version).where(
        OrgSettingsRow.id == row.id).with_for_update()).one()


@dataclass
class LogoPublication:
    """The outer transaction decides which file is live. Never overwrite the current logo in a savepoint."""
    candidate: Path | None = None
    previous: Path | None = None

    def cleanup(self, session: Session, organization_id: UUID) -> None:
        if self.candidate is None:
            return
        # Verify the committed paths under the same lock used by uploads. A concurrent upload
        # may already have reused a conventional logo-light.png name. If in doubt, keep both.
        try:
            with Session(session.get_bind()) as check:
                row = check.exec(select(OrgSettingsRow).where(
                    OrgSettingsRow.organization_id == organization_id).with_for_update()).first()
                identity = row.settings["identity"] if row else {}
                root = Path(get_settings().client_assets_dir)
                active = {root / identity[k] for k in ("logo_light", "logo_dark") if identity.get(k)}
                for path in (self.previous, self.candidate):
                    if path and path not in active:
                        _remove(path)
        except (SQLAlchemyError, OSError, file_store.StorageError):
            LOGGER.warning("Deferred cleanup of an unreferenced setup logo.")


def store_logo(session: Session, *, organization_id: UUID | None, variant: LogoVariant, content: bytes,
               suffix: LogoSuffix, actor: Actor, expected_version: int,
               identity_update: Callable[[IdentitySettings], dict] | None = None,
               publication: LogoPublication | None = None) -> OrgSettingsRow:
    """Stores an uploaded logo (content already checked) and points the identity's logo_{variant} at it, as one
    version and one "identity" event, even when the path is the one already stored (a new file under the same name).

    The file is written and put in the bucket only once the version is known to be current, so a VersionConflict
    writes nothing. file_store.StorageError when the bucket refuses: the file on disk is put back as it was and the
    row is unchanged. A logo of the variant stored under the other suffix is removed (disk and bucket) once the new one
    is saved. It commits."""
    root = Path(get_settings().client_assets_dir)
    relative = logo_file(organization_id, variant, suffix)
    if publication is not None:
        relative = f"branding/{organization_id}/logo-{variant}-{uuid4().hex}{suffix}"
    field = f"logo_{variant}"
    target = root / relative
    replaced: list[str | None] = []

    def change(old: OrgSettings) -> OrgSettings:
        # Validate all accepted identity changes before publishing a file. Record them and the logo together.
        if identity_update is not None:
            old = _merged_group(old, "identity", identity_update)
        replaced.append(getattr(old.identity, field))
        if publication is not None:
            publication.candidate = target
        before = target.read_bytes() if target.is_file() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        try:
            file_store.publish(target)
        except file_store.StorageError:
            if before is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(before)
            raise
        return old.model_copy(update={"identity": old.identity.model_copy(update={field: relative})})

    row = _write(session, organization_id, change, "identity", expected_version=expected_version, actor=actor,
                 unchanged=[{"field": f"identity.{field}", "old": relative, "new": relative}])
    previous = replaced[0] if replaced else None
    if previous and previous != relative and previous.startswith(f"branding/{organization_id or 'default'}/logo-"):
        if publication is not None:
            publication.previous = root / previous
        else:
            _remove(root / previous)
    return row


def history(session: Session, organization_id: UUID | None, limit: int = 50, *,
            before: int | None = None) -> list[SettingsEvent]:
    """The organization's events (None: the null row's), newest first, as they are stored; with `before`, the ones
    older than that version. ``shown_history`` is what a caller may see."""
    where = SettingsEvent.organization_id.is_(None) if organization_id is None \
        else SettingsEvent.organization_id == organization_id
    query = select(SettingsEvent).where(where)
    if before is not None:
        query = query.where(SettingsEvent.version < before)
    return list(session.exec(query.order_by(SettingsEvent.version.desc()).limit(limit)).all())


def shown_history(session: Session, organization_id: UUID | None,
                  limit: int = 50) -> list[tuple[SettingsEvent, str, list[dict]]]:
    """The newest `limit` events that have something to show, each with the group and the changes to show."""
    found: list[tuple[SettingsEvent, str, list[dict]]] = []
    page, before = max(limit, 50), None
    while len(found) < limit:
        events = history(session, organization_id, page, before=before)
        found += [(event, *shown) for event in events if (shown := shown_changes(event)) is not None]
        if len(events) < page:
            break
        before = events[-1].version
    return found[:limit]


def shown_changes(event: SettingsEvent) -> tuple[str, list[dict]] | None:
    """An event's group and changes as this version may show them, without the settings and keys a newer version of the
    app recorded; None for an event that then has nothing left to show. An event of a group this version does not have
    is shown under the group of its first change that it does."""
    shown = []
    for change in event.changes:
        group, _, name = change["field"].partition(".")
        model = GROUPS.get(group)
        if change["field"] in RETIRED_FIELDS:
            shown.append(change)
        elif model is not None and (not name or name in model.model_fields):
            old, new = (unknown_settings.known_field(model, name, change[side]) for side in ("old", "new"))
            if old != new or change["old"] == change["new"]:  # a new logo under the same name is recorded as no change
                shown.append({"field": change["field"], "old": old, "new": new})
    if event.changes and not shown:
        return None
    if event.settings_group in {*GROUPS, CREATED_GROUP, PROFILE_GROUP, UPGRADE_GROUP}:
        return event.settings_group, shown
    return (shown[0]["field"].partition(".")[0], shown) if shown else None
