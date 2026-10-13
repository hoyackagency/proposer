# backend/app/services/export_check/patterns.py
"""Contact and address patterns shared by the Upwork-safe scrubber and the upwork_leak check."""

import re

UPWORK_PLACEHOLDER = "##########"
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
PHONE_RE = re.compile(
    r"(?x)(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?:\s*-\s*(?:Cell|Office|Mobile|Phone))?"
)
OFFICES_RE = re.compile(r"with offices located at\s+[^()|\n]+", re.IGNORECASE)
CONTACT_PATTERNS = (("email address", EMAIL_RE), ("Calendly link", CALENDLY_RE), ("URL", URL_RE), ("phone number", PHONE_RE))
