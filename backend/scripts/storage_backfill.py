"""Copy files that predate the bucket into it, under the app's own keys (README "File storage").

    python -m scripts.storage_backfill            # count what would be uploaded (dry run)
    python -m scripts.storage_backfill --apply    # upload it

Run in backend/ (or a one-off backend container) with the STORAGE_* settings of the deployment. It walks the
generated documents, the client assets (logos and cover images; not the chart cache, which is rebuilt on demand) and
the MSA templates the app lists, and publishes each file the bucket does not already hold, through
app.services.file_store, so keys are escaped exactly as the app escapes them. Safe to run again: a stored key is
skipped. Prints counts only.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from app.core.config import get_settings
from app.services import file_store
from app.services.msa_template_service import DOCS_DIR, _is_msa_template


def candidates() -> list[Path]:
    settings = get_settings()
    documents = Path(settings.generated_documents_dir)
    assets = Path(settings.client_assets_dir)
    found: list[Path] = []
    if documents.is_dir():
        found += [p for p in documents.rglob("*") if p.is_file()]
    if assets.is_dir():
        found += [p for p in assets.rglob("*") if p.is_file() and "charts" not in p.relative_to(assets).parts]
    if Path(DOCS_DIR).is_dir():
        found += [p for p in sorted(Path(DOCS_DIR).glob("*.md")) if _is_msa_template(p)]
    return [p for p in found if not p.name.startswith(".")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.storage_backfill", description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="upload; without it only count")
    args = parser.parse_args(argv)
    if not file_store.enabled():
        print("storage is not configured (STORAGE_BUCKET unset): nothing to do", file=sys.stderr)
        return 1
    file_store.check_configuration()
    missing, stored, failed = Counter(), Counter(), Counter()
    size = 0
    for path in candidates():
        key = file_store.key_of(path)
        area = key.split("/", 1)[0] if key else "no-key"
        if key is None:
            failed[area] += 1
            continue
        if file_store.stored(path):
            stored[area] += 1
            continue
        if args.apply:
            try:
                file_store.publish(path)
            except file_store.StorageError as error:
                failed[area] += 1
                print(f"failed {key}: {type(error).__name__}", file=sys.stderr)
                continue
        missing[area] += 1
        size += path.stat().st_size
    verb = "uploaded" if args.apply else "would upload"
    print(f"{verb}: {dict(missing)} ({size / 1e6:.1f} MB)")
    print(f"already stored: {dict(stored)}")
    print(f"failed or no key: {dict(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
