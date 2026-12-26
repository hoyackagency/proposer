"""Request body limits for the upload routes (security follow-up to Phase 13 plan 13-03, round 2).

FastAPI's File(...) parameters are parsed by Starlette's multipart parser before a route runs, and that parser has no
per-file limit: it keeps 1 MB in memory and writes the rest to a temporary file, so a route's own size check used to
run only after the whole body was on disk (a 400 MB body was spooled in full, then answered 413). UploadBodyLimit sits
in front of the routes in UPLOAD_LIMITS: a request whose Content-Length is over the route's cap is answered 413 before
a byte of its body is read, and a body without one (chunked) is counted as the parser reads it and refused at the cap
(bounded_receive). Every cap is the route's file limit plus MULTIPART_ALLOWANCE for the multipart framing and small
form fields, so a file at the route's own limit still gets the route's own answer.

The recording upload (routes/recordings.py) has a cap that depends on Conch and checks it itself, with the same
bounded_receive.
"""

import asyncio
import re
import threading
import time

from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.services.image_guard import LOGO_MAX_BYTES
from app.services.upload_guard import MAX_UPLOAD_BYTES

MULTIPART_ALLOWANCE = 64 * 1024

_UPLOAD_TOO_LARGE = "The file is larger than 25 MB. Upload a smaller file."
_BATCH_TOO_LARGE = "What you added is larger than 25 MB in all. Remove something and try again."
_LOGO_TOO_LARGE = "The logo must be smaller than 2.5 MB."


class BodyTooLarge(HTTPException):
    """A request body over its route's cap. An HTTPException, so FastAPI passes it through its form parsing (which
    turns any other error into a 400) to the handler app.main installs (body_too_large_response)."""

    def __init__(self, detail: str, code: str | None = None) -> None:
        super().__init__(status_code=413, detail=detail)
        self.code = code


def body_too_large_response(exc: BodyTooLarge) -> JSONResponse:
    content = {"detail": exc.detail, **({"code": exc.code} if exc.code else {})}
    return JSONResponse(content, status_code=413, headers={"Connection": "close"})


def bounded_receive(receive, cap: int, error: Exception):
    """receive, raising error once the http.request bodies it has passed on add up to more than cap bytes."""
    total = 0

    async def bounded():
        nonlocal total
        message = await receive()
        if message.get("type") == "http.request":
            total += len(message.get("body", b""))
            if total > cap:
                raise error
        return message

    return bounded


def upload_limits(prefix: str) -> list[tuple[re.Pattern, int, str, str | None]]:
    """(path pattern, body cap in bytes, 413 detail, 413 code) for every route that takes a file upload but the
    recording upload."""
    segment = r"[^/]+"
    upload = MAX_UPLOAD_BYTES + MULTIPART_ALLOWANCE
    logo = LOGO_MAX_BYTES + MULTIPART_ALLOWANCE
    table = [
        (r"/setup/autofill", upload, _UPLOAD_TOO_LARGE, None),
        (r"/setup/autofill/batch", upload, _BATCH_TOO_LARGE, None),
        (r"/setup/interview/answer", 2 * 1024 * 1024, "Shorten the setup answer.", None),
        (rf"/setup/autofill/{segment}/apply", 4 * 1024 * 1024, "Shorten the setup edits.", None),
        (r"/imports/(?:contract|extract-text|scan-proposal)", upload, _UPLOAD_TOO_LARGE, None),
        (r"/proposals/intake", upload, _BATCH_TOO_LARGE, None),
        (rf"/proposals/{segment}/sources/documents", upload, "The document is larger than 25 MB", None),
        (rf"/proposals/{segment}/transcripts", upload,
         "The transcript file is larger than 25 MB. Upload a smaller file.", None),
        (rf"/clients/{segment}/logo", logo, "Client logo must be smaller than 2.5MB", None),
        (r"/settings/identity/logo", logo, _LOGO_TOO_LARGE, "logo_too_large"),
    ]
    return [(re.compile(rf"^{re.escape(prefix)}{path}/?$"), cap, detail, code) for path, cap, detail, code in table]


UPLOAD_SLOTS = threading.BoundedSemaphore(4)
INTAKE_SLOTS = threading.BoundedSemaphore(8)  # intakes that run at once, each waiting for a model for up to a minute
SLOT_KEY, PERMIT_KEY = "northstar.upload_slot", "northstar.intake_permit"
MANY_READ = "Many proposals are being read right now. Try again in a moment."
_BUSY = "All upload slots are busy. Try again shortly."
RECORDING_SLOTS = threading.BoundedSemaphore(1)


