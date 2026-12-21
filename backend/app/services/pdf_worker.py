"""Reads the text layer of an uploaded PDF. Runs only inside parse_worker.py, the memory- and CPU-limited child process
upload_guard.run_parse_worker starts: nothing here can grow the API process. It imports only the standard library and
pypdf.

Modes:
- ``pages`` (the contract upload and the shared pdf_text): {"pages": [raw text per page]}, or {"error": code} with
  code encrypted, pages (more than MAX_PAGES; checked before any text is extracted, with "pages": the count) or
  too_long (the pages read so far passed MAX_CHARS).
- ``brief`` (a PDF brief as a proposal source): {"text": the pages' text, ligatures spelled out, each page stripped,
  non-empty pages joined by blank lines, cut at MAX_PAGES pages and MAX_CHARS characters}. A file with an empty user
  password (permissions only) is read; one that needs a password is {"error": "password"}.
Both: {"error": "too_large"} past a limit below, {"error": "unreadable"} for a file pypdf cannot read.

Limits, from the outside in: the child's address space and CPU time (parse_worker); pypdf's own per-stream
decompression limits, lowered to STREAM_LIMIT; the decoded content of all pages together (CONTENT_LIMIT, checked
before each page's text is extracted); and the page and character limits of the mode. pypdf's warnings (one per bad
line of a font map, say) are never formatted: parse_worker switches logging off before pypdf is imported.
"""

from io import BytesIO

STREAM_LIMIT = 20_000_000
CONTENT_LIMIT = 150_000_000
LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
                           "ﬅ": "st", "ﬆ": "st"})
# pypdf 7 keeps its decompression limits in a Configuration (pypdf.overwrite_configuration); pypdf 6 kept them as
# module constants in pypdf.filters, which pypdf 7 refuses to read (DeprecationError on every PdfReader). The image
# installs the newest pypdf the pyproject allows, so both are handled.
_PYPDF_LIMITS = (
    "maximum_declared_stream_length",
    "array_based_stream_maximum_output_length",
    "zlib_maximum_output_length",
    "lzw_maximum_output_length",
    "run_length_maximum_output_length",
    "jbig2_maximum_output_length",
    "brotli_maximum_output_length",
    "image_maximum_buffer_size",
)
_PYPDF_LEGACY_LIMITS = (
    "MAX_DECLARED_STREAM_LENGTH",
    "MAX_ARRAY_BASED_STREAM_OUTPUT_LENGTH",
    "ZLIB_MAX_OUTPUT_LENGTH",
    "LZW_MAX_OUTPUT_LENGTH",
    "RUN_LENGTH_MAX_OUTPUT_LENGTH",
    "FLATE_MAX_BUFFER_SIZE",
)


class _TooLarge(Exception):
    pass


def tighten_pypdf_limits() -> None:
    """Lower pypdf's per-stream decompression limits to STREAM_LIMIT, the way the installed pypdf takes them."""
    try:
        from pypdf import get_configuration, overwrite_configuration
    except ImportError:  # pypdf 6: module constants
        from pypdf import filters

        for name in _PYPDF_LEGACY_LIMITS:
            value = getattr(filters, name, None)
            if isinstance(value, int) and value > 0:
                setattr(filters, name, min(value, STREAM_LIMIT))
        return
    current = get_configuration()
    overwrites = {}
    for name in _PYPDF_LIMITS:
        value = getattr(current, name, None)
        if isinstance(value, int) and value > 0:
            overwrites[name] = min(value, STREAM_LIMIT)
    overwrite_configuration(**overwrites)


def read(data: bytes, mode: str, max_pages: int, max_chars: int) -> dict:
    from pypdf import PasswordType, PdfReader
    from pypdf.errors import LimitReachedError

    tighten_pypdf_limits()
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
