"""Supabase Storage over REST with the secret key (staging plan 4), against an in-memory Storage API."""
import json
from urllib.parse import unquote

import httpx
import pytest

from app.core.config import get_settings
from app.services import file_store
from app.services.supabase_storage import SupabaseStorage
from tests.test_file_store import dirs  # noqa: F401  (fixture)

SECRET = "sb_secret_test_only"


class StorageApi:
    """The Storage routes the client calls, over a dict; asserts the key is on apikey and not a bearer."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["apikey"] == SECRET and "authorization" not in request.headers
        path = unquote(request.url.path.removeprefix("/storage/v1"))
        if path == "/bucket/proposer-test" and request.method == "GET":
            return httpx.Response(200, json={"id": "proposer-test"})
        if path == "/object/list/proposer-test":
            body = json.loads(request.content)
            folder, offset, limit = body["prefix"], body["offset"], body["limit"]
            names = {}
            for key, data in self.objects.items():
                if folder and not key.startswith(folder + "/"):
                    continue
                rest = key[len(folder) + 1:] if folder else key
                head, _, tail = rest.partition("/")
                names[head] = None if tail else {"id": "x", "name": head, "metadata": {"size": len(data)}}
            items = [names[n] or {"id": None, "name": n} for n in sorted(names)]
            return httpx.Response(200, json=items[offset:offset + limit])
        for prefix in ("/object/authenticated/proposer-test/", "/object/proposer-test/"):
            if path.startswith(prefix):
                key = path[len(prefix):]
                break
        else:
            return httpx.Response(400, json={"statusCode": "400", "error": "bad"})
        if request.method == "POST":
            assert request.headers["x-upsert"] == "true"
            self.objects[key] = request.content
            return httpx.Response(200, json={"Key": key})
        if key not in self.objects:
            if request.method == "HEAD":
                return httpx.Response(400)
            return httpx.Response(400, json={"statusCode": "404", "error": "not_found", "message": "Object not found"})
        if request.method == "GET":
            return httpx.Response(200, content=self.objects[key])
        if request.method == "HEAD":
            return httpx.Response(200)
        if request.method == "DELETE":
            del self.objects[key]
            return httpx.Response(200, json=[])
        raise AssertionError(request.method)


@pytest.fixture
def api(monkeypatch, dirs):  # noqa: F811
    settings = get_settings()
    for name, value in (("storage_bucket", "proposer-test"), ("storage_supabase_url", "https://ref.supabase.test"),
                        ("storage_supabase_secret_key", SECRET)):
        monkeypatch.setattr(settings, name, value)
    fake = StorageApi()
    monkeypatch.setattr(file_store, "_client",
                        SupabaseStorage("https://ref.supabase.test", SECRET, transport=httpx.MockTransport(fake)))
    return fake


def test_a_file_round_trips_through_supabase_storage(api, dirs):  # noqa: F811
    path = dirs / "generated" / "Site — v1 [final].docx"
    path.write_bytes(b"doc")
    file_store.publish(path)
    key = file_store.key_of(path)
    assert api.objects == {key: b"doc"} and file_store.stored(path)
    path.unlink()
    assert file_store.materialize(path) and path.read_bytes() == b"doc"
    file_store.discard(path)
    assert api.objects == {} and not file_store.stored(path)
    path.unlink()
    assert file_store.materialize(path) is False


def test_trees_are_listed_through_nested_folders(api, dirs):  # noqa: F811
    root = dirs / "assets" / "visuals" / "p1"
    (root / "deep").mkdir(parents=True)
    for name in ("a.png", "deep/b.png"):
        (root / name).write_bytes(b"x" * 3)
        file_store.publish(root / name)
    for name in ("a.png", "deep/b.png"):
        (root / name).unlink()
    assert file_store.pull_tree(root) == 2 and (root / "deep" / "b.png").read_bytes() == b"xxx"
    file_store.discard_tree(root)
    assert api.objects == {}


def test_startup_checks_the_bucket_and_refuses_mixed_or_half_configuration(api, monkeypatch):
    file_store.check_configuration()
    monkeypatch.setattr(get_settings(), "storage_s3_endpoint", "https://s3.test")
    with pytest.raises(RuntimeError, match="choose one"):
        file_store.check_configuration()
    monkeypatch.setattr(get_settings(), "storage_s3_endpoint", None)
    monkeypatch.setattr(get_settings(), "storage_supabase_secret_key", None)
    with pytest.raises(RuntimeError, match="STORAGE_SUPABASE_SECRET_KEY"):
        file_store.check_configuration()


def test_a_legacy_service_role_jwt_also_goes_on_authorization():
    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={})

    SupabaseStorage("https://ref.supabase.test", "eyJlegacy", transport=httpx.MockTransport(handler)).head_bucket(
        Bucket="b")
    assert seen == ["Bearer eyJlegacy"]


def test_the_s3_backend_stays_the_default(dirs):  # noqa: F811
    settings = get_settings()
    assert settings.storage_supabase_url is None and settings.storage_supabase_secret_key is None
    assert not file_store._supabase()
