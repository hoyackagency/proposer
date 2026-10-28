# backend/app/services/export_check/patterns.py
"""Contact and address patterns shared by the Upwork-safe scrubber and the upwork_leak check."""

import re
from functools import lru_cache

HOYACK_ADDRESSES = (
    "118 Broadway, \\#221, San Antonio, TX 78205",
    "118 Broadway, #221, San Antonio, TX 78205",
    "118 Broadway, #221, San Antonio TX 78205",
    "118 Broadway, Suite 221, San Antonio, Texas 78205",
    "118 Broadway, Suite 221 San Antonio, Texas 78205",
    "118 Broadway",
    "Suite 221",
    "San Antonio, Texas 78205",
    "San Antonio TX 78205",
    "San Antonio, TX 78205",
)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
CALENDLY_RE = re.compile(r"(?i)https?://calendly\.com/[^\s)<>]+")
URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s)<>]+")


class _PhonePattern:
    """A shared phone matcher with variable-width client-ID prefix exclusions.

    Python re lookbehinds are fixed-width; checking the prefix explicitly supports
    whitespace runs (including line breaks) without consuming the ID label.
    """

    _number = re.compile(
        r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-]?)\d{3}[\s.-]?\d{4}(?!\d)"
        r"(?:\s*-\s*(?:Cell|Office|Mobile|Phone))?")
    pattern = _number.pattern
    _id_prefix = re.compile(r"(?i)\b(?:upwork client|client id)\s+$")

    def finditer(self, text):
        for match in self._number.finditer(text):
            if not self._id_prefix.search(text[:match.start()]):
                yield match

    def search(self, text):
        return next(self.finditer(text), None)

    def sub(self, replacement, text):
        parts, start = [], 0
        for match in self.finditer(text):
            parts.extend((text[start:match.start()], replacement(match) if callable(replacement) else replacement))
            start = match.end()
        return "".join((*parts, text[start:]))


PHONE_RE = _PhonePattern()


@lru_cache(maxsize=256)
def address_pattern(address: str) -> re.Pattern[str]:
    tokens = re.findall(r"\w+", address)
    pattern = r"(?<!\w)" + r"[\W_]*".join(re.escape(t) for t in tokens) + r"(?!\w)" if tokens else r"(?!)"
    return re.compile(pattern, re.IGNORECASE)


OFFICES_RE = re.compile(r"with offices located at\s+[^()|\n]+", re.IGNORECASE)
CONTACT_PATTERNS = (("email address", EMAIL_RE), ("Calendly link", CALENDLY_RE), ("URL", URL_RE), ("phone number", PHONE_RE))
