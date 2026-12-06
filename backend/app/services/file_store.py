"""The bucket behind the files on disk (NRST-33).

Proposer works on local files: an export is rendered into a directory, a cover is written beside its siblings, a
logo is embedded by path. That stays. With a bucket configured (STORAGE_BUCKET and the STORAGE_S3_* settings for any
S3-compatible store, or STORAGE_SUPABASE_URL and STORAGE_SUPABASE_SECRET_KEY for Supabase Storage over its REST API,
app/services/supabase_storage.py) the disk becomes a working copy and the bucket holds the files:

* ``publish(path)`` after a file is written puts it in the bucket;
* ``materialize(path)`` before a file is read fetches it when the disk does not have it, so a container that starts
  with an empty disk serves what an earlier one wrote;
* ``discard(path)`` / ``discard_tree(directory)`` where a file is deleted removes it from the bucket too.

With no bucket configured every function is a no-op and the disk is all there is, as before.

An object's key is where its file sits under one of three roots: ``documents/`` (generated_documents_dir),
``client-assets/`` (client_assets_dir: logos, and ``visuals/<proposal id>/``) and ``msa-templates/`` (the MSA
directory). A path under none of them has no key and is left alone. Keys carry no organization: the bucket is
private and only this app reads it, on behalf of a caller app.core.tenancy has already held to their organization.

Supabase Storage refuses an object name with any character outside ASCII letters, digits and `` /&$@=;:+,?!*'()_.-``
(an en or em dash, square brackets, ``~``, ``%`` or an accented letter is a 400; measured 2026-11-20), and export file
names keep their title's dashes and brackets. So the part of the key under its root is escaped: every other character
becomes ``=`` and the hex of its UTF-8 bytes (``—`` is ``=E2=80=94``), and ``=`` itself is ``=3D``.
``decode_key_part`` turns it back, so a pulled file gets its own name. A name already in the safe set keeps its key.

Not in the bucket: the chart cache (rebuilt on demand), an export's intermediate files, and the Conch spool
(recordings on their way to Conch, up to gigabytes each).
"""

import errno
import logging
import os
import re
import string
import threading
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from app.core.config import get_settings

LOGGER = logging.getLogger(__name__)
_SETTINGS = ("storage_bucket", "storage_s3_endpoint", "storage_s3_access_key_id", "storage_s3_secret_access_key")
# The Supabase Storage REST backend (staging plan 4): the bucket plus the project URL and its secret key.
_SUPABASE_SETTINGS = ("storage_bucket", "storage_supabase_url", "storage_supabase_secret_key")


def _supabase() -> bool:
    settings = get_settings()
    return bool(settings.storage_supabase_url or settings.storage_supabase_secret_key)
_client_lock = threading.Lock()
_client = None


class StorageError(RuntimeError):
    """The bucket could not be written to or read from."""


# The characters a key keeps as they are: Supabase's safe set without "=", which is the escape.
_KEY_SAFE = frozenset(string.ascii_letters + string.digits + "/ &$@;:+,?!*'()_.-")
_ESCAPED = re.compile(r"(?:=[0-9A-F]{2})+")


def encode_key_part(part: str) -> str:
    """The path under a root as a key Supabase Storage accepts (see the module docstring)."""
    return "".join(ch if ch in _KEY_SAFE else "".join(f"={byte:02X}" for byte in ch.encode()) for ch in part)


def decode_key_part(part: str) -> str:
    """encode_key_part reversed."""
    return _ESCAPED.sub(lambda m: bytes.fromhex(m.group().replace("=", "")).decode(), part)


def enabled() -> bool:
    return bool(get_settings().storage_bucket)


def check_configuration() -> None:
    """Refuse to start half-configured or with a bucket that cannot be reached. The lifespan calls it."""
    settings = get_settings()
    supabase = _supabase()
    names = _SUPABASE_SETTINGS if supabase else _SETTINGS
    given = [name for name in names if getattr(settings, name)]
    if not given:
        if settings.storage_required:
            raise RuntimeError("STORAGE_REQUIRED is set but no bucket is configured "
                               "(STORAGE_BUCKET with STORAGE_SUPABASE_* or STORAGE_S3_*)")
        LOGGER.info("storage.off files are kept on this machine's disk only")
        return
    if supabase and any(getattr(settings, name) for name in _SETTINGS if name != "storage_bucket"):
        raise RuntimeError("File storage names both STORAGE_SUPABASE_* and STORAGE_S3_*: choose one")
    if len(given) != len(names):
        missing = ", ".join(name.upper() for name in names if name not in given)
        raise RuntimeError(f"File storage is half-configured: {missing} not set")
    try:
        client().head_bucket(Bucket=settings.storage_bucket)
    except Exception as error:
        raise RuntimeError(f"The storage bucket {settings.storage_bucket!r} cannot be reached: {error}") from error
    LOGGER.info("storage.on bucket=%s backend=%s", settings.storage_bucket,
                "supabase" if supabase else settings.storage_s3_endpoint)


def client():
    """The S3 client, made on first use (boto3 clients are safe to share between threads)."""
    global _client
    with _client_lock:
        if _client is None and _supabase():
            from app.services.supabase_storage import SupabaseStorage

            settings = get_settings()
            _client = SupabaseStorage(settings.storage_supabase_url, settings.storage_supabase_secret_key)
        if _client is None:
            import boto3
            from botocore.config import Config

            settings = get_settings()
            _client = boto3.client(
                "s3",
                endpoint_url=settings.storage_s3_endpoint,
                region_name=settings.storage_s3_region,
                aws_access_key_id=settings.storage_s3_access_key_id,
                aws_secret_access_key=settings.storage_s3_secret_access_key,
                # Path-style addresses: what Supabase Storage and MinIO serve.
                config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3, "mode": "standard"},
                              connect_timeout=10, read_timeout=60),
            )
        return _client


