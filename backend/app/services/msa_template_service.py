import re
from pathlib import Path
from uuid import UUID

from app.core.config import get_settings

from app.schemas.msa_template import MSATemplateRead
from app.services import file_store


REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS_DIR = REPO_ROOT / "docs"
DEFAULT_MSA_FILENAME = "MSA-2026.md"
NO_MSA = "none"  # a proposal's (and an organization's) choice of no MSA


def template_directory(organization_id: UUID | None) -> Path:
    settings = get_settings()
    if organization_id is None or organization_id == settings.legacy_msa_organization_id:
        return DOCS_DIR
    return Path(settings.generated_documents_dir) / "organization-msa" / str(organization_id)


def _is_default(filename: str, default: str) -> bool:
    """Whether the file is the organization's default MSA template; "none" (no MSA) names no file."""
    return default != NO_MSA and filename == sanitize_msa_filename(default)


def list_msa_templates(organization_id: UUID | None = None, *, default: str = DEFAULT_MSA_FILENAME) -> list[MSATemplateRead]:
    directory = template_directory(organization_id)
    directory.mkdir(parents=True, exist_ok=True)
    if directory != DOCS_DIR:
        file_store.pull_tree(directory)
    templates = []
    for path in sorted(directory.glob("*.md")):
        if directory != DOCS_DIR or _is_msa_template(path) or _is_default(path.name, default):
            templates.append(
                MSATemplateRead(
                    filename=path.name,
                    label=_label_from_filename(path.name),
                    is_default=_is_default(path.name, default),
                )
            )
    return sorted(templates, key=lambda item: (not item.is_default, item.label.lower()))


def read_msa_template(filename: str | None, organization_id: UUID | None = None) -> str:
    path = resolve_msa_path(filename, organization_id)
    if not file_store.materialize(path):
        path = resolve_msa_path(DEFAULT_MSA_FILENAME, organization_id)
    if not file_store.materialize(path):
        return "# Master Services Agreement\n\nMSA template not found."
    return path.read_text(encoding="utf-8").strip()


def save_msa_template(filename: str, content: str, organization_id: UUID | None = None, *,
                      default: str = DEFAULT_MSA_FILENAME) -> MSATemplateRead:
    safe_name = sanitize_msa_filename(filename)
    path = resolve_msa_path(safe_name, organization_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    file_store.publish(path)
    return MSATemplateRead(filename=safe_name, label=_label_from_filename(safe_name), is_default=_is_default(safe_name, default))


def delete_msa_template(filename: str, organization_id: UUID | None = None, *, default: str = DEFAULT_MSA_FILENAME) -> None:
    safe_name = sanitize_msa_filename(filename)
    if _is_default(safe_name, default):
        raise ValueError("The default MSA cannot be deleted.")
    path = resolve_msa_path(safe_name, organization_id)
    if not file_store.materialize(path):
        raise FileNotFoundError(safe_name)
    path.unlink()
    file_store.discard(path)


def rename_msa_template(filename: str, new_filename: str, organization_id: UUID | None = None, *,
                        default: str = DEFAULT_MSA_FILENAME) -> MSATemplateRead:
    safe_name = sanitize_msa_filename(filename)
    if _is_default(safe_name, default):
        raise ValueError("The default MSA cannot be renamed.")
    source = resolve_msa_path(safe_name, organization_id)
    if not file_store.materialize(source):
        raise FileNotFoundError(safe_name)
    safe_new_name = sanitize_msa_filename(new_filename)
    if _is_default(safe_new_name, default):
        raise ValueError("Cannot overwrite the default MSA.")
    if safe_new_name == safe_name:
        return MSATemplateRead(filename=safe_name, label=_label_from_filename(safe_name), is_default=False)
    destination = resolve_msa_path(safe_new_name, organization_id)
    if file_store.materialize(destination):
        raise ValueError(f"An MSA named {safe_new_name} already exists.")
    source.rename(destination)
    file_store.publish(destination)
    file_store.discard(source)
    return MSATemplateRead(filename=safe_new_name, label=_label_from_filename(safe_new_name), is_default=False)


def resolve_msa_path(filename: str | None, organization_id: UUID | None = None) -> Path:
    safe_name = sanitize_msa_filename(filename or DEFAULT_MSA_FILENAME)
    docs_root = template_directory(organization_id).resolve()
    path = (docs_root / safe_name).resolve()
    if docs_root not in path.parents and path != docs_root:
        raise ValueError("Invalid MSA filename.")
    return path


def sanitize_msa_filename(filename: str) -> str:
    name = Path(filename).name.strip()
    if not name:
        name = DEFAULT_MSA_FILENAME
    if not name.lower().endswith(".md"):
        name = f"{name}.md"
    name = re.sub(r"[^A-Za-z0-9 ._-]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        raise ValueError("Invalid MSA filename.")
    return name


def _is_msa_template(path: Path) -> bool:
    if path.name == DEFAULT_MSA_FILENAME:
        return True
    if path.name.lower().startswith("msa"):
        return True
    try:
        return "master services agreement" in path.read_text(encoding="utf-8", errors="ignore")[:500].lower()
    except OSError:
        return False


def _label_from_filename(filename: str) -> str:
    return Path(filename).stem.replace("MSA - ", "").replace("MSA-", "").replace("-", " ").strip() or filename
