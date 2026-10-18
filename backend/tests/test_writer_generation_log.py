"""The writer's JSONL event log rotates by size instead of growing without bound (roadmap quick win 5)."""

import json
import logging.handlers

import pytest

from app.services import proposal_writer_service as writer


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "proposal_writer.jsonl"
    monkeypatch.setattr(writer, "GENERATION_LOG_PATH", path)
    yield path
    writer._generation_log_handler().close()


def test_each_event_is_one_canonical_json_line(log_path):
    writer._log_generation_event("unit_test", foo="bar", n=1, flag=True, none=None)
    writer._log_generation_event("unit_test_two", percent="100% of %s")
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert first["event"] == "unit_test" and first["foo"] == "bar" and first["n"] == 1
    assert first["flag"] is True and first["none"] is None and "timestamp" in first
    assert second["event"] == "unit_test_two" and second["percent"] == "100% of %s"
    # Byte-identical to the format before rotation: json.dumps(record, sort_keys=True) + "\n" per event.
    expected = b"".join(json.dumps(json.loads(line), sort_keys=True).encode("utf-8") + b"\n" for line in lines)
    assert log_path.read_bytes() == expected


def test_log_handler_rotates_at_20_mb_and_keeps_five_backups(log_path):
    writer._log_generation_event("unit_test")
    handler = writer._generation_log_handler()
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    assert handler.maxBytes == 20 * 1024 * 1024
    assert handler.backupCount == 5
    assert handler.encoding == "utf-8"
    assert writer._generation_log_handler() is handler  # configured once, not per event


def test_rotation_produces_numbered_backups_and_drops_the_oldest(log_path, monkeypatch):
    monkeypatch.setattr(writer, "GENERATION_LOG_MAX_BYTES", 300)
    for index in range(40):
        writer._log_generation_event("unit_test", index=index, padding="x" * 60)
    names = {path.name for path in log_path.parent.iterdir()}
    allowed = {"proposal_writer.jsonl", *(f"proposal_writer.jsonl.{n}" for n in range(1, 6))}
    assert "proposal_writer.jsonl.1" in names and "proposal_writer.jsonl.5" in names
    assert names <= allowed
    assert all(json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines())


def test_the_handler_follows_a_repointed_log_path(log_path, tmp_path, monkeypatch):
    # validate_automatic_review_acme.py patches GENERATION_LOG_PATH to a temporary file for its run.
    writer._log_generation_event("before")
    elsewhere = tmp_path / "elsewhere.jsonl"
    monkeypatch.setattr(writer, "GENERATION_LOG_PATH", elsewhere)
    writer._log_generation_event("after")
    assert [json.loads(line)["event"] for line in log_path.read_text().splitlines()] == ["before"]
    assert [json.loads(line)["event"] for line in elsewhere.read_text().splitlines()] == ["after"]
