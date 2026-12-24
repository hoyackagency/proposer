"""Apply a member's reviewed selection once, retaining unrelated edits and settings history."""
from datetime import UTC, datetime

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import update
from sqlmodel import Session

from app.core import auth
from app.models import SetupFill
from app.schemas.company_profile import MAX_FACT_CHARS, MAX_FACTS, ExperienceEntry
from app.schemas.org_settings import TYPED_PRICES
from app.schemas.setup_fill import (
    SETUP_FORMAT,
    SETUP_VERSION,
    AppliedField,
    AppliedGroup,
    AppliedRow,
    ApplyResult,
    ExperienceDraft,
    SetupDocument,
)
from app.services import file_store, offerings, settings_store
from app.services.image_guard import logo_png
from app.services.setup_fill import diff, jobs, kinds, retention, targets
from app.services.setup_fill.sections import REQUIRED, SECTIONS

LOGO = retention.LOGO
RATE = "services.commercial.default_billing_rate"
GROUPS = ("commercial", "identity", "writer", "contract", "document_defaults", "visuals")


def _document(section, value):
    return SetupDocument.model_validate({"format": SETUP_FORMAT, "version": SETUP_VERSION,
                                         section.step: {section.key: value}})


def _error(exc, section=None):
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_input=False, include_url=False)
        return targets.together([targets.plain(error, section) for error in errors], 300)
    return "Check the fields in this section and try again."


def _append_experience(values, field, value, by_name):
    if field.status == "duplicate":
        return AppliedRow(path=field.path, status="skipped", message="Already in past performance.")
    if not isinstance(value, dict):
        raise TypeError
    draft = ExperienceDraft.model_validate({k: v for k, v in value.items() if k != "id"})
    item = draft.model_dump(exclude_none=True)
    title = item.get("title", "").strip()
    if not title:
        raise ValueError
    if any(row["title"].strip().casefold() == title.casefold() for row in values):
        return AppliedRow(path=field.path, status="skipped", message="This title is already in past performance.")
    item["id"] = diff._slug(title, {row["id"] for row in values})
    names = item.get("offerings", [])
    keys = [by_name[name.casefold()] for name in names if name.casefold() in by_name]
    item["offerings"] = list(dict.fromkeys(keys))
    # The entire row containing this permission is opt-in. Omission must never grant permission.
    item["may_name_client"] = value.get("may_name_client") is True
    values.append(ExperienceEntry.model_validate(item).model_dump(mode="json"))
    message = "Added." if len(names) == len(keys) else "Added without unrecognized offerings."
    return AppliedRow(path=field.path, status="created", message=message, key=item["id"])


def _writer(session, old, chosen, report, result):
    rows = offerings.list_offerings(session)
    by_name = {value.casefold(): row.offering_key for row in rows for value in (row.name, row.offering_key) if value}
    patch = old.model_dump(mode="json")
    for section, field, value in chosen:
        try:
            if section.id == "experience.past_performance":
                row = _append_experience(patch["past_performance"], field, value, by_name)
                result.past_performance.append(row)
                status = "written" if row.status == "created" else "same"
                message = row.message
            else:
                lines = patch[section.card]
                if not isinstance(value, str) or not value.strip():
                    raise ValueError
                if value.strip().casefold() in {line.strip().casefold() for line in lines}:
                    status, message = "same", "Already saved."
                elif section.id == "facts.facts" and len(lines) >= MAX_FACTS:
                    # Only when facts were saved elsewhere after the selection was checked. One fact too many is
                    # refused on its own: it must never refuse the rules and past projects saved with it.
                    status = "refused"
                    message = f"You already have {MAX_FACTS} business facts. This one was not added."
                else:
                    lines.append(value.strip())
                    status, message = "written", "Added."
        except (TypeError, ValueError) as exc:
            status, message = "refused", _error(exc, section)
            if section.id == "experience.past_performance":
                result.past_performance.append(AppliedRow(path=field.path, status=status, message=message))
        report.fields.append(AppliedField(path=field.path, status=status, message=message))
    return patch


def _change(old, chosen, report, signer):
    patch = {}
    group = report.group
    for section, field, value in chosen:
        current = old.model_dump(mode="json")
        leaf = field.path.removeprefix(section.id + ".")
        if section.id == "account.person":
            current = (current["signature"] or {}).get("name" if leaf == "full_name" else leaf)
        elif section.id == "contracts.details":
            current = current["msa_field_defaults"].get(leaf)
        elif section.id == "proposal.visual_style":
            current = current["style_prompt"]
        else:
            current = current.get(leaf)
        if current != field.current:
            status, message = "changed_since_review", "Changed since review. The newer value was kept."
        elif current == value:
            status, message = "same", "Already saved."
        else:
            if value is None:
                raise ValueError
            proposal = value if field.path == section.id else {leaf: value}
            change = targets.to_targets(_document(section, proposal))[group]
            patch = targets._merge(patch, change)
            status, message = "written", "Saved."
        report.fields.append(AppliedField(path=field.path, status=status, message=message))
    if group == "identity" and "signature" in patch and old.signature is None:
        patch["signature"] = {"email": None, "title": "", "phones": [], "scheduling_url": None, **patch["signature"]}
    if (group == "contract" and signer and not old.msa_field_defaults.project_manager.strip()
            and not any(field.path == "contracts.details.project_manager" for _, field, _ in chosen)):
        patch.setdefault("msa_field_defaults", {})["project_manager"] = signer
        report.fields.append(AppliedField(path="contracts.details.project_manager", status="written",
                                              message="Set to the accepted signer."))
    return patch


