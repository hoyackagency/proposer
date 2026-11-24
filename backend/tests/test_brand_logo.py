"""Brand colours and the logo upload (Unified Settings step 6, Task 6).

The palette's navy, blue and orange follow the export identity's primary, accent and highlight; every other token is
the base palette, and the seed's colours are the base ones, so the goldens do not move. PUT /settings/identity/logo
stores an owner's PNG or SVG logo under the organization's id and records it as one identity version. The cover prints
the uploaded logo (light on the page, dark on the navy band); Word leaves an SVG out without failing.
"""

import logging
import shutil
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from sqlmodel import Session, select

import app.core.db as db
import app.services.document_service as docs
from app.core.config import get_settings
from app.models import AgentRun, Client, SettingsEvent
from app.services import design_tokens as dt
from app.services import docx_theme
from app.services.identity import ExportIdentity, identity_scope, logo_paths, seed_identity_scope
from app.services.settings_store import get_org_settings, store_logo, write_group
from tests.identity_fixtures import other_identity
from tests.settings_fixtures import (  # noqa: F401
    ACME, CLIENT_ORG, OLIVE, http, key, owner_client, person, seed_hoyack_settings, signed_in,
)
from tests.test_charts_binding import fake_render  # noqa: F401
from tests.test_engagement_binding import standard_bound  # noqa: F401
from tests.visual_fixtures import gradient_png, visual_db  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SVG = b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'
URL = "/api/v1/settings/identity/logo"


def _version(client) -> int:
    return client.get("/api/v1/settings").json()["version"]


def _put(client, *, variant="light", name="logo.png", content=PNG, version=None):
    if_match = {"If-Match": str(_version(client) if version is None else version)}
    return client.put(URL, data={"variant": variant}, files={"logo": (name, content)}, headers=if_match)


@pytest.fixture
def assets_dir(tmp_path, monkeypatch) -> Path:
    directory = tmp_path / "client-assets"
    monkeypatch.setattr(get_settings(), "client_assets_dir", str(directory))
    return directory


# --- the palette ---------------------------------------------------------------------------------------------------


def test_seeded_palette_matches_the_base_tokens():
    assert dict(dt.COLORS) == dt.BASE_COLORS
    assert dt.chart_blue_tint() == dt.CHART_BLUE_TINT and dt.blue_ramp() == dt.BLUE_RAMP
    assert docx_theme.number_color() == docx_theme.NUMBER_COLOR


def test_the_palette_follows_the_bound_identity_and_leaves_the_rest():
    other = other_identity().colors
    with identity_scope(ExportIdentity(other_identity(), ACME)):
        assert (dt.COLORS["navy"], dt.COLORS["blue"], dt.COLORS["orange"]) == (other.primary, other.accent, other.highlight)
        assert {name: dt.COLORS[name] for name in dt.BASE_COLORS if name not in ("navy", "blue", "orange")} == {
            name: value for name, value in dt.BASE_COLORS.items() if name not in ("navy", "blue", "orange")}
        assert dt.chart_blue_tint() == dt.tint(other.accent, 0.6)
        assert dt.blue_ramp()[3:] == (other.accent, other.primary)
        assert f"border-left: 3pt solid {other.highlight}" in dt.layout_css()
        assert f"border-bottom: 0.75pt solid {other.primary}" in dt.preview_css()
    assert dict(dt.COLORS) == dt.BASE_COLORS  # restored on exit


def _move_to(s, proposal, organization_id) -> None:
    seed_hoyack_settings(s)
    client = s.get(Client, proposal.client_id)
    client.organization_id = organization_id
    proposal.organization_id = organization_id
    s.add(client); s.add(proposal); s.commit(); s.refresh(proposal)


def _as_other(s, proposal) -> None:
    _move_to(s, proposal, ACME)
    seed_hoyack_settings(s, ACME)
    write_group(s, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)


def _print_html(s, proposal, monkeypatch, request) -> str:
    # Snap Chromium cannot see pytest's private /tmp, so the PDF renders under tests/ and is removed afterwards.
    directory = Path(tempfile.mkdtemp(prefix="pdf-out-", dir=Path(__file__).resolve().parent))
    request.addfinalizer(lambda: shutil.rmtree(directory, ignore_errors=True))
    monkeypatch.setattr(docs, "get_settings", lambda: SimpleNamespace(generated_documents_dir=str(directory)))
    captured: list[str] = []
    docs.generate_pdf(s, proposal.id, force=True, persist=False, capture_print=captured.append)
    return captured[-1]


