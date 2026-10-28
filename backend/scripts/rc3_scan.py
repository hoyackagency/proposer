"""Read-only rc.3 §6 A4/A12 and B-line scans; no model call.

    python backend/scripts/rc3_scan.py PDF... [--budget N]... [--phrase S]... [--html H --specs S]

Print one JSON object per input; exit 1 for a ZERO_KEYS count or chart-label cut.
Label checks inspect inline SVG text only. Authorized PNG chart labels require a
separate PDF/image visual read; an empty label-cuts result does not certify pixels.
"""
from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path

from pypdf import PdfReader

ZERO_KEYS = ("##########", "Unknown address", "orphan Schedule a meeting:")
PHRASES = ("##########", "Unknown address", "not established", "subject to validation", "agent pipeline",
           "maximum-thinking", "Brandon's", "Payment terms:", "Ongoing support")
_INSENSITIVE = {"not established", "subject to validation", "agent pipeline", "maximum-thinking"}


def _collapse(text: str) -> str:
    return " ".join(text.split())


def scan_text(text: str, *, budgets=(), phrases=()) -> dict[str, int]:
    flat = _collapse(text)
    counts = {}
    for phrase in PHRASES:
        counts[phrase] = (flat.lower().count(phrase) if phrase in _INSENSITIVE else flat.count(phrase))
        if phrase == "Unknown address":
            counts[ZERO_KEYS[2]] = sum(not match[1].startswith(("http://", "https://", "calendly.com"))
                                       for match in re.finditer(r"Schedule a meeting:\s*(\S*)", text))
    for budget in budgets:
        counts[f"budget ${budget:,.0f}"] = flat.count(f"${budget:,.0f}")
    for phrase in phrases:
        counts[phrase] = flat.count(phrase)
    return counts


def scan_pdf(path, *, budgets=(), phrases=()) -> dict[str, int]:
    return scan_text("\n".join(page.extract_text() or "" for page in PdfReader(path).pages), budgets=budgets, phrases=phrases)


def _strings(value):
    if isinstance(value, str):
        yield _collapse(value)
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _cut(text: str, labels: set[str]) -> str | None:
    if text in labels or not re.search(r"[^\W\d_]", text):
        return None
    if text.endswith("…"):
        stem = text[:-1].rstrip()
        near = sorted(label for label in labels if label.startswith(stem))
        if any(len(label) == len(stem) or not label[len(stem)].isalnum() for label in near):
            return None
        if " " not in stem and any(word.startswith(stem) for label in labels for word in label.split()):
            return None
        return f"{text!r}: cut mid-word (label {near[0]!r})" if near else None
    words = text.split()
    for label in sorted(labels):
        parts = label.split()
        if len(words) <= len(parts) and all(b.startswith(a) for a, b in zip(words, parts)) \
                and (len(words) < len(parts) or any(a != b for a, b in zip(words, parts))):
            return f"{text!r}: cut without an ellipsis (label {label!r})"
    return None


def label_cuts(print_html: str, specs: list[dict]) -> list[str]:
    labels = set(_strings(specs))
    cuts = []
    for inner in re.findall(r"<text\b[^>]*>(.*?)</text\s*>", print_html, flags=re.S | re.I):
        text = _collapse(html.unescape(re.sub(r"<[^>]*>", "", inner)))
        if text and (cut := _cut(text, labels)):
            cuts.append(cut)
    cuts += [f"numbered title {spec['title']!r}" for spec in specs
             if re.match(r"^\s*\d+\.\s", str(spec.get("title") or ""))]
    return cuts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pdfs", nargs="*", type=Path)
    parser.add_argument("--budget", action="append", type=float, default=[])
    parser.add_argument("--phrase", action="append", default=[])
    parser.add_argument("--html", type=Path)
    parser.add_argument("--specs", type=Path)
    args = parser.parse_args(argv)
    if bool(args.html) != bool(args.specs):
        parser.error("--html and --specs must be supplied together")
    if not args.pdfs and not args.html:
        parser.error("provide a PDF or --html and --specs")
    failed = False
    for path in args.pdfs:
        scan = scan_pdf(path, budgets=args.budget, phrases=args.phrase)
        print(json.dumps({"pdf": str(path), "scan": scan}))
        failed |= any(scan[key] for key in ZERO_KEYS)
    if args.html:
        cuts = label_cuts(args.html.read_text(encoding="utf-8"), json.loads(args.specs.read_text(encoding="utf-8")))
        print(json.dumps({"html": str(args.html), "cuts": cuts}))
        failed |= bool(cuts)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
