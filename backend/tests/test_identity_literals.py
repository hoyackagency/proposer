"""The build fails on an organization identity literal outside the seed."""

from pathlib import Path

APP_ROOT = Path(__file__).parents[1]  # backend/

FORBIDDEN = (
    "Hoyack, LLC",
    "CEO, Hoyack LLC",
    "118 Broadway",
    "Suite 221",
    "San Antonio, Texas 78205",
    "www.hoyack.com",
    "hoyack.com",
    "calendly.com/hoyack",
    "639-8324",
    "967-3270",
    "Brandon Cross",
)
SEED = Path("app/services/org_settings_seed.py")


def test_no_identity_literal_outside_the_seed():
    hits = [
        f"{path}:{n}: {needle}"
        for path in sorted((APP_ROOT / "app").rglob("*.py"))
        if path != APP_ROOT / SEED
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for needle in FORBIDDEN
        if needle in line
    ]
    assert hits == [], "Identity literals belong in app/services/org_settings_seed.py:\n" + "\n".join(hits)


def test_the_seed_still_holds_every_literal():
    text = (APP_ROOT / SEED).read_text(encoding="utf-8")
    assert all(needle in text for needle in FORBIDDEN if needle != "hoyack.com")
