"""Builds the defaults a proposal is stamped with (spec 7.5) from today's sources.

Payment terms come from the organization's profile, quote terms from its commercial settings' quote defaults
(Settings, Proposals, Commercial) and the MSA part from its contract settings; the settings version is the one the
settings were read at.

The readers below give the payment, quote and MSA resolvers their bottom layer from the stored snapshot. A proposal
with no snapshot (created before the deploy and not yet backfilled) resolves exactly as today, with a warning.

Defaults a newer version of the app stamped stay stored (app.services.unknown_settings): a read leaves them out and a
redraft keeps them.

A redraft (`write_jobs.call_writer`, never planning documents, a section regeneration, a draft edit or the adversarial
revision) refreshes the snapshot to today's defaults before the writer runs, and puts the previous one back when the
writer raises or saves no draft (`UNDRAFTED_STATUSES`), so a failed redraft leaves the existing
draft's export where it was. `snapshot["settings_version"]` is the version the current draft was written under; the
definition manifests record the same version as their last entry.

`backfill` gives every proposal with no snapshot the defaults that apply to its organization today
(`python -m scripts.defaults_snapshot_backfill`). Step 5 must not make payment terms, quote defaults or MSA defaults
editable until the backfill's `--check` reports `unfilled: 0` on the live database.
"""
import logging
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, update
from sqlmodel import Session, select

from app.models import AgentRun, Proposal
from app.schemas.defaults_snapshot import DRIFT_LABELS, DefaultsSnapshot, MsaFieldDefaults, SettingsDrift, SettingsDriftField
from app.schemas.invoice_days import InvoiceDays
from app.schemas.org_settings import ContractSettings
from app.schemas.payment_terms import PaymentTerms
from app.schemas.quote import QuoteTerms
from app.services import msa_fields, settings_store, unknown_settings
from app.services.company_profile import get_profile
from app.services.org_settings_seed import seed_contract

logger = logging.getLogger(__name__)


def msa_defaults_of(contract: ContractSettings, provider: str = "Hoyack") -> MsaFieldDefaults:
    """The MSA defaults record of a contract group: its nine placeholder values, and the six no setting owns from
    `msa_fields.DEFAULTS` (the early termination payment days are 30)."""
    fixed = {key: value for key, value in msa_fields.DEFAULTS.items() if key != "early_termination_payment_days"}
    fixed.update(msa_fields.provider_definitions(fixed, provider))
    return MsaFieldDefaults(**contract.msa_field_defaults.as_placeholders(), **fixed, early_termination_payment_days=30)


# What a proposal with no snapshot, and a bare template fill, resolve: the seed, as before the contract was a setting.
LEGACY_MSA_DEFAULTS = msa_defaults_of(seed_contract())


def settings_version(session: Session, organization_id: UUID | None) -> int:
    """The organization's settings version: the only call into the store's versions."""
    return settings_store.current_version(session, organization_id)


def current_defaults(session: Session, organization_id: UUID | None) -> DefaultsSnapshot:
    """The defaults that apply today to a proposal of the organization. It never writes."""
    from app.services.identity import ExportIdentity, export_name

    settings = settings_store.get_org_settings(session, organization_id)
    provider = export_name(ExportIdentity(settings.identity, organization_id)) or "the provider"
    return DefaultsSnapshot(
        settings_version=settings_version(session, organization_id),
        payment_terms=get_profile(session, organization_id).default_payment_terms,
        quote_terms=settings.commercial.quote_defaults,
        msa_fields=msa_defaults_of(settings.contract, provider),
    )


# A writer run in one of these saved no draft. Every other status is a saved draft that becomes the proposal's current
# draft: "completed", "needs_review", "edited", "fallback" (the deterministic draft written when Hermes fails) and the
# free-form Upwork review error the writer stores as the status of a draft that failed that review.
UNDRAFTED_STATUSES = ("failed", "running")


def _leaf(snapshot: DefaultsSnapshot, path: str):
    """The value at a `DRIFT_LABELS` path, as plain data (`payment_terms` is read whole)."""
    value = snapshot
    for part in path.split("."):
        value = getattr(value, part)
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


def changed_fields(old: DefaultsSnapshot, new: DefaultsSnapshot) -> list[str]:
    """The `DRIFT_LABELS` paths whose values differ between two snapshots, in display order."""
    return [path for path in DRIFT_LABELS if _leaf(old, path) != _leaf(new, path)]


