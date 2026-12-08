"""A LiveSecret with no Settings field reads its plain variable when no file is mounted (Railway delivers variables)."""
from app.core.live_secrets import LiveSecret


def test_unmounted_fieldless_secret_reads_the_plain_variable(monkeypatch):
    monkeypatch.delenv("PROPOSER_STATUS_KEY_FILE", raising=False)
    monkeypatch.setenv("PROPOSER_STATUS_KEY", "k" * 32)
    assert LiveSecret("proposer_status_key").value() == "k" * 32


def test_unmounted_fieldless_secret_without_variable_is_none(monkeypatch):
    monkeypatch.delenv("PROPOSER_STATUS_KEY_FILE", raising=False)
    monkeypatch.delenv("PROPOSER_STATUS_KEY", raising=False)
    assert LiveSecret("proposer_status_key").value() is None
