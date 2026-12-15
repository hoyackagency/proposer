"""Where the upstream comes from: OLLAMA_MQ_UPSTREAM_FILE, then OLLAMA_MQ_UPSTREAM, then classes.yaml."""

from __future__ import annotations

import pytest

from ollama_mq import config

DATA = {"upstream": "http://yaml:11434", "classes": {"normal": {"rank": 1, "max_wait_seconds": 60}}}


def test_classes_yaml_upstream_is_the_default():
    assert config.from_dict(DATA, {}).upstream == "http://yaml:11434"


def test_the_environment_overrides_classes_yaml():
    assert config.from_dict(DATA, {"OLLAMA_MQ_UPSTREAM": "http://env:11434/"}).upstream == "http://env:11434"


def test_a_nonempty_file_wins_and_is_stripped(tmp_path):
    f = tmp_path / "ollama_upstream"
    f.write_text("  http://file:11434/\n")
    env = {"OLLAMA_MQ_UPSTREAM_FILE": str(f), "OLLAMA_MQ_UPSTREAM": "http://env:11434"}
    assert config.from_dict(DATA, env).upstream == "http://file:11434"


@pytest.mark.parametrize("content", [None, "", " \n"])
def test_a_missing_or_empty_file_falls_back(tmp_path, content):
    f = tmp_path / "ollama_upstream"
    if content is not None:
        f.write_text(content)
    env = {"OLLAMA_MQ_UPSTREAM_FILE": str(f), "OLLAMA_MQ_UPSTREAM": "http://env:11434"}
    assert config.from_dict(DATA, env).upstream == "http://env:11434"
    assert config.from_dict(DATA, {"OLLAMA_MQ_UPSTREAM_FILE": str(f)}).upstream == "http://yaml:11434"


def test_no_upstream_anywhere_is_an_error():
    with pytest.raises(ValueError):
        config.from_dict({"classes": DATA["classes"]}, {})
