"""Reads an uploaded PDF or Word file in its own process, under hard memory and CPU limits.

upload_guard.run_parse_worker runs this file as ``python -I parse_worker.py REQUEST`` with an empty environment and
the file on stdin; it prints one JSON object on stdout. REQUEST is a JSON object: ``mode``, ``max_pages``,
``max_chars``, ``max_memory`` (bytes of address space) and, for Word, ``limits`` (upload_guard's DOCX_* limits, set
here before the file is opened, so the parent's values are the ones that apply).

Modes:
- ``pages`` and ``brief``: a PDF, read by pdf_worker.read (see its docstring for the answers).
- ``docx_text`` (extract_import_text): {"text": the document's text}.
- ``docx_markdown`` (the contract upload): {"title": suggested title, "body": the Markdown}.
Word modes answer {"error": "rejected", "message": plain refusal} when a limit refused the file, {"error":
"too_long"} past ``max_chars``, {"error": "too_large"} on running out of memory or recursion, and {"error":
"unreadable"} for a file that cannot be read.

Nothing the parsers log or warn reaches the parent: logging and warnings are switched off before any parser is
imported, stderr is /dev/null (the parent also gives the child no stderr pipe), and stdout carries only the answer
(the parent reads it through a size cap and kills the child past it).
"""

import base64
import json
import logging
import os
import resource
import sys
import warnings
from pathlib import Path

CPU_SECONDS = 90
WORD_MODES = {"docx_text", "docx_markdown"}


def _limit(kind: int, value: int) -> None:
    """Set the soft and hard limit to value (never above a hard limit the process already has)."""
    hard = resource.getrlimit(kind)[1]
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def _silence() -> None:
    """No log record or warning is formatted or written: pypdf logs one warning per bad line of a font map, which once
    sent gigabytes to a parent that buffered stderr."""
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    sys.stderr = open(os.devnull, "w")  # noqa: SIM115 - for the life of the process


def read_word(data: bytes, mode: str, max_chars: int, limits: dict) -> dict:
    from app.services import import_service, upload_guard

    for name in upload_guard.WORD_LIMIT_NAMES:  # the only names the request may set
        value = limits.get(name)
        if isinstance(value, int) and value > 0:
            setattr(upload_guard, name, value)
    try:
        if mode == "docx_text":
            return {"text": import_service._docx_text(data, max_chars=max_chars)}
        title, body = import_service._docx_markdown(data, max_chars=max_chars)
        return {"title": title, "body": body}
    except upload_guard.TextTooLong:
        return {"error": "too_long"}
    except upload_guard.UploadRejected as exc:
        return {"error": "rejected", "message": str(exc)}
    except (MemoryError, RecursionError):
        return {"error": "too_large"}
    except Exception:  # noqa: BLE001 - python-docx and lxml raise many types on a damaged file
        return {"error": "unreadable"}


def main() -> int:
    request = json.loads(sys.argv[1])
    mode = request["mode"]
    _limit(resource.RLIMIT_AS, int(request["max_memory"]))
    _limit(resource.RLIMIT_CPU, CPU_SECONDS)
    _silence()
    answer = sys.stdout.buffer
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - a stray print() from a parser cannot corrupt the answer
    data = sys.stdin.buffer.read()
    # The backend root (the directory holding app/): -I leaves the script's directory and the working directory off
    # sys.path. The app package's __init__ is a docstring, so this imports only the reader modules and their parsers.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    try:
        if mode == "logo":
            from app.services import image_guard
            try:
                png = image_guard.normalize_in_child(data)
                result = {"png": base64.b64encode(png).decode("ascii")}
            except image_guard.ImageRejected as exc:
                result = {"error": "pixels" if str(exc) == image_guard.LOGO_TOO_MANY_PIXELS else "invalid"}
            except Exception:  # noqa: BLE001 - refuse malformed image data from any decoder
                result = {"error": "invalid"}
        elif mode == "setup_html":
            from dataclasses import asdict

            from app.services.setup_fill.brand import read_identity
            result = asdict(read_identity(data.decode("utf-8"), request["origin"]))
        elif mode == "setup_css":
            from app.services.setup_fill.brand import css_colors
            result = css_colors(data.decode("utf-8", errors="replace"))
        elif mode == "setup_logo":
            from app.services.setup_fill.brand import convert_logo
            try:
                result = convert_logo(data)
            except Exception:  # noqa: BLE001 -- reject any malformed image without exposing decoder messages
                result = {"error": "invalid"}
        elif mode == "setup":
            from app.services.setup_fill.parse import read_setup
            result = read_setup(data, request.get("templates"))
        elif mode == "scan":
            from app.services.import_scan_service import scan_proposal_text
            try:
                result = {"report": scan_proposal_text(data.decode("utf-8")).as_dict()}
            except ValueError:
                result = {"error": "too_large"}
        elif mode in WORD_MODES:
            result = read_word(data, mode, int(request["max_chars"]), request.get("limits") or {})
        else:
            from app.services import pdf_worker

            result = pdf_worker.read(data, mode, int(request["max_pages"]), int(request["max_chars"]))
    except MemoryError:
        result = {"error": "too_large"}
    answer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    answer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
