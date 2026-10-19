"""Application logging: INFO to stderr and a rotating logs/app.log, every line redacted.

configure() is called first in the FastAPI lifespan and by the scripts that run outside uvicorn. It never touches the
uvicorn.* loggers (the WS10 smoke fixture starts uvicorn in-process with log_config=None and restores their levels).
"""

from __future__ import annotations

import logging
import logging.config
from pathlib import Path

# Relative to the working directory, like the writer's logs/proposal_writer.jsonl. Resolved at call time so tests can
# repoint it.
APP_LOG_PATH = Path("logs/app.log")
APP_LOG_BYTES = 20 * 1024 * 1024
APP_LOG_BACKUPS = 5
FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
WITHHELD = "[log message withheld: redaction failed]"


class RedactingFilter(logging.Filter):
    """Applies hermes_client.redact to a record's message, exception text and stack text. Never raises."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            from app.services.hermes_client import redact

            try:
                original = record.getMessage()
            except Exception:  # a non-string msg, or args that do not fit the format
                original = f"{record.msg!s} {record.args!r}" if record.args else str(record.msg)
                record.args = None
                record.msg = original
            cleaned = redact(original)
            if cleaned != original:
                record.msg, record.args = cleaned, None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
        except Exception:
            record.msg, record.args, record.exc_info, record.exc_text, record.stack_info = WITHHELD, None, None, None, None
        return True


def _is_ours(handler: logging.Handler) -> bool:
    return bool(getattr(handler, "_proposer_app_log", False))


def configure() -> None:
    """Install the stderr and rotating-file handlers on the root logger at INFO. Idempotent."""
    path = Path(APP_LOG_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    foreign = [handler for handler in root.handlers if not _is_ours(handler)]
    logging.config.dictConfig({
        "version": 1,
        "incremental": False,
        "disable_existing_loggers": False,
        "filters": {"redact": {"()": RedactingFilter}},
        "formatters": {"app": {"format": FORMAT}},
        "handlers": {
            "stderr": {"class": "logging.StreamHandler", "level": "INFO", "formatter": "app", "filters": ["redact"]},
            "file": {
                "class": "logging.handlers.RotatingFileHandler", "level": "INFO", "formatter": "app",
                "filters": ["redact"], "filename": str(path), "maxBytes": APP_LOG_BYTES,
                "backupCount": APP_LOG_BACKUPS, "encoding": "utf-8",
            },
        },
        "root": {"level": "INFO", "handlers": ["stderr", "file"]},
    })
    for handler in root.handlers:
        handler._proposer_app_log = True  # type: ignore[attr-defined]
    for handler in foreign:  # handlers someone else put on the root logger (pytest capture, a host app) stay
        root.addHandler(handler)
    for handler in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
