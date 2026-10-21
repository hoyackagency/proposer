"""WS5 image pipeline: border trim, exact crops, print and preview JPEGs, atomic storage."""

from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image

from app.services.visuals import images, storage
from tests.visual_fixtures import gradient_png, noise_png, visual_db  # noqa: F401


def test_trim_removes_flat_bars_top_and_bottom() -> None:
    framed = Image.new("RGB", (800, 440), (70, 70, 70))
    framed.paste(Image.effect_noise((800, 340), 80).convert("RGB"), (0, 50))
    assert images.trim_borders(framed).size == (800, 340)


def test_trim_keeps_images_without_borders() -> None:
    busy = Image.open(BytesIO(noise_png(600, 300)))
    assert images.trim_borders(busy).size == (600, 300)


def test_trim_is_capped_at_twelve_percent_per_side() -> None:
    assert images.trim_borders(Image.new("RGB", (1000, 500), (10, 20, 30))).size == (1000 - 2 * 120, 500 - 2 * 60)


@pytest.mark.parametrize("size, ratio, expected", [
    ((3168, 1344), 4.0, (3168, 792)),
    ((3168, 1344), 3.0, (3168, 1056)),
    ((2752, 1536), 16 / 9, (2731, 1536)),
])
def test_crop_to_ratio_is_centred_and_exact(size, ratio, expected) -> None:
    assert images.crop_to_ratio(Image.new("RGB", size), ratio).size == expected


def test_process_has_no_original() -> None:
    assert not hasattr(images.process(gradient_png(1584, 672), 3.0), "original_png")


def test_process_writes_print_and_preview() -> None:
    result = images.process(gradient_png(1584, 672), 3.0)
    assert (result.width, result.height) == (1950, 650)
    assert result.print_jpeg.startswith(b"\xff\xd8\xff") and result.preview_jpeg.startswith(b"\xff\xd8\xff")
    assert Image.open(BytesIO(result.preview_jpeg)).size == (900, 300)


def test_process_rejects_non_images() -> None:
    with pytest.raises(ValueError, match="not a readable image"):
        images.process(b"<html>nope</html>", 3.0)


def test_write_candidate_writes_two_files(visual_db) -> None:
    proposal_id, candidate_id = visual_db.proposal.id, uuid4()
    names = storage.write_candidate(proposal_id, candidate_id, images.process(gradient_png(), 4.0))
    assert names == {"print_file": f"{candidate_id}.print.jpg", "preview_file": f"{candidate_id}.preview.jpg"}
    assert sorted(p.name for p in storage.proposal_dir(proposal_id).iterdir()) == sorted(names.values())


def test_storage_writes_atomically_and_deletes(visual_db) -> None:
    proposal_id, candidate_id = visual_db.proposal.id, uuid4()
    names = storage.write_candidate(proposal_id, candidate_id, images.process(gradient_png(), 4.0))
    folder = storage.proposal_dir(proposal_id)
    assert folder == visual_db.tmp_path / "assets" / "visuals" / str(proposal_id)
    assert sorted(p.name for p in folder.iterdir()) == sorted(names.values())
    (folder / f"{candidate_id}.png").write_bytes(b"an old original")  # written before WS15; still swept
    storage.delete_candidate_files(proposal_id, candidate_id)
    assert list(folder.iterdir()) == []
    storage.delete_proposal_files(proposal_id)
    storage.delete_proposal_files(proposal_id)  # idempotent
    assert not folder.exists()
