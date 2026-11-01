"""Conch callback authentication (guide section 5). Only authenticates; it parses nothing."""

import hashlib
import hmac
import re
import time


class CallbackRejected(Exception):
    """A callback the receiver refuses; status is the HTTP status to answer with, message is a short safe string."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def verify_conch_signature(raw: bytes, timestamp: str, signature: str,
                           secret: str, *, now: int | None = None) -> None:
    if not secret or len(raw) > 64 * 1024:
        raise CallbackRejected(401, "Invalid callback")
    if not re.fullmatch(r"[0-9]{1,12}", timestamp):
        raise CallbackRejected(401, "Invalid callback timestamp")
    current = int(time.time()) if now is None else now
    if abs(current - int(timestamp)) > 300:
        raise CallbackRejected(401, "Expired callback")
    if not re.fullmatch(r"sha256=[a-f0-9]{64}", signature):
        raise CallbackRejected(401, "Invalid callback signature")
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), timestamp.encode("ascii") + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise CallbackRejected(401, "Invalid callback signature")
