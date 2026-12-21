"""Reads the text layer of an uploaded PDF in its own process, under hard memory and CPU limits.

upload_guard.pdf_page_texts runs this file as ``python -I pdf_worker.py MAX_PAGES MAX_CHARS MAX_MEMORY_BYTES`` with the
PDF on stdin, and it prints one JSON object: {"pages": [text, ...]} or {"error": code} with code one of encrypted,
pages (with "pages": the count), too_long, too_large or unreadable. It imports only the standard library and pypdf, so
it runs the same from the repository and from the image, and nothing it does can grow the API process.

Limits, from the outside in: the address space (MAX_MEMORY_BYTES) and CPU time (CPU_SECONDS) of this process; pypdf's
own per-stream decompression limits, lowered to STREAM_LIMIT; the page count, checked before any text is extracted;
the decoded content of all pages together (CONTENT_LIMIT, checked before each page's text is extracted); and the text
itself (MAX_CHARS, extraction stops once the pages read so far pass it).
"""

import json
import resource
import sys
from io import BytesIO

STREAM_LIMIT = 20_000_000
CONTENT_LIMIT = 150_000_000
CPU_SECONDS = 90
_PYPDF_LIMITS = (
    "MAX_DECLARED_STREAM_LENGTH",
    "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH",
    "ZLIB_MAX_OUTPUT_LENGTH",
    "LZW_MAX_OUTPUT_LENGTH",
    "RUN_LENGTH_MAX_OUTPUT_LENGTH",
    "FLATE_MAX_BUFFER_SIZE",
)


def read(data: bytes, max_pages: int, max_chars: int) -> dict:
    from pypdf import PdfReader, filters
    from pypdf.errors import LimitReachedError

    for name in _PYPDF_LIMITS:  # pypdf documents these module limits as the place to tighten or relax them
        value = getattr(filters, name, None)
        if isinstance(value, int) and value > 0:
            setattr(filters, name, min(value, STREAM_LIMIT))
    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            return {"error": "encrypted"}
        count = len(reader.pages)
    except (LimitReachedError, MemoryError, RecursionError):
        return {"error": "too_large"}
    except Exception:  # noqa: BLE001 - pypdf raises many types on a damaged file; all of them mean unreadable
        return {"error": "unreadable"}
    if count > max_pages:
        return {"error": "pages", "pages": count}
    texts: list[str] = []
    characters = 0
    content = 0
    for page in reader.pages:
        try:
            stream = page.get_contents()
            content += len(stream.get_data()) if stream is not None else 0
            if content > CONTENT_LIMIT:
                return {"error": "too_large"}
            text = page.extract_text() or ""
        except (LimitReachedError, MemoryError, RecursionError):
            return {"error": "too_large"}
        except Exception:  # noqa: BLE001
            return {"error": "unreadable"}
        characters += len(text)
        if characters > max_chars:
            return {"error": "too_long"}
        texts.append(text)
    return {"pages": texts}


def _limit(kind: int, value: int) -> None:
    """Lower the soft and hard limit to value (never above a hard limit the process already has)."""
    hard = resource.getrlimit(kind)[1]
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def main() -> int:
    max_pages, max_chars, max_memory = (int(arg) for arg in sys.argv[1:4])
    _limit(resource.RLIMIT_AS, max_memory)
    _limit(resource.RLIMIT_CPU, CPU_SECONDS)
    data = sys.stdin.buffer.read()
    try:
        result = read(data, max_pages, max_chars)
    except MemoryError:
        result = {"error": "too_large"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
