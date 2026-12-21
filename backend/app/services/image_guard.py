"""Only the resource-limited parser child opens uploaded and legacy logo bytes with Pillow."""
import base64
import tempfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

LOGO_MAX_BYTES = 2_500_000  # a logo upload must be smaller than this (clients and identity logos)
LOGO_MAX_PIXELS = 4096 * 4096
LOGO_MAX_SIDE = 2048
LOGO_FORMATS = frozenset({"PNG", "JPEG", "MPO", "WEBP"})  # MPO: a phone camera's multi-picture JPEG
LOGO_NOT_IMAGE = "Client logo must be a PNG, JPG, JPEG, or WEBP image; this file could not be read as one."
LOGO_TOO_MANY_PIXELS = (f"Client logo is larger than {LOGO_MAX_PIXELS:,} pixels. "
                        f"Resize it to at most {LOGO_MAX_SIDE:,} pixels on its longer side and upload it again.")


class ImageRejected(ValueError):
    """An uploaded image refused before or while it was decoded; the message is plain English."""


def logo_png(data: bytes) -> bytes:
    from app.services.upload_guard import UploadRejected, run_parse_worker

    if not data or len(data) >= LOGO_MAX_BYTES:
        raise ImageRejected(LOGO_NOT_IMAGE)
    try:
        result = run_parse_worker(data, {"mode": "logo", "max_chars": 0},
                                  too_complex=LOGO_TOO_MANY_PIXELS, not_now=LOGO_NOT_IMAGE)
    except UploadRejected as exc:
        raise ImageRejected(str(exc)) from exc
    if result.get("error") == "pixels":
        raise ImageRejected(LOGO_TOO_MANY_PIXELS)
    if not result.get("png"):
        raise ImageRejected(LOGO_NOT_IMAGE)
    png = base64.b64decode(result["png"], validate=True)
    if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) >= LOGO_MAX_BYTES:
        raise ImageRejected(LOGO_NOT_IMAGE)
    return png


def export_logo(path: Path) -> Path | None:
    """Recheck legacy files, including PNGs. Publish only a normalized copy, atomically."""
    try:
        with path.open("rb") as source:
            data = source.read(LOGO_MAX_BYTES)
        png = logo_png(data)
        if png == data and path.suffix.lower() == ".png":
            return path
        target = path.with_name(f"{path.stem}.{sha256(png).hexdigest()[:16]}.png")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            try:
                temp.write(png)
                temp.close()
                Path(temp.name).replace(target)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return target
    except (OSError, ImageRejected):
        return None


def normalize_in_child(data: bytes) -> bytes:
    """The uploaded logo, decoded once within the limits above and re-encoded as a PNG of at most LOGO_MAX_SIDE pixels
    a side and under LOGO_MAX_BYTES. ImageRejected when it is not an image of an allowed type or has too many pixels.
    """
    # This process handles just one image. Pillow raises at twice its configured threshold.
    Image.MAX_IMAGE_PIXELS = LOGO_MAX_PIXELS // 2
    try:
        image = Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP"))
    except Image.DecompressionBombError as exc:
        raise ImageRejected(LOGO_TOO_MANY_PIXELS) from exc
    except (OSError, ValueError) as exc:
        raise ImageRejected(LOGO_NOT_IMAGE) from exc
    with image:
        if image.format not in LOGO_FORMATS:
            raise ImageRejected(LOGO_NOT_IMAGE)
        width, height = image.size
        if width < 1 or height < 1:
            raise ImageRejected(LOGO_NOT_IMAGE)
        if width * height > LOGO_MAX_PIXELS:
            raise ImageRejected(LOGO_TOO_MANY_PIXELS)
        try:
            if image.format in ("JPEG", "MPO"):
                image.draft("RGB", (LOGO_MAX_SIDE, LOGO_MAX_SIDE))  # decode a large JPEG at a reduced scale
            image.load()
            ImageOps.exif_transpose(image, in_place=True)  # upright, as a browser shows it
            picture = image.convert("RGBA" if _has_alpha(image) else "RGB")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ImageRejected(LOGO_NOT_IMAGE) from exc
    side = LOGO_MAX_SIDE
    while True:
        picture.thumbnail((side, side), Image.Resampling.LANCZOS)
        out = BytesIO()
        picture.info.clear()
        picture.save(out, format="PNG")
        if out.tell() < LOGO_MAX_BYTES or side <= 256:
            return out.getvalue()
        side //= 2


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or "transparency" in image.info
