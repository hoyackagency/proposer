"""Generated documents on disk: what an export is named, where a row's storage key points, and which files go when its
proposal goes (WS15).

An export is a new file named by its row (artifact_name: <slug>-<version>-<id8>.<ext>), claimed before anything is
written so it never replaces another file, and stored as that bare name under settings.generated_documents_dir.

Nothing outside that directory is ever removed, and nothing a live row of another proposal still names: before WS15
two proposals with the same title and version exported to the same paths, and 0006_document_artifacts left the newest
row on each file live and the older ones superseded by it, so a shared file stays while its live row does.
files_to_remove only names the files; the caller removes them after its commit, so a rolled-back delete never loses a
file.
"""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
import re
from uuid import UUID

from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import GeneratedDocument, Proposal
from app.services import file_store


def root() -> Path:
    """The configured generated-documents directory, resolved."""
    return Path(get_settings().generated_documents_dir).resolve()


def _slug(value: str) -> str:
    """A title as one flat file-name part: lower case, whitespace and slashes collapsed to single hyphens."""
    return "-".join(value.lower().replace("/", " ").split())


def artifact_name(title: str, version: str, document_id: UUID, ext: str, *, kind: str | None = None) -> str:
    """The file name of the export whose row has document_id: <slug>-[<kind>-]<version>-<id8>.<ext>."""
    safe_title = re.sub(r"[^a-z0-9._-]", "-", _slug(title))[:150]
    safe_version = re.sub(r"[^A-Za-z0-9._-]", "-", version)[:40]
    return f"{safe_title}-{kind + '-' if kind else ''}{safe_version}-{document_id.hex[:8]}.{ext}"


def claim(path: Path) -> Path:
    """The path, if no file is there yet; an export never writes over another one (FileExistsError)."""
    if path.exists():
        raise FileExistsError(f"artifact name collision: {path}")
    return path


@contextmanager
def discarded_on_failure(*paths: Path) -> Iterator[None]:
    """Remove an export's files if it fails before its row is saved: no row will ever name them, so nothing else would
    remove them. A clean exit leaves them to the exporter (finish() keeps the export and removes its by-products)."""
    try:
        yield
    except BaseException:
        remove(paths)
        raise


def proposal_directory(directory: Path, proposal: Proposal) -> Path:
    if proposal.organization_id is None:
        return directory
    owned = directory / "organizations" / str(proposal.organization_id)
    if proposal.membership_id is not None:
        owned = owned / "memberships" / str(proposal.membership_id)
    return owned / str(proposal.id)


def key_for(path: Path) -> str:
    path = path.resolve()
    base = root()
    return path.relative_to(base).as_posix() if path.is_relative_to(base) else path.name


def resolve(storage_key: str, proposal: Proposal | None = None) -> Path:
    """A stored legacy filename or a key below the verified proposal's directory."""
    key = Path(storage_key)
    base = root()
    if key.name in {"", ".", ".."}:
        raise ValueError("Invalid document key")
    if key.parent == Path(".") or key.parent.name in {base.name, "generated_documents"}:
        # A bare name, or a legacy key (absolute, or relative to the export's working directory) whose folder is the
        # documents directory or its historic default name: the file of that name in the configured directory, as
        # before 0006 cut keys to names.
        parent = base
    elif proposal is not None and key.parent == proposal_directory(base, proposal).relative_to(base):
        parent = base / key.parent
    else:
        raise ValueError("Invalid document key")
    try:
        path = (parent / key.name).resolve()
    except (OSError, RuntimeError) as exc:  # a symlink loop (RuntimeError before Python 3.13, OSError after)
        raise ValueError("Invalid document key") from exc
    if path.parent != parent or not path.is_relative_to(base):
        raise ValueError("Invalid document key")
    return path


def named_by_another_proposal(session: Session, document: GeneratedDocument, path: Path) -> bool:
    """Whether a live row (superseded_by IS NULL) of another proposal names the file.

    Rows of one proposal never protect each other, and a superseded row protects nothing: its file was written over by
    a later export, whose row owns it. The query does not flush, so a caller's pending changes stay pending.
    """
    with session.no_autoflush:
        return session.exec(
            select(GeneratedDocument.id).where(
                GeneratedDocument.proposal_id != document.proposal_id,
                GeneratedDocument.superseded_by.is_(None),  # type: ignore[union-attr]
                GeneratedDocument.storage_key == key_for(path),
            )
        ).first() is not None


def files_to_remove(session: Session, document: GeneratedDocument) -> list[Path]:
    """The files that go with a document row: its own file, and the by-products a PDF export left beside it.

    Only an existing file in the configured directory that no live row of another proposal names. A PDF's by-products
    are the standard export's .print.html and the Markdown it was rendered from (<slug>-<version>.md), and the Gov
    export's <slug>-gov-<hex>.html; each is kept while a live row of another proposal names it.
    """
    try:
        path = resolve(document.storage_key, session.get(Proposal, document.proposal_id))
    except ValueError:
        return []
    # A key of "" or ".." names no file in the directory. A file this disk lacks may still be in the bucket.
    if not (path.is_file() or file_store.stored(path)):
        return []
    if named_by_another_proposal(session, document, path):
        return []
    paths = [path]
    if path.suffix == ".pdf":  # pre-WS15 exports only: a WS15 PDF export leaves nothing beside its PDF
        for by_product in (path.with_suffix(".print.html"), path.with_suffix(".html"), path.with_suffix(".md")):
            if by_product.is_file() and not named_by_another_proposal(session, document, by_product):
                paths.append(by_product)
    return paths


def remove(paths: Iterable[Path]) -> None:
    """Unlink the files, here and in the bucket; one already gone is not an error."""
    for path in paths:
        path.unlink(missing_ok=True)
        file_store.discard(path)