def drift(session: Session, proposal: Proposal) -> SettingsDrift:
    """Whether the defaults moved on since the proposal's current draft was written. It never writes.

    A version moved only by identity or branding, which apply at every export anyway, lists no field and raises no
    warning. A proposal with no draft (or no snapshot) has nothing to warn about.
    """
    current = current_defaults(session, settings_store.organization_for(session, proposal))
    snapshot = proposal.defaults
    drafted = snapshot is not None and session.exec(
        select(AgentRun.id).where(AgentRun.proposal_id == proposal.id, AgentRun.agent_name == "proposal_writer",
                                  AgentRun.status.not_in(UNDRAFTED_STATUSES))  # type: ignore[attr-defined]
    ).first() is not None
    draft_version = snapshot.settings_version if drafted else None
    fields = changed_fields(snapshot, current) if drafted else []
    return SettingsDrift(
        draft_settings_version=draft_version,
        current_settings_version=current.settings_version,
        changed=draft_version is not None and draft_version != current.settings_version and fields != [],
        fields=[SettingsDriftField(path=path, label=DRIFT_LABELS[path]) for path in fields],
    )


def _locked(session: Session, proposal_id: UUID) -> Proposal | None:
    """The proposal as it is stored now, its row locked until the commit (a no-op on SQLite), so a choice someone saves
    meanwhile waits for this write or is seen by it. NO KEY UPDATE: rows that only refer to it are not held up."""
    return session.exec(select(Proposal).where(Proposal.id == proposal_id).with_for_update(key_share=True)
                        .execution_options(populate_existing=True)).first()


OWN = ("shows", "invoice_days")  # the proposal's own choices: no defaults of the organization


def _showing(snapshot: dict, live: dict | None) -> dict:
    """`snapshot` with what the proposal shows now, as `live` holds it. That is the proposal's own choice, not a default,
    so neither a redraft nor a failed one changes it. A proposal from before the choice still has none."""
    rest = {key: value for key, value in snapshot.items() if key not in OWN}
    return {**rest, **{key: live[key] for key in OWN if live and key in live}}


def refresh_for_redraft(session: Session, proposal_id: UUID) -> dict | None:
    """Set the proposal's snapshot to the defaults that apply today, before a redraft, and commit; returns the previous
    snapshot (None when there was none) for `restore_snapshot`. What the previous one holds that this version does not
    know (a newer version's choices for this proposal) stays, and so does what the proposal shows. A missing proposal is
    left to the writer to report."""
    proposal = _locked(session, proposal_id)
    if proposal is None:
        return None
    previous = proposal.defaults_snapshot
    today = current_defaults(session, settings_store.organization_for(session, proposal)).model_dump(mode="json")
    proposal.defaults_snapshot = _showing(unknown_settings.keep(DefaultsSnapshot, previous, today), previous)
    session.add(proposal)
    session.commit()
    return previous


def restore_snapshot(session: Session, proposal_id: UUID, previous: dict | None) -> None:
    """Put back the snapshot a redraft replaced (the redraft raised or did not end in a draft), and commit. What the
    proposal shows stays as it is now: someone may have changed it while the redraft ran."""
    proposal = _locked(session, proposal_id)
    if proposal is None:
        return
    proposal.defaults_snapshot = None if previous is None else _showing(previous, proposal.defaults_snapshot)
    session.add(proposal)
    session.commit()


def settings_version_entry(session: Session, proposal: Proposal) -> dict:
    """The definition manifest's last entry: the settings version of the proposal's organization today. The definition
    hash covers it, so settings saved between a preview and Generate make the preview stale."""
    return {"settings_version": settings_version(session, settings_store.organization_for(session, proposal))}


def starting_shows(session: Session, organization_id: UUID | None) -> dict:
    """What a new proposal of the organization shows: its list in Settings, else the list every workspace starts with.
    Only a new proposal gets it: an older one, redrafted or filled in, keeps printing what it printed."""
    from app.services.charts import choices

    chosen = settings_store.get_org_settings(session, organization_id).document_defaults
    graphs = choices.starting(organization_id) if chosen.graphs is None else list(chosen.graphs)
    shows = {"v": 1, "drawings": "new", "graphs": graphs, "cover": None}
    return shows if chosen.notes is None else {**shows, "notes": list(chosen.notes)}


def starting_invoice_days(session: Session, organization_id: UUID | None) -> dict:
    """When the monthly invoices of a new proposal go out: the workspace's choice in Settings, else on the 1st of each
    month. Only a new proposal gets it: an older one keeps its invoice days until a person chooses on it."""
    chosen = settings_store.get_org_settings(session, organization_id).commercial.invoice_days
    return (chosen or InvoiceDays()).model_dump(mode="json", exclude_none=True)