def _save(session, org, selected, actor, logo=None, publication=None, initial_version=None, *, batch=False):
    """With `batch`, a signer is not copied into the contract, whose terms need a yes of their own, and a service that
    was switched off comes back on when it is saved again."""
    expected = initial_version
    result = ApplyResult()
    signer = None
    for group in GROUPS:
        chosen = selected.get(group, [])
        if not chosen and not (signer and group == "contract"):
            continue
        report = AppliedGroup(group=group, status="unchanged", fields=[])

        logo_field = next((field for _, field, _ in chosen if field.path == LOGO), None)
        if logo_field:
            chosen = [item for item in chosen if item[1].path != LOGO]
            if logo_field.current["version"] != initial_version:
                report.fields.append(AppliedField(path=LOGO, status="changed_since_review",
                                                  message="The settings changed. Review the logo again."))
                logo_field = None

        def change(old, group=group, chosen=chosen, report=report, signer=signer):
            if group == "writer":
                return _writer(session, old, chosen, report, result)
            return _change(old, chosen, report, signer)

        try:
            if logo_field:
                settings_store.store_logo(session, organization_id=org, variant="light", content=logo_png(logo),
                                          suffix=".png", actor=actor, expected_version=expected, identity_update=change,
                                          publication=publication)
                report.fields.append(AppliedField(path=LOGO, status="written", message="Saved."))
            elif chosen or group == "contract":
                saved = settings_store.merge_group(session, org, group, change, actor=actor)
                if group == "commercial" and initial_version is not None:
                    expected = saved.version
        except (TypeError, ValueError, settings_store.VersionConflict, file_store.StorageError) as exc:
            report.status = "refused"
            report.fields = [AppliedField(path=f.path, status="refused", message=_error(exc)) for _, f, _ in selected.get(group, [])]
            if group == "writer":
                for row in result.past_performance:
                    row.status, row.message = "refused", _error(exc)
        else:
            if any(f.status == "written" for f in report.fields):
                report.status = "written"
            elif report.fields and all(f.status == "refused" for f in report.fields):
                report.status = "refused"
            if group == "identity":
                accepted = {f.path for f in report.fields if f.status == "written"}
                signer = next((v for _, f, v in chosen if f.path == "account.person.full_name"
                               and f.path in accepted and not batch), None)
        if report.fields:
            result.groups.append(report)
    for target in ("contracts", "offerings"):
        for section, field, value in selected.get(target, []):
            from app.services.setup_fill.apply_rows import apply_row

            row = apply_row(session, org, section.id, field, value, actor, reactivate=batch)
            getattr(result, target).append(AppliedRow.model_validate(row))
    for section, _, value in selected.get("brief", []):
        try:
            if not isinstance(value, str):
                raise TypeError
            result.onboarding_answers["proposal"] = _document(section, value).proposal.brief
        except (TypeError, ValueError):
            raise HTTPException(422, "Check the first proposal brief.") from None
    result.settings_version = settings_store.current_version(session, org)
    return result


def _check_selection(settings, selected):
    """Refuse a selection that cannot be saved before the review is claimed, so the owner can correct it and apply
    again. Only what is known now is checked. A name taken since the review is still refused row by row."""
    for section, field, value in (*selected.get("offerings", ()), *selected.get("writer", ())):
        if section.id not in REQUIRED or (section.target == "writer" and field.status == "duplicate"):
            continue  # a past project that is already saved is skipped, whatever it holds
        if section.target == "writer" and isinstance(value, dict):
            value = {key: entry for key, entry in value.items() if key != "id"}  # shown in the review, never saved
        part = {"format": SETUP_FORMAT, "version": SETUP_VERSION, section.step: {section.key: [value]}}
        issues = targets.validate_against(part, settings).get(section.id)
        if not issues:
            continue
        gaps = [f"a {targets.label(section, key).lower()}" for key in issues.missing.get(0, ())]
        first = (f"Add {targets.listed(gaps)} to {field.label} before applying." if gaps
                 else f"{field.label} cannot be saved yet.")
        raise HTTPException(422, targets.together([first, *issues.problems]))
    # Rules, facts and past projects are saved as one group, so a fact that cannot be kept would refuse all of them.
    facts = [line.strip().casefold() for line in settings.writer.facts]
    saved = len(facts)
    for section, field, value in selected.get("writer", ()):
        if section.id != "facts.facts" or not isinstance(value, str) or value.strip().casefold() in (*facts, ""):
            continue  # not a new fact: it is reported on its own row when the group is written
        if len(value.strip()) > MAX_FACT_CHARS:
            raise HTTPException(422, f"{field.label} is longer than {MAX_FACT_CHARS} characters. "
                                     "Shorten it and apply again.")
        facts.append(value.strip().casefold())
    if len(facts) > saved and len(facts) > MAX_FACTS:
        if saved >= MAX_FACTS:
            raise HTTPException(422, f"You can keep {MAX_FACTS} business facts and you already have {saved}. "
                                     "Leave the new facts out, or remove a saved fact first.")
        raise HTTPException(422, f"You can keep {MAX_FACTS} business facts. You have {saved} saved and selected "
                                 f"{len(facts) - saved} more. Select {MAX_FACTS - saved} or fewer.")