def _docx(s, proposal, directory: Path) -> Path:
    record = docs.generate_docx(s, proposal.id, output_dir=directory, persist=False, force=True)
    return next(directory.rglob(record.filename))


def _markdown(s, proposal, directory: Path) -> str:
    record = docs.generate_markdown(s, proposal.id, output_dir=directory, persist=False, force=True)
    return next(directory.rglob(record.filename)).read_text(encoding="utf-8")


def _band(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        return archive.read("word/document.xml").decode().split("</w:tbl>", 1)[0]


def _band_images(path: Path) -> list[bytes]:
    """The bytes of every picture the cover band embeds."""
    import re

    with zipfile.ZipFile(path) as archive:
        band = _band(path)
        rels = archive.read("word/_rels/document.xml.rels").decode()
        targets = dict(re.findall(r'Id="([^"]+)"[^>]*Target="([^"]+)"', rels))
        return [archive.read("word/" + targets[rid]) for rid in re.findall(r'r:embed="([^"]+)"', band)]


def test_bound_colours_reach_the_print_css_and_the_docx(fake_render, standard_bound, monkeypatch, request):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    colors = other_identity().colors
    print_html = _print_html(s, proposal, monkeypatch, request)
    assert colors.accent in print_html and colors.highlight in print_html and colors.primary in print_html
    assert f"border-left: 3pt solid {colors.highlight}" in print_html  # the pull line's rule (layout_css)
    for base in (dt.BASE_COLORS["navy"], dt.BASE_COLORS["blue"], dt.BASE_COLORS["orange"]):
        assert base not in print_html
    styles = Document(str(_docx(s, proposal, tmp_path / "docx"))).styles
    assert str(styles["Heading 1"].font.color.rgb) == colors.accent.lstrip("#")
    assert str(styles["Heading 2"].font.color.rgb) == colors.primary.lstrip("#")
    with identity_scope(ExportIdentity(other_identity(), ACME)):
        assert dt.chart_theme()["series"][0] == colors.accent
        assert docx_theme.number_color() == dt.tint(colors.accent, dt.NUMBER_ALPHA).lstrip("#")


# --- logo paths ----------------------------------------------------------------------------------------------------


def test_logo_paths_of_the_seed_are_the_bundled_files(tmp_path, monkeypatch):
    light = tmp_path / "logo-light.png"
    light.write_bytes(PNG)
    monkeypatch.setattr(docs, "LOGO_PATH", light)
    assert logo_paths(seed_identity_scope()) == (light, None)
    (tmp_path / "logo-dark.png").write_bytes(PNG)
    assert logo_paths(seed_identity_scope()) == (light, tmp_path / "logo-dark.png")
    assert logo_paths(ExportIdentity(other_identity(), ACME)) == (None, None)  # Hoyack's files are Hoyack's alone


def test_logo_paths_prefer_an_uploaded_file(assets_dir):
    ident = ExportIdentity(other_identity().model_copy(update={"logo_dark": f"branding/{ACME}/logo-dark.svg"}), ACME)
    assert logo_paths(ident) == (None, assets_dir / "branding" / str(ACME) / "logo-dark.svg")
    escaping = ExportIdentity(other_identity().model_copy(update={"logo_light": "../../etc/passwd"}), ACME)
    assert logo_paths(escaping) == (None, None)


# --- the upload ----------------------------------------------------------------------------------------------------


def test_logo_upload_stores_under_the_organization_and_bumps_the_version(owner_client, assets_dir):
    before = _version(owner_client)
    saved = _put(owner_client)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["version"] == before + 1 and saved.headers["ETag"] == f'"{before + 1}"'
    assert body["settings"]["identity"]["logo_light"] == f"branding/{ACME}/logo-light.png"
    assert (assets_dir / "branding" / str(ACME) / "logo-light.png").read_bytes() == PNG
    with Session(db.engine) as session:
        identity_events = session.exec(select(SettingsEvent).where(SettingsEvent.organization_id == ACME,
                                                                   SettingsEvent.settings_group == "identity")).all()
    assert len(identity_events) == 1
    assert identity_events[0].changes == [{"field": "identity.logo_light", "old": None,
                                           "new": f"branding/{ACME}/logo-light.png"}]


def test_a_logo_uploaded_again_is_a_new_version(owner_client, assets_dir):
    first = _put(owner_client).json()["version"]
    again = _put(owner_client, content=PNG + b"\x01")
    assert again.status_code == 200 and again.json()["version"] == first + 1
    assert (assets_dir / "branding" / str(ACME) / "logo-light.png").read_bytes() == PNG + b"\x01"


def test_a_variant_with_the_other_suffix_replaces_the_old_file(owner_client, assets_dir, monkeypatch):
    discarded: list[Path] = []
    monkeypatch.setattr("app.services.file_store.discard", lambda path: discarded.append(Path(path)))
    assert _put(owner_client, variant="dark").status_code == 200
    saved = _put(owner_client, variant="dark", name="logo.svg", content=SVG)
    assert saved.status_code == 200
    assert saved.json()["settings"]["identity"]["logo_dark"] == f"branding/{ACME}/logo-dark.svg"
    folder = assets_dir / "branding" / str(ACME)
    assert not (folder / "logo-dark.png").exists() and (folder / "logo-dark.svg").read_bytes() == SVG
    assert discarded == [folder / "logo-dark.png"]


def test_sign_in_off_stores_under_default(http, assets_dir):
    saved = _put(http)
    assert saved.status_code == 200 and saved.json()["settings"]["identity"]["logo_light"] == "branding/default/logo-light.png"
    assert (assets_dir / "branding" / "default" / "logo-light.png").exists()


def test_logo_upload_refuses_other_types_and_large_files(owner_client, assets_dir):
    version = _version(owner_client)
    for name, content, detail in (
        ("logo.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 16, "The logo must be a PNG or SVG file."),
        ("logo.png", b"\xff\xd8\xff\xe0" + b"\x00" * 16, "The logo must be a PNG or SVG file."),  # a JPEG named .png
        ("logo.svg", PNG, "The logo must be a PNG or SVG file."),
        ("logo.svg", b"<html><body/></html>", "The logo must be a PNG or SVG file."),
        ("logo", PNG, "The logo must be a PNG or SVG file."),
        ("logo.png", PNG + b"\x00" * (2_500_000 - len(PNG)), "The logo must be smaller than 2.5 MB."),
    ):
        refused = _put(owner_client, name=name, content=content, version=version)
        assert refused.status_code == 400 and refused.json()["detail"] == detail, (name, refused.text)
    assert _version(owner_client) == version and not assets_dir.exists()


@pytest.mark.parametrize("svg", [
    "<svg><script>alert(1)</script></svg>",
    "<svg><SCRIPT/></svg>",
    '<svg onload="alert(1)"/>',
    '<svg><rect onclick = "x()"/></svg>',
    '<svg><a href="javascript:alert(1)"><text>x</text></a></svg>',
    '<svg><image href="https://x.example/a.png"/></svg>',
    "<svg><image xlink:href='http://x.example/a.png'/></svg>",
    "<svg><use href=//x.example/a.svg#b /></svg>",
    '<svg><style>@import url("https://x.example/a.css");</style></svg>',
    '<svg><rect style="fill: url(https://x.example/a)"/></svg>',
    '<!DOCTYPE svg [<!ENTITY x SYSTEM "file:///etc/passwd">]><svg>&x;</svg>',
])
def test_logo_upload_refuses_an_svg_with_a_script(owner_client, assets_dir, svg):
    refused = _put(owner_client, name="logo.svg", content=svg.encode())
    assert refused.status_code == 400 and refused.json()["detail"] == "The SVG logo may not contain scripts or external references."


def test_an_svg_with_internal_references_is_accepted(owner_client, assets_dir):
    svg = ('<?xml version="1.0" encoding="UTF-8"?>\n<!-- logo -->\n<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" '
           '"http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n<svg xmlns="http://www.w3.org/2000/svg" '
           'xmlns:xlink="http://www.w3.org/1999/xlink"><defs><linearGradient id="g"/></defs>'
           '<rect fill="url(#g)"/><use xlink:href="#g"/><image href="data:image/png;base64,AAAA"/></svg>')
    assert _put(owner_client, name="Logo.SVG", content=svg.encode()).status_code == 200


def test_logo_upload_is_owner_only_and_checks_the_version(signed_in, owner_client, assets_dir):
    version = _version(owner_client)
    assert _put(signed_in(person("member")), version=version).status_code == 403
    assert _put(signed_in(key("owner")), version=version).status_code == 403
    missing = owner_client.put(URL, data={"variant": "light"}, files={"logo": ("logo.png", PNG)})
    assert missing.status_code == 428 and missing.json()["code"] == "if_match_required"
    invalid = owner_client.put(URL, data={"variant": "light"}, files={"logo": ("logo.png", PNG)}, headers={"If-Match": "x"})
    assert invalid.status_code == 400 and invalid.json()["code"] == "if_match_invalid"
    assert _put(owner_client, version=version).status_code == 200
    stale = _put(owner_client, variant="dark", version=version)
    assert stale.status_code == 409 and stale.json()["code"] == "settings_version_conflict"
    assert stale.json()["current"]["version"] == version + 1
    assert not (assets_dir / "branding" / str(ACME) / "logo-dark.png").exists()


def test_a_bucket_failure_is_502_and_keeps_the_previous_logo(owner_client, assets_dir, monkeypatch):
    from app.services import file_store

    assert _put(owner_client).status_code == 200
    version = _version(owner_client)

    def refuse(path):
        raise file_store.StorageError("bucket down")

    monkeypatch.setattr(file_store, "publish", refuse)
    failed = _put(owner_client, content=PNG + b"\x02")
    assert failed.status_code == 502 and failed.json()["detail"] == "The logo could not be stored; try again."
    assert _version(owner_client) == version
    assert (assets_dir / "branding" / str(ACME) / "logo-light.png").read_bytes() == PNG
    failed_new = _put(owner_client, variant="dark")
    assert failed_new.status_code == 502 and not (assets_dir / "branding" / str(ACME) / "logo-dark.png").exists()


def test_the_logo_route_is_in_the_openapi_document():
    from app.main import app

    operation = app.openapi()["paths"][URL]["put"]
    assert operation["operationId"] == "upload_identity_logo_api_v1_settings_identity_logo_put"


# --- the cover -----------------------------------------------------------------------------------------------------


def _upload(s, variant: str, content: bytes, suffix: str) -> None:
    from app.services.settings_store import current_version

    store_logo(s, organization_id=ACME, variant=variant, content=content, suffix=suffix, actor=OLIVE,
               expected_version=current_version(s, ACME))


def test_uploaded_dark_logo_goes_on_the_cover_band(fake_render, standard_bound, monkeypatch, request):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    light, dark = gradient_png(300, 90), gradient_png(260, 80)
    _upload(s, "light", light, ".png")
    _upload(s, "dark", dark, ".png")
    assert get_org_settings(s, ACME).identity.logo_dark == f"branding/{ACME}/logo-dark.png"
    markdown = _markdown(s, proposal, tmp_path / "md")
    assert f'alt="{other_identity().legal_name}"' in markdown and "logo-light.png" in markdown
    assert 'alt="Hoyack"' not in markdown
    assert _band_images(_docx(s, proposal, tmp_path / "docx")) == [dark]
    print_html = _print_html(s, proposal, monkeypatch, request)
    import base64

    assert f'<img class="logo" src="data:image/png;base64,{base64.b64encode(dark).decode()}"' in print_html


def test_docx_export_omits_an_svg_logo(fake_render, standard_bound, monkeypatch, request, caplog):
    s, proposal, tmp_path = standard_bound
    _as_other(s, proposal)
    _upload(s, "light", SVG, ".svg")
    _upload(s, "dark", SVG, ".svg")
    with caplog.at_level(logging.WARNING, logger="app.document_service"):
        path = _docx(s, proposal, tmp_path / "docx")
    assert "<w:drawing" not in _band(path)
    assert any("logo-dark.svg" in record.getMessage() for record in caplog.records)
    assert "logo-light.svg" in _markdown(s, proposal, tmp_path / "md")
    assert '<img class="logo" src="data:image/svg+xml;base64,' in _print_html(s, proposal, monkeypatch, request)


def test_a_client_organization_prints_no_logo_even_with_the_bundled_files(fake_render, standard_bound, monkeypatch, request):
    s, proposal, tmp_path = standard_bound
    _move_to(s, proposal, CLIENT_ORG)
    docs.LOGO_PATH.with_name("logo-dark.png").write_bytes(docs.LOGO_PATH.read_bytes())
    assert "<w:drawing" not in _band(_docx(s, proposal, tmp_path / "docx"))
    assert "<img" not in _markdown(s, proposal, tmp_path / "md").split("# ", 1)[0]


def test_the_seed_cover_keeps_the_bundled_logo(fake_render, standard_bound):
    s, proposal, tmp_path = standard_bound
    run = s.exec(select(AgentRun).where(AgentRun.proposal_id == proposal.id)).first()
    assert run is not None
    assert 'alt="Hoyack" width="520"' in _markdown(s, proposal, tmp_path / "md")
