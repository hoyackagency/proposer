"""Reads the text layer of an uploaded PDF in its own process, under hard memory and CPU limits.

upload_guard.run_pdf_worker runs this file as ``python -I pdf_worker.py MODE MAX_PAGES MAX_CHARS MAX_MEMORY_BYTES``
with the PDF on stdin, and it prints one JSON object. It imports only the standard library and pypdf, so it runs the
same from the repository and from the image, and nothing it does can grow the API process.

Modes:
- ``pages`` (the contract upload and the shared pdf_text): {"pages": [raw text per page]}, or {"error": code} with
  code encrypted, pages (more than MAX_PAGES; checked before any text is extracted, with "pages": the count) or
  too_long (the pages read so far passed MAX_CHARS).
- ``brief`` (a PDF brief as a proposal source): {"text": the pages' text, ligatures spelled out, each page stripped,
  non-empty pages joined by blank lines, cut at MAX_PAGES pages and MAX_CHARS characters}. A file with an empty user
  password (permissions only) is read; one that needs a password is {"error": "password"}.
Both: {"error": "too_large"} past a limit below, {"error": "unreadable"} for a file pypdf cannot read.

Limits, from the outside in: the address space (MAX_MEMORY_BYTES) and CPU time (CPU_SECONDS) of this process; pypdf's
own per-stream decompression limits, lowered to STREAM_LIMIT; the decoded content of all pages together
(CONTENT_LIMIT, checked before each page's text is extracted); and the page and character limits of the mode.
"""

import json
import resource
import sys
from io import BytesIO

STREAM_LIMIT = 20_000_000
CONTENT_LIMIT = 150_000_000
CPU_SECONDS = 90
LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
                           "ﬅ": "st", "ﬆ": "st"})
_PYPDF_LIMITS = (
    "MAX_DECLARED_STREAM_LENGTH",
    "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH",
    "ZLIB_MAX_OUTPUT_LENGTH",
    "LZW_MAX_OUTPUT_LENGTH",
    "RUN_LENGTH_MAX_OUTPUT_LENGTH",
    "FLATE_MAX_BUFFER_SIZE",
)


class _TooLarge(Exception):
    pass


def read(data: bytes, mode: str, max_pages: int, max_chars: int) -> dict:
    from pypdf import PasswordType, PdfReader, filters
    from pypdf.errors import LimitReachedError

    for name in _PYPDF_LIMITS:  # pypdf documents these module limits as the place to tighten or relax them
        value = getattr(filters, name, None)
        if isinstance(value, int) and value > 0:
            setattr(filters, name, min(value, STREAM_LIMIT))
    content = 0

    def page_text(page) -> str:
        nonlocal content
        stream = page.get_contents()
        content += len(stream.get_data()) if stream is not None else 0
        if content > CONTENT_LIMIT:
            raise _TooLarge
        return page.extract_text() or ""

    try:
        reader = PdfReader(BytesIO(data))
        if mode == "brief":
            if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
                return {"error": "password"}
            parts: list[str] = []
            size = 0
            for index, page in enumerate(reader.pages):
                if index >= max_pages or size >= max_chars:
                    break
                text = page_text(page).translate(LIGATURES).strip()
                if text:
                    size += len(text) + (2 if parts else 0)
                    parts.append(text)
            return {"text": "\n\n".join(parts)[:max_chars]}
        if reader.is_encrypted:
            return {"error": "encrypted"}
        count = len(reader.pages)
        if count > max_pages:
            return {"error": "pages", "pages": count}
        texts: list[str] = []
        characters = 0
        for page in reader.pages:
            text = page_text(page)
            characters += len(text)
            if characters > max_chars:
                return {"error": "too_long"}
            texts.append(text)
        return {"pages": texts}
    except (_TooLarge, LimitReachedError, MemoryError, RecursionError):
        return {"error": "too_large"}
    except Exception:  # noqa: BLE001 - pypdf raises many types on a damaged file; all of them mean unreadable
        return {"error": "unreadable"}


def _limit(kind: int, value: int) -> None:
    """Set the soft and hard limit to value (never above a hard limit the process already has)."""
    hard = resource.getrlimit(kind)[1]
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def main() -> int:
    mode = sys.argv[1]
    max_pages, max_chars, max_memory = (int(arg) for arg in sys.argv[2:5])
    _limit(resource.RLIMIT_AS, max_memory)
    _limit(resource.RLIMIT_CPU, CPU_SECONDS)
    data = sys.stdin.buffer.read()
    try:
        result = read(data, mode, max_pages, max_chars)
    except MemoryError:
        result = {"error": "too_large"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
