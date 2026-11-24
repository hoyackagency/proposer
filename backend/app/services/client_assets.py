"""Resolve logos from the owning client and organization."""

from pathlib import Path

from app.core.config import get_settings
from app.models import Client


LOGO_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


def logo_directory(client: Client) -> Path:
    base = Path(get_settings().client_assets_dir)
    if client.organization_id is None:
        return base
    base = base / "organizations" / str(client.organization_id)
    if client.membership_id is not None:
        base = base / "memberships" / str(client.membership_id)
    return base


def logo_path(client: Client) -> Path | None:
    if not client.logo_path:
        return None
    path = Path(client.logo_path)
    if client.organization_id is None:
        return path
    # Historical uploads use the same UUID filename in the former flat root.
    if path.stem != str(client.id) or path.suffix not in LOGO_SUFFIXES:
        return None
    actual = path.resolve()
    base = Path(get_settings().client_assets_dir).resolve()
    own = logo_directory(client).resolve()
    if actual.parent not in (base, own) or not actual.is_relative_to(base):
        return None
    return actual
