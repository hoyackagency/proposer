"""Generated documents on disk: what an export is named, where a row's storage key points, and which files go when its
proposal goes (WS15).

An export is a new file named by its row (artifact_name: <slug>-<version>-<id8>.<ext>), claimed before anything is
written so it never replaces another file, and stored as that bare name under settings.generated_documents_dir.

Nothing outside that directory is ever removed, and nothing a document row of another proposal still names: before
WS15 two proposals with the same title and version exported to the same paths, so a shared file stays until the last
of them goes. files_to_remove only names the files; the caller removes them after its commit, so a rolled-back delete
never loses a file.
"""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from sqlmodel import Session, select

from app.core.config import get_settings
from app.models import GeneratedDocument


def root() -> Path:
    """The configured generated-documents directory, resolved."""
    return Path(get_settings().generated_documents_dir).resolve()


def _slug(value: str) -> str:
    """A title as one flat file-name part: lower case, whitespace and slashes collapsed to single hyphens."""
    return "-".join(value.lower().replace("/", " ").split())


def artifact_name(title: str, version: str, document_id: UUID, ext: str, *, kind: str | None = None) -> str:
    """The file name of the export whose row has document_id: <slug>-[<kind>-]<version>-<id8>.<ext>."""
    return f"{_slug(title)}-{kind + '-' if kind else ''}{version}-{document_id.hex[:8]}.{ext}"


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


def resolve(storage_key: str) -> Path:
    """The file a storage key names. export_check.gate.finish() stores the bare file name, a file in the configured
    directory; older rows stored str(directory / name): an absolute key stands alone, and a relative one is relative to
    the working directory the export ran in, with the directory already in it (generated_documents/<file> under the
    default setting). That reading wins whenever it lands inside the root, so a
    nested generated_documents/generated_documents/<file> can never shadow the real file; any other relative key (a
    bare file name) is a file in the configured directory, not one in the current directory."""
    path = Path(storage_key)
    if path.is_absolute():
        return path.resolve()
    base = root()
    from_cwd = (Path.cwd() / path).resolve()
    if base in from_cwd.parents:
        return from_cwd
    return (base / path).resolve()


def named_by_another_proposal(session: Session, document: GeneratedDocument, path: Path) -> bool:
    """Whether a document row of another proposal names the file.

    Rows of one proposal never protect each other: a re-export of one version writes the same path again and adds a
    row, and all of them go with the proposal. The query does not flush, so a caller's pending changes stay pending.
    """
    with session.no_autoflush:
        candidates = session.exec(
            select(GeneratedDocument).where(
                GeneratedDocument.proposal_id != document.proposal_id,
                GeneratedDocument.storage_key.endswith(path.name, autoescape=True),  # type: ignore[attr-defined]
            )
        ).all()
    for other in candidates:
        try:
            if resolve(other.storage_key) == path:
                return True
        except (OSError, RuntimeError):
            continue
    return False


def files_to_remove(session: Session, document: GeneratedDocument) -> list[Path]:
    """The files that go with a document row: its own file, and the by-products a PDF export left beside it.

    Only an existing file under the configured directory that no other proposal's row names. A PDF's by-products are
    the standard export's .print.html and the Markdown it was rendered from (<slug>-<version>.md), and the Gov export's
    <slug>-gov-<hex>.html; each is kept while another proposal's row names it.
    """
    try:
        base = root()
        resolved = resolve(document.storage_key)
    except (OSError, RuntimeError):  # unreadable path, or a symlink loop (RuntimeError on Python 3.12)
        return []
    if base not in resolved.parents or not resolved.is_file():
        return []
    if named_by_another_proposal(session, document, resolved):
        return []
    paths = [resolved]
    if resolved.suffix == ".pdf":
        for by_product in (resolved.with_suffix(".print.html"), resolved.with_suffix(".html"),
                           resolved.with_suffix(".md")):
            if by_product.is_file() and not named_by_another_proposal(session, document, by_product):
                paths.append(by_product)
    return paths


def remove(paths: Iterable[Path]) -> None:
    """Unlink the files; one already gone is not an error."""
    for path in paths:
        path.unlink(missing_ok=True)
