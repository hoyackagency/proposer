from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import prune_visual_originals as prune


@pytest.fixture
def assets(tmp_path, monkeypatch):
    root = tmp_path / "assets"
    folder = root / "visuals" / "p1"
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"x" * 100)
    (folder / "b.png").write_bytes(b"y" * 50)
    (folder / "a.print.jpg").write_bytes(b"jpg")
    (root / "keep.png").write_bytes(b"z")
    monkeypatch.setattr(prune, "get_settings", lambda: SimpleNamespace(client_assets_dir=str(root)))
    return root


def names(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_prune_removes_only_png_under_visuals(assets, capsys) -> None:
    assert prune.main([]) == 0
    assert capsys.readouterr().out.strip() == "removed 2 files, 150 bytes"
    assert names(assets) == ["keep.png", "visuals/p1/a.print.jpg"]


def test_dry_run_removes_nothing_and_reports_the_same_count(assets, capsys) -> None:
    before = names(assets)
    assert prune.main(["--dry-run"]) == 0
    assert capsys.readouterr().out.strip() == "would remove 2 files, 150 bytes"
    assert names(assets) == before
