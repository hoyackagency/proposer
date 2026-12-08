"""Key files that are re-read when they change, so a key replaced in the vault takes effect without a restart.

app.core.config.get_settings() stays the start-time check: it reads every mounted <FIELD>_FILE once and refuses an
empty or unreadable one. A LiveSecret reads the same variable on each use. One os.stat per call compares the file's
(inode, mtime in ns, size) with the last read, so an unchanged file is never read again and a file swapped by an atomic
rename (new inode, same size, same mtime) is still seen. A file that turns empty, unreadable or missing while the app
runs never raises: the last good value stays in effect and one WARNING names the variable (never the value) per change.
When the variable is not set, the value is the cached settings field, read on every call (None for a key with no
settings field, such as the platform status key in app/core/status_key.py).
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from app.core.config import get_settings

LOG = logging.getLogger(__name__)

FileState = Literal["set", "empty", "missing", "unreadable", "not_mounted"]


@dataclass(frozen=True)
class LiveSnapshot:
    """What the key file holds now and what value is in effect. Never serialized; the values stay out of repr."""

    file: FileState
    file_modified_at: datetime | None
    file_value: str | None = dataclass_field(repr=False)
    loaded_value: str | None = dataclass_field(repr=False)


class LiveSecret:
    def __init__(self, field: str) -> None:
        self._field = field
        self._variable = field.upper() + "_FILE"
        self._lock = threading.Lock()
        self._path: str | None = None
        self._seen: tuple | None = None  # the file's identity at the last look: (inode, mtime_ns, size) or a state
        self._loaded: str | None = None
        self._snapshot: LiveSnapshot | None = None

    def value(self) -> str | None:
        return self.snapshot().loaded_value

    def snapshot(self) -> LiveSnapshot:
        path = os.environ.get(self._variable)
        if not path:
            # No file: the start-time Settings value, else the plain variable for a secret with no Settings field
            # (the status key): Railway delivers variables, not files (UAT 2026-12-07).
            value = getattr(get_settings(), self._field, None) or os.environ.get(self._field.upper()) or None
            return LiveSnapshot("not_mounted", None, None, value)
        with self._lock:
            if path != self._path:
                # A new mount: until the file is read, the last good value is the one read at start.
                self._path, self._seen, self._snapshot = path, None, None
                self._loaded = getattr(get_settings(), self._field, None)
            try:
                stat = os.stat(path)
            except FileNotFoundError:
                return self._keep_last_good("missing", ("missing",), None)
            except OSError:
                return self._keep_last_good("unreadable", ("unreadable",), None)
            seen = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
            if seen == self._seen and self._snapshot is not None:
                return self._snapshot
            modified = datetime.fromtimestamp(stat.st_mtime_ns / 1_000_000_000, tz=timezone.utc)
            try:
                text = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
            except (OSError, UnicodeError):
                return self._keep_last_good("unreadable", seen, modified)
            if not text.strip():
                return self._keep_last_good("empty", seen, modified)
            self._loaded, self._seen = text, seen
            self._snapshot = LiveSnapshot("set", modified, text, text)
            return self._snapshot

    def _keep_last_good(self, state: FileState, seen: tuple, modified: datetime | None) -> LiveSnapshot:
        if seen != self._seen or self._snapshot is None:
            LOG.warning("live_secret.%s %s", state, self._variable)
            self._seen = seen
            self._snapshot = LiveSnapshot(state, modified, None, self._loaded)
        return self._snapshot


FIREFLIES = LiveSecret("fireflies_api_key")
COMFY_CLOUD = LiveSecret("comfy_cloud_api_key")
COMFYUI = LiveSecret("comfyui_api_key")


def comfy_cloud_secret() -> LiveSecret:
    return COMFYUI if get_settings().comfyui_api_key else COMFY_CLOUD