def intake_deadline(receive, seconds):
    deadline = time.monotonic() + seconds

    async def timed():
        try:
            async with asyncio.timeout_at(asyncio.get_running_loop().time() + max(0, deadline - time.monotonic())):
                return await receive()
        except TimeoutError as exc:
            raise HTTPException(408, "Upload timed out. Please try again.") from exc

    return timed


class _Slot:
    """A taken upload slot. It is given back once however often that is asked, and can be taken again."""

    def __init__(self, slots) -> None:
        self.slots = slots
        self.held = True
        self.lock = threading.Lock()

    def release(self) -> None:
        with self.lock:
            if self.held:
                self.held = False
                self.slots.release()

    def take(self) -> bool:
        with self.lock:
            if not self.held:
                self.held = self.slots.acquire(blocking=False)
            return self.held


def files_read(scope) -> None:
    """Called by the route of a request that waits for a model after its files (the intake): the files are read and
    parsed, so its upload slot is free for the next upload. Its place among the intakes stays until it answers."""
    slot = scope.get(SLOT_KEY)
    if slot is not None:
        slot.release()


def files_to_read(scope) -> None:
    """Called by that route before it reads its files: a request that gave its upload slot back while it waited for
    another one (waits) takes its place among the intakes and a slot again, or is told to try again (429, 503). One that
    still holds them keeps them."""
    permit, slot = scope.get(PERMIT_KEY), scope.get(SLOT_KEY)
    if permit is not None and not permit.take():
        raise HTTPException(429, MANY_READ, headers={"Retry-After": "10"})
    if slot is not None and not slot.take():
        raise HTTPException(503, _BUSY, headers={"Retry-After": "10"})


def waits(scope) -> None:
    """Called by that route before a request waits for another one with the same id: it reads nothing meanwhile, so it
    gives back its upload slot and its place among the intakes. files_to_read takes both again, if it reads after all."""
    for key in (SLOT_KEY, PERMIT_KEY):
        if (held := scope.get(key)) is not None:
            held.release()


class UploadBodyLimit:
    """Caps the request body of the upload routes (module docstring). Pure ASGI: every other request passes through
    untouched."""

    def __init__(self, app, prefix: str) -> None:
        self.app = app
        self.limits = upload_limits(prefix)
        self.recording = re.compile(rf"^{re.escape(prefix)}/proposals/[^/]+/recordings/?$")
        # It waits for a model after its files are read, so its route gives the upload slot back then (files_read): four
        # of them would stop every upload. How many of them run at once has its own number (INTAKE_SLOTS).
        self.reads_on = re.compile(rf"^{re.escape(prefix)}/proposals/intake/?$")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT"}:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        recording = self.recording.fullmatch(path)
        if not recording:
            for pattern, cap, detail, code in self.limits:
                if pattern.fullmatch(path):
                    break
            else:
                await self.app(scope, receive, send)
                return
            error = BodyTooLarge(detail, code)
            declared = _content_length(scope)
            if declared is not None and declared > cap:
                await body_too_large_response(error)(scope, receive, send)
                return
            receive = bounded_receive(receive, cap, error)
        slots = RECORDING_SLOTS if recording else UPLOAD_SLOTS
        permit = None  # of an intake: its place among the ones that run at once
        if self.reads_on.fullmatch(path):
            if not INTAKE_SLOTS.acquire(blocking=False):
                await _busy()(scope, receive, send)
                return
            permit = _Slot(INTAKE_SLOTS)
        if not slots.acquire(blocking=False):
            if permit is not None:
                permit.release()
            await _busy()(scope, receive, send)
            return
        slot = _Slot(slots)
        if permit is not None:
            scope[SLOT_KEY], scope[PERMIT_KEY] = slot, permit
        try:
            await self.app(scope, intake_deadline(receive, 3600 if recording else 180), send)
        finally:
            slot.release()
            if permit is not None:
                permit.release()


def _busy() -> JSONResponse:
    return JSONResponse({"detail": _BUSY}, status_code=503, headers={"Retry-After": "10", "Connection": "close"})


def _content_length(scope) -> int | None:
    for name, value in scope.get("headers") or ():
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None