@lru_cache
def _msa_dir() -> Path:
    from app.services.msa_template_service import DOCS_DIR

    return DOCS_DIR


def _roots() -> tuple[tuple[str, Path], ...]:
    settings = get_settings()
    return (
        ("documents", Path(settings.generated_documents_dir).resolve()),
        ("client-assets", Path(settings.client_assets_dir).resolve()),
        ("msa-templates", _msa_dir().resolve()),
    )


def key_of(path: Path | str) -> str | None:
    """The object key of a local file, or None for a path under none of the roots."""
    resolved = Path(path).resolve()
    for area, root in _roots():
        if resolved.is_relative_to(root) and resolved != root:
            return f"{area}/{encode_key_part(resolved.relative_to(root).as_posix())}"
    return None


def _prefix_of(directory: Path | str) -> str | None:
    """The key prefix of a directory: a root itself, or a directory under one."""
    resolved = Path(directory).resolve()
    for area, root in _roots():
        if resolved == root:
            return area
    return key_of(resolved)


def _missing(error: Exception) -> bool:
    code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
    return code in {"404", "NoSuchKey", "NotFound"}


def publish(path: Path | str) -> None:
    """Put the file in the bucket under its key. Raises StorageError when the bucket refuses: the caller's write
    has then not happened as far as the next container is concerned."""
    key = key_of(path) if enabled() else None
    if key is None:
        return
    try:
        client().upload_file(str(path), get_settings().storage_bucket, key)
    except Exception as error:
        raise StorageError(f"Could not store {key}: {error}") from error


def materialize(path: Path | str) -> bool:
    """Make sure the file is on disk, fetching it from the bucket when it is not. True when it is there afterwards."""
    path = Path(path)
    if path.is_file():
        return True
    key = key_of(path) if enabled() else None
    if key is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")  # two requests may fetch the same file at once
    try:
        client().download_file(get_settings().storage_bucket, key, str(temporary))
        os.replace(temporary, path)
    except Exception as error:
        temporary.unlink(missing_ok=True)
        if _missing(error):
            return False
        raise StorageError(f"Could not fetch {key}: {error}") from error
    return True


def stored(path: Path | str) -> bool:
    """Whether the bucket holds the file (False with no bucket, or for a path with no key)."""
    key = key_of(path) if enabled() else None
    if key is None:
        return False
    try:
        client().head_object(Bucket=get_settings().storage_bucket, Key=key)
    except Exception as error:
        if _missing(error):
            return False
        raise StorageError(f"Could not look for {key}: {error}") from error
    return True


def discard(path: Path | str) -> None:
    """Remove the file from the bucket. Best effort: a file that stays is an orphan, and the row that named it is
    already gone, so a failure is logged and not raised."""
    key = key_of(path) if enabled() else None
    if key is None:
        return
    try:
        client().delete_object(Bucket=get_settings().storage_bucket, Key=key)
    except Exception:
        LOGGER.warning("storage.discard_failed key=%s", key, exc_info=True)


def _objects_under(prefix: str) -> list[tuple[str, int]]:
    """(key, size) of every object under a prefix."""
    bucket, objects, token = get_settings().storage_bucket, [], None
    while True:
        page = client().list_objects_v2(Bucket=bucket, Prefix=prefix, **({"ContinuationToken": token} if token else {}))
        objects += [(item["Key"], int(item.get("Size", -1))) for item in page.get("Contents", [])]
        token = page.get("NextContinuationToken")
        if not token:
            return objects


def _keys_under(prefix: str) -> list[str]:
    return [key for key, _ in _objects_under(prefix)]


# A local write the disk refuses: the MSA directory is mounted read-only in the container.
_DISK_REFUSED = (errno.EROFS, errno.EACCES, errno.EPERM)


def discard_tree(directory: Path | str) -> None:
    """Remove everything the bucket holds under a directory (a proposal's visuals). Best effort, like discard."""
    prefix = _prefix_of(directory) if enabled() else None
    if prefix is None:
        return
    try:
        for key in _keys_under(prefix + "/"):
            client().delete_object(Bucket=get_settings().storage_bucket, Key=key)
    except Exception:
        LOGGER.warning("storage.discard_failed prefix=%s", prefix, exc_info=True)


def pull_tree(directory: Path | str) -> int:
    """Fetch what the bucket holds under a directory that the disk lacks or holds at another size; how many files were
    fetched. For the small directories that are listed from disk (the MSA templates), at startup.

    A file already on disk at the same size is left alone, so a read-only directory that already has its files (the
    container mounts ./docs read-only) costs nothing. A write the disk refuses is logged as storage.pull_skipped and
    the rest go on: the app lists templates from disk and starts with what is there. A bucket that cannot be listed or
    read is still a StorageError, as before.
    """
    directory = Path(directory)
    prefix = _prefix_of(directory) if enabled() else None
    if prefix is None:
        return 0
    try:
        objects = _objects_under(prefix + "/")
    except Exception as error:
        raise StorageError(f"Could not fetch {prefix}/: {error}") from error
    pulled = 0
    for key, size in objects:
        target = directory / decode_key_part(key[len(prefix) + 1:])
        if target.is_file() and target.stat().st_size == size:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            client().download_file(get_settings().storage_bucket, key, str(target))
        except OSError as error:
            if error.errno not in _DISK_REFUSED:
                raise StorageError(f"Could not fetch {key}: {error}") from error
            LOGGER.warning("storage.pull_skipped key=%s error=%s", key, error)
            continue
        except Exception as error:
            raise StorageError(f"Could not fetch {key}: {error}") from error
        pulled += 1
    return pulled
