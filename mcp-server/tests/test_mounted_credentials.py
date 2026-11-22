import pytest

from proposer_mcp.config import get_api_key, get_token


@pytest.mark.parametrize(("name", "reader"), [
    ("PROPOSER_API_KEY", get_api_key),
    ("PROPOSER_MCP_TOKEN", get_token),
])
def test_file_precedence_and_failure(monkeypatch, tmp_path, name, reader):
    path = tmp_path / "credential"
    path.write_text("x" * 32 + "\n")
    monkeypatch.setenv(name, "fallback")
    monkeypatch.setenv(name + "_FILE", str(path))
    assert reader() == "x" * 32
    path.unlink()
    with pytest.raises(RuntimeError, match=name + "_FILE is unreadable"):
        reader()
