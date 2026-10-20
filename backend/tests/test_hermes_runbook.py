"""hermes/README.md is the committed Hermes runbook; it must name every declared profile and every bootstrap flag."""
import re
import sys
from pathlib import Path

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))
from hermes import harness  # noqa: E402

HERMES_DIR = REPO / "hermes"


def _runbook() -> str:
    return (HERMES_DIR / "README.md").read_text()


def test_runbook_mentions_every_profile():
    """Specialists and the art profile by name; the 16 reviewers by the one pattern row that spans exactly them."""
    runbook = _runbook()
    names = harness.load().profiles
    reviewers = {n for n in names if n.startswith("adversary-")}
    spanned = {f"adversary-{lens}-{model}" for lens in ("ceo", "cfo", "coo", "cto")
               for model in ("sol", "astra", "deepseek", "grok")}
    assert reviewers == spanned and "adversary-{ceo,cfo,coo,cto}-{sol,astra,deepseek,grok}" in runbook
    missing = sorted(n for n in names if n not in reviewers and f"`{n}`" not in runbook)
    assert not missing, f"hermes/README.md does not mention: {missing}"


def test_runbook_mentions_every_bootstrap_flag():
    source = (HERMES_DIR / "bootstrap.py").read_text()
    flags = {m.group(1) for line in source.splitlines() if "SUPPRESS" not in line
             for m in re.finditer(r'add_argument\("(--[a-z-]+)"', line)}
    assert {"--check", "--apply", "--hermes-root", "--only", "--no-systemd"} <= flags
    missing = sorted(flag for flag in flags if f"`{flag}" not in _runbook())
    assert not missing, f"hermes/README.md does not mention: {missing}"