def invoice_days(proposal: Proposal | None) -> InvoiceDays | None:
    """The proposal's own choice of invoice days; None for a proposal from before the choice."""
    snapshot = proposal.defaults if proposal is not None else None
    return snapshot.invoice_days if snapshot is not None else None


def set_invoice_days(session: Session, proposal: Proposal, days: InvoiceDays) -> None:
    """A person's choice for this proposal; the caller commits. The whole dict is assigned: the column is not mutable in place."""
    proposal.defaults_snapshot = {**(proposal.defaults_snapshot or current_defaults(session, settings_store.organization_for(session, proposal)).model_dump(mode="json")),
                                  "invoice_days": days.model_dump(mode="json", exclude_none=True)}
    session.add(proposal)


def stamp_new_proposal(session: Session, proposal: Proposal) -> None:
    """Stamp a proposal that is about to be added with the defaults that apply today. A snapshot already present is kept.

    A proposal not yet flushed has no organization when the session is scoped (the before-flush hook assigns the
    session's), so a missing one resolves to the session's, as `organization_for` does for None. The whole dict is
    assigned: the JSON column is not mutable in place.
    """
    if proposal.defaults_snapshot is None:
        organization_id = settings_store.organization_for(session, proposal.organization_id)
        proposal.defaults_snapshot = {**current_defaults(session, organization_id).model_dump(mode="json"),
                                      "shows": starting_shows(session, organization_id),
                                      "invoice_days": starting_invoice_days(session, organization_id)}


def _snapshot(proposal: Proposal) -> DefaultsSnapshot | None:
    """The proposal's snapshot; None, with a warning, when the column is null (the legacy fallback the readers take)."""
    snapshot = proposal.defaults
    if snapshot is None:
        logger.warning("proposal %s has no defaults_snapshot; run python -m scripts.defaults_snapshot_backfill", proposal.id)
    return snapshot


def snapshot_payment_terms(proposal: Proposal, fallback: PaymentTerms | None) -> PaymentTerms | None:
    """The snapshot's payment terms (before the Upwork conversion); `fallback` only when the proposal has no snapshot."""
    snapshot = _snapshot(proposal)
    return fallback if snapshot is None else snapshot.payment_terms


def snapshot_quote_terms(proposal: Proposal) -> QuoteTerms:
    """The snapshot's quote terms, else today's `QuoteTerms()`."""
    snapshot = _snapshot(proposal)
    return QuoteTerms() if snapshot is None else snapshot.quote_terms


def snapshot_msa_defaults(proposal: Proposal | None) -> MsaFieldDefaults:
    """The snapshot's MSA defaults, else the seed's (`LEGACY_MSA_DEFAULTS`). No proposal (a bare template fill) has no snapshot to read."""
    snapshot = _snapshot(proposal) if proposal is not None else None
    return LEGACY_MSA_DEFAULTS if snapshot is None else snapshot.msa_fields


@dataclass(frozen=True)
class BackfillResult:
    """How many proposals a backfill gave a snapshot, and how many already had one."""
    filled: int
    already: int


def _unstamped():
    return Proposal.defaults_snapshot.is_(None)  # type: ignore[union-attr]


def unfilled(session: Session) -> int:
    """How many proposals have no snapshot (a SQL-null column)."""
    return session.exec(select(func.count()).select_from(Proposal).where(_unstamped())).one()


def backfill(session: Session, *, dry_run: bool = False) -> BackfillResult:
    """Give every proposal with no snapshot the defaults that apply to its organization today; rows that have one are
    not touched, so a second run fills none. The defaults are computed once per organization.

    The session must be unscoped (`Session(db.engine)`), so it sees every organization's proposals. It commits, or,
    with `dry_run`, counts the same rows and rolls back.
    """
    already = session.exec(select(func.count()).select_from(Proposal).where(~_unstamped())).one()
    organizations = session.exec(select(Proposal.organization_id).where(_unstamped()).distinct()).all()
    filled = 0
    for organization_id in organizations:
        snapshot = current_defaults(session, organization_id).model_dump(mode="json")
        of_organization = Proposal.organization_id.is_(None) if organization_id is None \
            else Proposal.organization_id == organization_id  # type: ignore[union-attr]
        result = session.execute(update(Proposal).where(_unstamped(), of_organization).values(defaults_snapshot=snapshot)
                                 .execution_options(synchronize_session=False))
        filled += result.rowcount
    if dry_run:
        session.rollback()
    else:
        session.commit()
    return BackfillResult(filled=filled, already=already)
