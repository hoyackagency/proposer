"""Turn a generated image into the files the app keeps: the original, a print JPEG and a UI preview."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageStat, UnidentifiedImageError

PRINT_WIDTH = 1950  # 6.5 in at 300 dpi
PREVIEW_WIDTH = 900
MAX_TRIM = 0.12  # never trim more than 12% from one side
TOLERANCE = 12.0  # per channel, 0-255


@dataclass(frozen=True)
class ProcessedImage:
    original_png: bytes
    print_jpeg: bytes
    preview_jpeg: bytes
    width: int
    height: int


def _flat(line: Image.Image, colour: list[float]) -> bool:
    stat = ImageStat.Stat(line)
    return (max(abs(mean - ref) for mean, ref in zip(stat.mean, colour)) <= TOLERANCE
            and max(stat.stddev) <= TOLERANCE)


def _run(line_at: Callable[[int], Image.Image], limit: int) -> int:
    """How many lines from the edge are flat and close to the edge line's colour (at most limit)."""
    colour = ImageStat.Stat(line_at(0)).mean
    count = 0
    while count < limit and _flat(line_at(count), colour):
        count += 1
    return count


def trim_borders(image: Image.Image) -> Image.Image:
    """Remove flat bands the model painted at the edges (a letterbox or a frame)."""
    image = image.convert("RGB")
    width, height = image.size
    top = _run(lambda i: image.crop((0, i, width, i + 1)), int(height * MAX_TRIM))
    bottom = _run(lambda i: image.crop((0, height - 1 - i, width, height - i)), int(height * MAX_TRIM))
    left = _run(lambda i: image.crop((i, 0, i + 1, height)), int(width * MAX_TRIM))
    right = _run(lambda i: image.crop((width - 1 - i, 0, width - i, height)), int(width * MAX_TRIM))
    if not (top or bottom or left or right):
        return image
    return image.crop((left, top, width - right, height - bottom))


def crop_to_ratio(image: Image.Image, ratio: float) -> Image.Image:
    width, height = image.size
    target_height = round(width / ratio)
    if target_height <= height:
        top = (height - target_height) // 2
        return image.crop((0, top, width, top + target_height))
    target_width = round(height * ratio)
    left = (width - target_width) // 2
    return image.crop((left, 0, left + target_width, height))


def _resize_width(image: Image.Image, width: int) -> Image.Image:
    return image.resize((width, max(1, round(image.height * width / image.width))), Image.LANCZOS)


def _encode(image: Image.Image, fmt: str, **options) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=fmt, **options)
    return buffer.getvalue()


def process(raw: bytes, final_ratio: float) -> ProcessedImage:
    try:
        with Image.open(BytesIO(raw)) as source:
            source.load()
            original = source.convert("RGB")
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("the generated file is not a readable image") from exc
    framed = crop_to_ratio(trim_borders(original), final_ratio)
    printed = _resize_width(framed, PRINT_WIDTH)
    preview = _resize_width(framed, PREVIEW_WIDTH)
    return ProcessedImage(
        original_png=_encode(original, "PNG"),
        print_jpeg=_encode(printed, "JPEG", quality=88, optimize=True, progressive=True),
        preview_jpeg=_encode(preview, "JPEG", quality=80, optimize=True, progressive=True),
        width=printed.width,
        height=printed.height,
    )
