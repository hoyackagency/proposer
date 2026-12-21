"""The bucket behind the files on disk (NRST-33, app/services/file_store.py), against an in-memory S3."""

import io
import re
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.models import Client, GeneratedDocument, Proposal
from app.services import document_storage, file_store, msa_template_service
from app.services.visuals import storage as visual_storage


# The object-name characters Supabase Storage accepts (measured against the live project 2026-11-20): anything else,
# such as an en or em dash, square brackets, ~, % or a non-ASCII letter, is a 400.
SUPABASE_KEY = re.compile(r"[A-Za-z0-9/ &$@=;:+,?!*'()_.\-]+")


class Bucket:
    """The five S3 calls file_store makes, over a dict, refusing the keys Supabase Storage refuses."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.down = False
        self.downloads = 0

    def _check(self, bucket: str, key: str | None = None) -> None:
        assert bucket == "proposer-test"
        if self.down:
            raise ClientError({"Error": {"Code": "503", "Message": "Slow Down"}}, "Any")
        if key is not None and not SUPABASE_KEY.fullmatch(key):
            raise ClientError({"Error": {"Code": "400", "Message": "Bad Request"}}, "Any")

    def _missing(self, operation: str) -> ClientError:
        return ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, operation)

    def head_bucket(self, Bucket):
        self._check(Bucket)

    def upload_file(self, filename, bucket, key):
        self._check(bucket, key)
        with open(filename, "rb") as file:
            self.objects[key] = file.read()

    def download_file(self, bucket, key, filename):
        self._check(bucket, key)
        if key not in self.objects:
            raise self._missing("HeadObject")
        self.downloads += 1
        with open(filename, "wb") as file:
            file.write(self.objects[key])

    def head_object(self, Bucket, Key):
        self._check(Bucket, Key)
        if Key not in self.objects:
            raise self._missing("HeadObject")

    def delete_object(self, Bucket, Key):
        self._check(Bucket, Key)
        self.objects.pop(Key, None)

    def list_objects_v2(self, Bucket, Prefix, **_):
        self._check(Bucket)
        return {"Contents": [{"Key": key, "Size": len(self.objects[key])}
                             for key in sorted(self.objects) if key.startswith(Prefix)]}


@pytest.fixture
def dirs(monkeypatch, tmp_path):
    """The three directories under tmp_path."""
    settings = get_settings()
    monkeypatch.setattr(settings, "generated_documents_dir", str(tmp_path / "generated"))
    monkeypatch.setattr(settings, "client_assets_dir", str(tmp_path / "assets"))
    monkeypatch.setattr(msa_template_service, "DOCS_DIR", tmp_path / "docs")
    file_store._msa_dir.cache_clear()
    for name in ("generated", "assets", "docs"):
        (tmp_path / name).mkdir(exist_ok=True)
    yield tmp_path
    file_store._msa_dir.cache_clear()


@pytest.fixture
def bucket(monkeypatch, dirs) -> Bucket:
    """Storage configured, with an in-memory bucket behind it."""
    settings = get_settings()
    for name, value in (("storage_bucket", "proposer-test"), ("storage_s3_endpoint", "https://s3.test"),
                        ("storage_s3_access_key_id", "id"), ("storage_s3_secret_access_key", "secret")):
        monkeypatch.setattr(settings, name, value)
    fake = Bucket()
    monkeypatch.setattr(file_store, "_client", fake)
    return fake


def test_with_no_bucket_every_call_is_a_no_op(dirs):
    path = dirs / "generated" / "a.pdf"
    path.write_bytes(b"pdf")
    file_store.check_configuration()
    file_store.publish(path)
    file_store.discard(path)
    assert file_store.materialize(path) and not file_store.stored(path)
    assert not file_store.materialize(dirs / "generated" / "absent.pdf")
    assert file_store.pull_tree(dirs / "docs") == 0


def test_keys_are_the_path_under_one_of_the_three_roots(dirs):
    assert file_store.key_of(dirs / "generated" / "a-1.0-12345678.pdf") == "documents/a-1.0-12345678.pdf"
    assert file_store.key_of(dirs / "assets" / "visuals" / "p1" / "c1.print.jpg") == "client-assets/visuals/p1/c1.print.jpg"
    assert file_store.key_of(dirs / "docs" / "MSA-2026.md") == "msa-templates/MSA-2026.md"
    assert file_store.key_of(dirs / "elsewhere" / "x") is None and file_store.key_of(dirs / "generated") is None
    assert file_store.key_of(dirs / "generated" / ".." / "elsewhere" / "x") is None


def test_keys_escape_the_characters_supabase_refuses_and_decode_back(dirs):
    # Real export names: titles keep their dashes, brackets and accents.
    names = ["acme-—-audit-—-hermes-ceo-1.0.docx", "block-1-–-scope-[draft]-1.0-ab12cd34.pdf", "café-ünïcode.md",
             "a=b 50% ~home~.pdf", "plain-1.0-12345678.pdf"]
    for name in names:
        key = file_store.key_of(dirs / "generated" / name)
        assert SUPABASE_KEY.fullmatch(key), key
        assert file_store.decode_key_part(key.removeprefix("documents/")) == name
    assert file_store.key_of(dirs / "generated" / "acme-—-x.pdf") == "documents/acme-=E2=80=94-x.pdf"
    assert file_store.key_of(dirs / "generated" / "a=b.pdf") == "documents/a=3Db.pdf"  # the escape itself is escaped
    assert file_store.key_of(dirs / "generated" / "plain-1.0-12345678.pdf") == "documents/plain-1.0-12345678.pdf"


def test_a_file_named_with_dashes_and_brackets_round_trips_through_the_bucket(bucket, dirs):
    path = dirs / "generated" / "town-&-country-—-living-[v2]-1.0-ab12cd34.pdf"
    path.write_bytes(b"pdf bytes")
    file_store.publish(path)
    assert file_store.stored(path)
    path.unlink()  # a new container
    assert file_store.materialize(path) and path.read_bytes() == b"pdf bytes"
    file_store.discard(path)
    assert bucket.objects == {}


def test_an_msa_template_with_an_en_dash_comes_back_under_its_own_name(bucket, dirs):
    template = dirs / "docs" / "MSA – Hoyack café.md"
    template.write_text("# MSA")
    file_store.publish(template)
    template.unlink()
    assert file_store.pull_tree(dirs / "docs") == 1
    assert template.read_text() == "# MSA"


def test_startup_pull_leaves_templates_already_on_disk_alone(bucket, dirs):
    """The MSA directory is mounted read-only in the container (./docs:/docs:ro) and already holds the templates: a
    pull that rewrote them crashed startup. A template whose local copy matches is not fetched again."""
    template = dirs / "docs" / "MSA - Owned Project.md"
    template.write_text("# MSA")
    file_store.publish(template)
    assert file_store.pull_tree(dirs / "docs") == 0 and bucket.downloads == 0
    template.write_text("# MSA, edited elsewhere")  # a different size: the bucket's copy wins, as before
    assert file_store.pull_tree(dirs / "docs") == 1 and template.read_text() == "# MSA"


def test_a_template_that_cannot_be_written_is_logged_and_startup_goes_on(bucket, dirs, monkeypatch, caplog):
    kept = dirs / "docs" / "MSA-2026.md"
    kept.write_text("# 2026")
    missing = dirs / "docs" / "MSA-2024.md"
    missing.write_text("# 2024")
    file_store.publish(kept)
    file_store.publish(missing)
    missing.unlink()

    def read_only(bucket_name, key, filename):
        raise OSError(30, "Read-only file system", filename)

    monkeypatch.setattr(bucket, "download_file", read_only)
    with caplog.at_level("WARNING"):
        assert file_store.pull_tree(dirs / "docs") == 0
    assert "storage.pull_skipped" in caplog.text and not missing.exists()


def test_a_file_published_here_is_fetched_by_a_disk_that_lacks_it(bucket, dirs):
    path = dirs / "generated" / "a.pdf"
    path.write_bytes(b"pdf bytes")
    file_store.publish(path)
    assert bucket.objects == {"documents/a.pdf": b"pdf bytes"} and file_store.stored(path)
    path.unlink()  # a new container
    assert file_store.materialize(path) and path.read_bytes() == b"pdf bytes"
    assert [each.name for each in path.parent.iterdir()] == ["a.pdf"]  # no temporary file left
    file_store.discard(path)
    path.unlink()
    assert bucket.objects == {} and not file_store.materialize(path) and not file_store.stored(path)


def test_a_bucket_that_fails_is_an_error_on_write_and_read_and_only_logged_on_delete(bucket, dirs):
    path = dirs / "generated" / "a.pdf"
    path.write_bytes(b"pdf")
    bucket.down = True
    with pytest.raises(file_store.StorageError):
        file_store.publish(path)
    with pytest.raises(file_store.StorageError):
        file_store.materialize(dirs / "generated" / "other.pdf")
    file_store.discard(path)
    file_store.discard_tree(dirs / "assets" / "visuals" / "p1")
    with pytest.raises(RuntimeError, match="cannot be reached"):
        file_store.check_configuration()


def test_startup_refuses_half_a_configuration(bucket, monkeypatch):
    file_store.check_configuration()
    monkeypatch.setattr(get_settings(), "storage_s3_secret_access_key", None)
    with pytest.raises(RuntimeError, match="STORAGE_S3_SECRET_ACCESS_KEY"):
        file_store.check_configuration()


def test_storage_required_without_bucket_refuses_to_start(dirs, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_required", True)
    with pytest.raises(RuntimeError, match="STORAGE_REQUIRED"):
        file_store.check_configuration()


def test_storage_required_with_bucket_starts(bucket, monkeypatch):
    monkeypatch.setattr(get_settings(), "storage_required", True)
    file_store.check_configuration()  # the fake bucket answers head_bucket


def test_storage_off_by_default_still_starts(dirs):
    assert get_settings().storage_required is False
    file_store.check_configuration()


class _Processed:
    print_jpeg, preview_jpeg = b"print", b"preview"


def test_cover_images_live_in_the_bucket_and_go_with_their_proposal(bucket, dirs):
    proposal_id, candidate_id, other = uuid4(), uuid4(), uuid4()
    names = visual_storage.write_candidate(proposal_id, candidate_id, _Processed())
    visual_storage.write_candidate(proposal_id, other, _Processed())
    prefix = f"client-assets/visuals/{proposal_id}/"
    assert sorted(bucket.objects) == sorted(f"{prefix}{each}{suffix}" for each in (candidate_id, other)
                                            for suffix in (".print.jpg", ".preview.jpg"))
    local = visual_storage.proposal_dir(proposal_id) / names["print_file"]
    local.unlink()  # a new container
    assert visual_storage.file_path(proposal_id, names["print_file"]).read_bytes() == b"print"

    visual_storage.delete_candidate_files(proposal_id, candidate_id)
    assert sorted(bucket.objects) == [f"{prefix}{other}.preview.jpg", f"{prefix}{other}.print.jpg"]
    assert not local.exists()
    visual_storage.delete_proposal_files(proposal_id)
    assert bucket.objects == {}


def test_a_document_is_downloaded_from_the_bucket_and_removed_from_it_with_its_proposal(bucket, dirs, db_session):
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.flush()
    proposal = Proposal(client_id=client.id, title="Site")
    db_session.add(proposal)
    db_session.flush()
    document = GeneratedDocument(proposal_id=proposal.id, format="docx", storage_key="site-1.0-abcdef12.docx",
                                 filename="Site.docx", version="1.0")
    db_session.add(document)
    db_session.commit()
    bucket.objects["documents/site-1.0-abcdef12.docx"] = b"docx bytes"  # written by another container

    http = TestClient(app)
    fetched = http.get(f"/api/v1/proposals/{proposal.id}/documents/{document.id}")
    assert fetched.status_code == 200 and fetched.content == b"docx bytes"
    (dirs / "generated" / "site-1.0-abcdef12.docx").unlink()

    assert document_storage.files_to_remove(db_session, document) == [dirs / "generated" / "site-1.0-abcdef12.docx"]
    assert http.delete(f"/api/v1/proposals/{proposal.id}").status_code == 200
    assert bucket.objects == {}


def test_a_document_in_neither_place_is_a_404(bucket, dirs, db_session):
    client = Client(company_name="Acme")
    db_session.add(client)
    db_session.flush()
    proposal = Proposal(client_id=client.id, title="Site")
    db_session.add(proposal)
    db_session.flush()
    document = GeneratedDocument(proposal_id=proposal.id, format="docx", storage_key="gone.docx", filename="Gone.docx",
                                 version="1.0")
    db_session.add(document)
    db_session.commit()
    assert TestClient(app).get(f"/api/v1/proposals/{proposal.id}/documents/{document.id}").status_code == 404


def _png(color: str) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 20), color).save(out, format="PNG")
    return out.getvalue()


def test_a_logo_is_stored_and_goes_with_its_client(bucket, dirs):
    from PIL import Image

    http = TestClient(app)
    client_id = http.post("/api/v1/clients", json={"company_name": "Acme"}).json()["id"]
    png = ("logo.png", io.BytesIO(_png("navy")), "image/png")
    assert http.post(f"/api/v1/clients/{client_id}/logo", files={"logo": png}).status_code == 200
    assert list(bucket.objects) == [f"client-assets/{client_id}.png"]  # stored as the PNG the upload was re-encoded to
    stored = Image.open(io.BytesIO(bucket.objects[f"client-assets/{client_id}.png"]))
    assert (stored.format, stored.size, stored.getpixel((0, 0))) == ("PNG", (40, 20), (0, 0, 128))

    bucket.down = True
    png = ("logo.png", io.BytesIO(_png("teal")), "image/png")
    assert http.post(f"/api/v1/clients/{client_id}/logo", files={"logo": png}).status_code == 502
    bucket.down = False

    (dirs / "assets" / f"{client_id}.png").unlink(missing_ok=True)  # a new container: the delete still reaches the bucket
    assert http.delete(f"/api/v1/clients/{client_id}").status_code == 204
    assert bucket.objects == {}


def test_msa_templates_are_stored_renamed_deleted_and_pulled_at_startup(bucket, dirs):
    msa_template_service.save_msa_template("Custom MSA", "# Master Services Agreement\n\nTerms.")
    saved = msa_template_service.sanitize_msa_filename("Custom MSA")
    assert list(bucket.objects) == [f"msa-templates/{saved}"]
    renamed = msa_template_service.rename_msa_template(saved, "Renamed MSA").filename
    assert list(bucket.objects) == [f"msa-templates/{renamed}"]

    (dirs / "docs" / renamed).unlink()  # a new container
    assert file_store.pull_tree(dirs / "docs") == 1
    assert "Terms." in (dirs / "docs" / renamed).read_text()
    msa_template_service.delete_msa_template(renamed)
    assert bucket.objects == {}


from tests.test_document_artifacts import complete  # noqa: E402
from tests.test_msa_2026 import api, bound  # noqa: E402, F401  (fixtures)


def test_an_export_is_in_the_bucket_before_its_row_and_absent_everywhere_when_the_bucket_fails(bound, bucket, dirs):
    import app.services.document_service as docs_module
    from sqlmodel import select

    http, session, proposal, _draft, _ = bound
    complete(session, proposal)
    document = docs_module.generate_markdown(session, proposal.id)
    local = dirs / "generated" / document.storage_key
    assert bucket.objects[f"documents/{document.storage_key}"] == local.read_bytes()

    local.unlink()  # a new container serves it
    fetched = http.get(f"/api/v1/proposals/{proposal.id}/documents/{document.id}")
    assert fetched.status_code == 200 and fetched.content == bucket.objects[f"documents/{document.storage_key}"]

    bucket.down = True
    with pytest.raises(file_store.StorageError):
        docs_module.generate_markdown(session, proposal.id)
    bucket.down = False
    session.rollback()
    assert [row.id for row in session.exec(select(GeneratedDocument)).all()] == [document.id]
    assert sorted(each.name for each in (dirs / "generated").iterdir()) == [document.storage_key]
    assert list(bucket.objects) == [f"documents/{document.storage_key}"]


def test_the_backfill_script_counts_then_uploads_and_skips_what_is_stored(bucket, dirs, capsys):
    from scripts import storage_backfill

    (dirs / "generated" / "town-&-country-—-living-1.0-ab12cd34.pdf").write_bytes(b"pdf")
    (dirs / "assets" / "logo.png").write_bytes(b"png")
    (dirs / "assets" / "charts").mkdir()
    (dirs / "assets" / "charts" / "cache.svg").write_text("<svg/>")  # the chart cache stays out
    (dirs / "docs" / "MSA-2026.md").write_text("# MSA")
    (dirs / "docs" / "handoff.md").write_text("# not a template")

    assert storage_backfill.main([]) == 0 and bucket.objects == {}  # a dry run uploads nothing
    assert "would upload: {'documents': 1, 'client-assets': 1, 'msa-templates': 1}" in capsys.readouterr().out
    assert storage_backfill.main(["--apply"]) == 0
    assert sorted(bucket.objects) == ["client-assets/logo.png", "documents/town-&-country-=E2=80=94-living-1.0-ab12cd34.pdf",
                                      "msa-templates/MSA-2026.md"]
    capsys.readouterr()
    assert storage_backfill.main(["--apply"]) == 0
    assert "already stored: {'documents': 1, 'client-assets': 1, 'msa-templates': 1}" in capsys.readouterr().out


def test_the_backfill_script_refuses_without_a_bucket(dirs):
    from scripts import storage_backfill

    assert storage_backfill.main([]) == 1
