"""Visual files under <client_assets_dir>/visuals/<proposal_id>/ (bind-mounted in Docker)."""

import os
import shutil
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings

SUFFIXES = {"original_file": ".png", "print_file": ".print.jpg", "preview_file": ".preview.jpg"}
WRITTEN = ("print_file", "preview_file")  # originals are no longer written; ".png" stays in SUFFIXES to sweep old ones


def visuals_root() -> Path:
    """Absolute, so writes, served images and export print paths agree when client_assets_dir is relative (the default)."""
    return Path(get_settings().client_assets_dir).resolve() / "visuals"


def proposal_dir(proposal_id) -> Path:
    return visuals_root() / str(proposal_id)


def file_path(proposal_id, name: str) -> Path:
    return proposal_dir(proposal_id) / name


def _write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def write_candidate(proposal_id, candidate_id, processed) -> dict[str, str]:
    folder = proposal_dir(proposal_id)
    folder.mkdir(parents=True, exist_ok=True)
    names = {field: f"{candidate_id}{suffix}" for field, suffix in SUFFIXES.items() if field in WRITTEN}
    _write_atomic(folder / names["print_file"], processed.print_jpeg)
    _write_atomic(folder / names["preview_file"], processed.preview_jpeg)
    return names


def delete_candidate_files(proposal_id, candidate_id) -> None:
    for suffix in SUFFIXES.values():
        file_path(proposal_id, f"{candidate_id}{suffix}").unlink(missing_ok=True)


def remove_empty_proposal_dir(proposal_id) -> None:
    """Drop the proposal's directory when nothing is left in it (a delete that raced a write leaves it empty)."""
    try:
        proposal_dir(proposal_id).rmdir()
    except OSError:
        pass


def delete_proposal_files(proposal_id) -> None:
    shutil.rmtree(proposal_dir(proposal_id), ignore_errors=True)
