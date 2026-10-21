"""Delete the 21:9 original PNGs under <client_assets_dir>/visuals/<proposal_id>/ (nothing reads them since WS15)."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core.config import get_settings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report what would go; delete nothing")
    args = parser.parse_args(argv)
    root = Path(get_settings().client_assets_dir) / "visuals"
    count = size = 0
    for path in sorted(root.glob("*/*.png")):
        if not path.is_file():
            continue
        count += 1
        size += path.stat().st_size
        if not args.dry_run:
            path.unlink()
    print(f"{'would remove' if args.dry_run else 'removed'} {count} files, {size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
