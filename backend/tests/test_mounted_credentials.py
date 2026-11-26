import pytest

from app.core.config import get_settings


def test_mounted_database_url_wins_and_empty_mount_fails(monkeypatch, tmp_path):
    path = tmp_path / "database_url"
    path.write_text("sqlite:///mounted.db\n")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///fallback.db")
    monkeypatch.setenv("DATABASE_URL_FILE", str(path))
    get_settings.cache_clear()
    try:
        assert get_settings().database_url == "sqlite:///mounted.db"
        path.write_text("")
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="DATABASE_URL_FILE is empty"):
            get_settings()
    finally:
        get_settings.cache_clear()
