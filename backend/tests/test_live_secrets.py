"""LiveSecret: the Fireflies and Comfy key files are re-read when they change (plan 8a, Task 1).

Only synthetic values are used. The start-time check stays in app.core.config.get_settings().
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from app.core.config import get_settings
from app.core.live_secrets import LiveSecret


def _mount(monkeypatch, tmp_path, text: str, variable: str = "FIREFLIES_API_KEY_FILE", name: str = "k") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv(variable, str(path))
    return path


def _bump_mtime(path: Path) -> None:
    t = path.stat().st_mtime_ns
    os.utime(path, ns=(t, t + 1_000_000))


def test_a_changed_file_is_read_on_next_use(monkeypatch, tmp_path) -> None:
    path = _mount(monkeypatch, tmp_path, "one\n")
    secret = LiveSecret("fireflies_api_key")
    assert secret.value() == "one"

    path.write_text("two", encoding="utf-8")
    _bump_mtime(path)
    assert secret.value() == "two"
    assert secret.snapshot().file == "set"


def test_an_unchanged_file_is_not_read_again(monkeypatch, tmp_path) -> None:
    _mount(monkeypatch, tmp_path, "steady")
    secret = LiveSecret("fireflies_api_key")
    reads = []
    real_read_text = Path.read_text

    def counting_read_text(self, *args, **kwargs):
        reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    assert [secret.value() for _ in range(3)] == ["steady"] * 3
    assert len(reads) == 1


def test_an_atomic_replace_with_the_same_size_is_seen(monkeypatch, tmp_path) -> None:
    path = _mount(monkeypatch, tmp_path, "aaaa")
    secret = LiveSecret("fireflies_api_key")
    assert secret.value() == "aaaa"
    old = path.stat()

    sibling = tmp_path / "k.new"
    sibling.write_text("bbbb", encoding="utf-8")
    os.replace(sibling, path)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    new = path.stat()
    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)
    assert new.st_ino != old.st_ino

    assert secret.value() == "bbbb"


def test_an_emptied_file_keeps_the_last_good_value(monkeypatch, tmp_path, caplog) -> None:
    path = _mount(monkeypatch, tmp_path, "good")
    secret = LiveSecret("fireflies_api_key")
    assert secret.value() == "good"

    path.write_text("", encoding="utf-8")
    _bump_mtime(path)
    with caplog.at_level(logging.WARNING, logger="app.core.live_secrets"):
        assert secret.value() == "good"
        assert secret.value() == "good"
        snapshot = secret.snapshot()

    assert snapshot.file == "empty"
    assert snapshot.file_value is None
    assert snapshot.loaded_value == "good"
    assert snapshot.file_modified_at is not None
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "FIREFLIES_API_KEY_FILE" in warnings[0].getMessage()
    assert "good" not in caplog.text


def test_a_removed_or_unreadable_file_keeps_the_last_good_value(monkeypatch, tmp_path) -> None:
    path = _mount(monkeypatch, tmp_path, "good")
    secret = LiveSecret("fireflies_api_key")
    assert secret.value() == "good"

    path.unlink()
    assert secret.value() == "good"
    assert (secret.snapshot().file, secret.snapshot().file_modified_at) == ("missing", None)

    path.write_bytes(b"\xff\xfe\xfa")
    assert secret.value() == "good"
    assert secret.snapshot().file == "unreadable"
    assert secret.snapshot().file_value is None


def test_unmounted_falls_back_to_settings(monkeypatch) -> None:
    monkeypatch.delenv("FIREFLIES_API_KEY_FILE", raising=False)
    monkeypatch.setattr(get_settings(), "fireflies_api_key", "from-settings")
    secret = LiveSecret("fireflies_api_key")
    assert secret.value() == "from-settings"
    snapshot = secret.snapshot()
    assert (snapshot.file, snapshot.file_modified_at, snapshot.file_value) == ("not_mounted", None, None)
    assert snapshot.loaded_value == "from-settings"


def test_fireflies_and_comfy_read_through_the_accessor(monkeypatch, tmp_path) -> None:
    from app.services import fireflies_service
    from app.services.visuals import worker

    fireflies = _mount(monkeypatch, tmp_path, "old-fireflies", "FIREFLIES_API_KEY_FILE", "fireflies")
    comfy = _mount(monkeypatch, tmp_path, "old-comfy", "COMFY_CLOUD_API_KEY_FILE", "comfy")
    assert fireflies_service._api_key() == "old-fireflies"
    assert worker._comfy()._key == "old-comfy"

    fireflies.write_text("new-fireflies", encoding="utf-8")
    comfy.write_text("new-comfy", encoding="utf-8")
    _bump_mtime(fireflies)
    _bump_mtime(comfy)
    assert fireflies_service._api_key() == "new-fireflies"
    assert worker._comfy()._key == "new-comfy"