def _check_rate(settings, selected):
    """A client or partner workspace gives its hourly rate to a new service that has none of its own. With no rate
    to give, the service cannot be created: say so before the review is claimed, while what the owner typed into
    the row is still there to apply. The commercial settings are saved before the services, so a rate accepted in
    this selection counts."""
    if settings.commercial.default_billing_rate is not None or settings.estimation.default == TYPED_PRICES or any(
            field.path == RATE and value is not None for _, field, value in selected.get("commercial", ())):
        return
    for _, field, value in selected.get("offerings", ()):
        if field.status != "duplicate" and isinstance(value, dict) and value.get("default_billing_rate") is None:
            raise HTTPException(422, f"Set your hourly rate in Services and pricing, or give {field.label} its own "
                                     "rate, before applying.")


def apply(session, fill, accept, edits, actor) -> ApplyResult:
    if fill.status != "completed" or fill.applied_at is not None:
        raise HTTPException(409, "fill_not_ready")
    reviewed = {field.path: field for section in jobs.read(fill).sections for field in section.fields}
    if kinds.METHOD in reviewed and kinds.KIND in reviewed:
        try:
            accept, edits = kinds.with_method(accept, edits, reviewed[kinds.KIND].proposed,
                                              settings_store.get_org_settings(session, fill.organization_id))
        except kinds.NotOffered as exc:
            raise HTTPException(422, str(exc)) from None
    paths = set(accept)
    if LOGO in paths and retention.expired(fill):
        raise HTTPException(409, retention.EXPIRED)
    if LOGO in edits or (LOGO in paths and (fill.path != "website" or not fill.attachment
                                            or fill.attachment_type != "image/png")):
        raise HTTPException(422, "Choose the reviewed logo or leave it out.")
    selected = {}
    for item in jobs.read(fill).sections:
        if item.state != "ready":
            continue
        section = SECTIONS[item.id]
        for field in item.fields:
            # A row that only lacks details may be chosen: the check below insists that the edit supplies them.
            if field.path in paths and (field.status != "invalid" or field.missing_fields):
                selected.setdefault(section.target, []).append((section, field, edits.get(field.path, field.proposed)))
                paths.remove(field.path)
    if paths or not set(edits).issubset(accept) or not selected:
        raise HTTPException(422, "Select valid fields from this review and edit only your selection.")
    settings = settings_store.get_org_settings(session, fill.organization_id)
    _check_selection(settings, selected)
    if auth.organization_kind(fill.organization_id) in ("client", "partner"):
        _check_rate(settings, selected)
    # Claim the reviewed fill before any service writes. Existing services commit on success,
    # so bind them to savepoints in this transaction. A failed request releases the claim too.
    now = datetime.now(UTC)
    claimed = session.execute(update(SetupFill).where(
        SetupFill.id == fill.id, SetupFill.organization_id == fill.organization_id,
        SetupFill.membership_id == fill.membership_id, SetupFill.status == "completed",
        SetupFill.applied_at.is_(None),
        SetupFill.attachment.is_not(None) if LOGO in accept else True,
    ).values(applied_at=now, updated_at=now))
    if claimed.rowcount != 1:
        raise HTTPException(409, "fill_not_ready")
    org = fill.organization_id
    publication = settings_store.LogoPublication()
    try:
        with Session(bind=session.connection(), info=session.info, join_transaction_mode="create_savepoint") as writes:
            baseline = None
            if LOGO in accept:
                baseline = settings_store.lock_version(writes, org)
                # Release this savepoint into the outer apply transaction. Its row lock survives
                # even when a no-op commercial edit rolls back its own later savepoint.
                writes.commit()
            result = _save(writes, org, selected, actor, fill.attachment if LOGO in accept else None,
                           publication, baseline)
            writes.commit()
        retention.discard(fill)
        # A user can explicitly confirm the seeded contract term without changing settings.
        if any(field.status == "same" and field.path in accept
               and field.path.startswith("contracts.details.") and field.path != "contracts.details.project_manager"
               for group in result.groups for field in group.fields):
            fill.result_json = {**fill.result_json, "confirmed_contract_defaults": True}
        fill.apply_result_json = result.model_dump(mode="json")
        session.add(fill)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise
    finally:
        publication.cleanup(session, org)
