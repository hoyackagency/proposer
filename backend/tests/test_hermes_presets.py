"""hermes/presets.py: declared model presets and the pure resolver. No gateway, no ~/.hermes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = next(p for p in Path(__file__).resolve().parents if (p / "hermes" / "profiles.yaml").exists())
sys.path.insert(0, str(REPO))

from hermes import harness, presets as presets_mod  # noqa: E402

FIELDS = presets_mod.FIELDS


@pytest.fixture(scope="module")
def decl():
    return harness.load(REPO / "hermes" / "profiles.yaml", apply_overrides=False)


@pytest.fixture(scope="module")
def presets():
    return presets_mod.load_presets(REPO)


def declared(decl):
    return {n: {f: getattr(p, f) for f in FIELDS} for n, p in decl.profiles.items()}


def test_standard_resolves_to_declaration(decl, presets):
    assert presets_mod.resolve(presets["standard"], decl) == declared(decl)


def test_low_cost_changes_exactly_the_twelve_astra_profiles(decl, presets):
    base = declared(decl)
    got = presets_mod.resolve(presets["low-cost"], decl)
    assert set(got) == set(base)
    changed = {n for n in got if got[n] != base[n]}
    astra = {n for n, f in base.items() if f["model"] == "gpt-6-astra"}
    assert changed == astra and len(changed) == 12
    assert sum(1 for n in changed if n.startswith("adversary-") and n.endswith("-astra")) == 4
    for n in changed:
        assert got[n]["model"] == "gpt-6-luna" and got[n]["reasoning_effort"] == "high"
        assert got[n]["provider"] == base[n]["provider"] and got[n]["base_url"] == base[n]["base_url"]


def test_active_exact_custom_and_closest(decl, presets):
    assert presets_mod.active(decl, presets_mod.resolve(presets["standard"], decl), presets) == ("standard", "standard")
    assert presets_mod.active(decl, presets_mod.resolve(presets["low-cost"], decl), presets) == ("low-cost", "low-cost")
    custom = presets_mod.resolve(presets["standard"], decl)
    custom["cover-judge"] = {**custom["cover-judge"], "model": "something-else"}
    assert presets_mod.active(decl, custom, presets) == (None, "standard")


def test_unknown_rule_field_rejected(tmp_path):
    (tmp_path / "hermes").mkdir()
    (tmp_path / "hermes" / "presets.yaml").write_text(yaml.safe_dump(
        {"presets": {"standard": {"label": "S", "rules": [{"match": {"colour": "x"}, "set": {"model": "m"}}]}}}))
    with pytest.raises(ValueError, match="colour"):
        presets_mod.load_presets(tmp_path)


def test_presets_module_imports_with_stdlib_only(tmp_path):
    """Only hermes/ and a folder holding just the yaml package: no backend package, no site-packages."""
    yaml_only = tmp_path / "yaml-only"
    yaml_only.mkdir()
    (yaml_only / "yaml").symlink_to(Path(yaml.__file__).resolve().parent, target_is_directory=True)
    script = ("import sys\n"
              f"sys.path[:0] = [{str(REPO / 'hermes')!r}, {str(yaml_only)!r}]\n"
              "import presets\n"
              "assert callable(presets.load_presets) and callable(presets.resolve) and callable(presets.active)\n"
              "for name in ('app', 'sqlmodel', 'fastapi', 'pydantic'):\n"
              "    assert name not in sys.modules, name\n"
              "print('ok')\n")
    done = subprocess.run([sys.executable, "-I", "-S", "-c", script], capture_output=True, text=True,
                          env={"PATH": os.environ.get("PATH", "")}, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"
