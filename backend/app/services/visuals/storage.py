"""Proposal-owned visual files in the private client assets store."""

import os
import shutil
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings
from app.services import file_store
from app.services.document_storage import proposal_directory

SUFFIXES = {"original_file": ".png", "print_file": ".print.jpg", "preview_file": ".preview.jpg"}
WRITTEN = ("print_file", "preview_file")  # originals are no longer written; ".png" stays in SUFFIXES to sweep old ones


def visuals_root() -> Path:
    """Absolute, so writes, served images and export print paths agree when client_assets_dir is relative (the default)."""
    return Path(get_settings().client_assets_dir).resolve() / "visuals"


def proposal_dir(proposal_id, *, owner=None) -> Path:
    base = visuals_root()
    if owner is not None and owner.organization_id is not None:
        return proposal_directory(base, owner)
    return base / str(proposal_id)


def file_path(proposal_id, name: str, *, owner=None) -> Path:
    """Where the file is on disk, fetched from the bucket first when this disk does not have it (file_store)."""
    if name in {"", ".", ".."} or Path(name).name != name:
        raise LookupError("Image not found")
    directory = proposal_dir(proposal_id, owner=owner)
    path = (directory / name).resolve()
    if path.parent != directory:
        raise LookupError("Image not found")
    if file_store.materialize(path):
        return path
    legacy = proposal_dir(proposal_id)
    if legacy != directory:
        previous = (legacy / name).resolve()
        if previous.parent == legacy and file_store.materialize(previous):
            return previous
    return path


def _write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def write_candidate(proposal_id, candidate_id, processed, *, owner=None) -> dict[str, str]:
    folder = proposal_dir(proposal_id, owner=owner)
    folder.mkdir(parents=True, exist_ok=True)
    names = {field: f"{candidate_id}{suffix}" for field, suffix in SUFFIXES.items() if field in WRITTEN}
    _write_atomic(folder / names["print_file"], processed.print_jpeg)
    _write_atomic(folder / names["preview_file"], processed.preview_jpeg)
    for name in names.values():
        file_store.publish(folder / name)
    return names


def delete_candidate_files(proposal_id, candidate_id, *, owner=None) -> None:
    for suffix in SUFFIXES.values():
        path = proposal_dir(proposal_id, owner=owner) / f"{candidate_id}{suffix}"  # not file_path: nothing is fetched to delete it
        path.unlink(missing_ok=True)
        file_store.discard(path)


def remove_empty_proposal_dir(proposal_id, *, owner=None) -> None:
    """Drop the proposal's directory when nothing is left in it (a delete that raced a write leaves it empty)."""
    try:
        proposal_dir(proposal_id, owner=owner).rmdir()
    except OSError:
        pass


def delete_proposal_files(proposal_id, *, owner=None) -> None:
    for directory in {proposal_dir(proposal_id), proposal_dir(proposal_id, owner=owner)}:
        shutil.rmtree(directory, ignore_errors=True)
        file_store.discard_tree(directory)
