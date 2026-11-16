import re
from pathlib import Path

from app.schemas.msa_template import MSATemplateRead
from app.services import file_store


REPO_ROOT = Path(__file__).resolve().parents[3]
DOCS_DIR = REPO_ROOT / "docs"
DEFAULT_MSA_FILENAME = "MSA-2026.md"


def list_msa_templates() -> list[MSATemplateRead]:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    templates = []
    for path in sorted(DOCS_DIR.glob("*.md")):
        if _is_msa_template(path):
            templates.append(
                MSATemplateRead(
                    filename=path.name,
                    label=_label_from_filename(path.name),
                    is_default=path.name == DEFAULT_MSA_FILENAME,
                )
            )
    return sorted(templates, key=lambda item: (not item.is_default, item.label.lower()))


def read_msa_template(filename: str | None) -> str:
    path = resolve_msa_path(filename)
    if not path.exists():
        path = resolve_msa_path(DEFAULT_MSA_FILENAME)
    if not path.exists():
        return "# Master Services Agreement\n\nMSA template not found."
    return path.read_text(encoding="utf-8").strip()


def save_msa_template(filename: str, content: str) -> MSATemplateRead:
    safe_name = sanitize_msa_filename(filename)
    path = resolve_msa_path(safe_name)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    file_store.publish(path)
    return MSATemplateRead(filename=safe_name, label=_label_from_filename(safe_name), is_default=safe_name == DEFAULT_MSA_FILENAME)


def delete_msa_template(filename: str) -> None:
    safe_name = sanitize_msa_filename(filename)
    if safe_name == DEFAULT_MSA_FILENAME:
        raise ValueError("The default MSA cannot be deleted.")
    path = resolve_msa_path(safe_name)
    if not path.exists():
        raise FileNotFoundError(safe_name)
    path.unlink()
    file_store.discard(path)


def rename_msa_template(filename: str, new_filename: str) -> MSATemplateRead:
    safe_name = sanitize_msa_filename(filename)
    if safe_name == DEFAULT_MSA_FILENAME:
        raise ValueError("The default MSA cannot be renamed.")
    source = resolve_msa_path(safe_name)
    if not source.exists():
        raise FileNotFoundError(safe_name)
    safe_new_name = sanitize_msa_filename(new_filename)
    if safe_new_name == DEFAULT_MSA_FILENAME:
        raise ValueError("Cannot overwrite the default MSA.")
    if safe_new_name == safe_name:
        return MSATemplateRead(filename=safe_name, label=_label_from_filename(safe_name), is_default=False)
    destination = resolve_msa_path(safe_new_name)
    if destination.exists():
        raise ValueError(f"An MSA named {safe_new_name} already exists.")
    source.rename(destination)
    file_store.publish(destination)
    file_store.discard(source)
    return MSATemplateRead(filename=safe_new_name, label=_label_from_filename(safe_new_name), is_default=False)


def resolve_msa_path(filename: str | None) -> Path:
    safe_name = sanitize_msa_filename(filename or DEFAULT_MSA_FILENAME)
    path = (DOCS_DIR / safe_name).resolve()
    docs_root = DOCS_DIR.resolve()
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
