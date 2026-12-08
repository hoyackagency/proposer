from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app.core import auth
from tests.settings_fixtures import bound_key, http, key, person, signed_in  # noqa: F401

SIX = {("POST", "offerings/import-sample"), ("POST", "offerings/{key}/clone"), ("PUT", "offerings/{key}/commercial"),
       ("POST", "offerings/{key}/commercial/validate"), ("POST", "offerings/{key}/quote-preview"),
       ("POST", "offerings/{key}/simulate")}
OWNER_TEMPLATES = [("POST", "offerings/{key}/versions"), ("POST", "offerings/{key}/archive"), ("PATCH", "offerings/{key}"),
                   ("PUT", "offering-templates/{commercial_template}/activation"), ("POST", "labor-roles"),
                   ("PATCH", "labor-roles/{role_id}"), ("POST", "catalog/items/{item_id}/cost-versions"),
                   ("POST", "offerings/{key}/commercial")]
READ = "/api/v1/offerings/k/commercial"

def _probe(client) -> TestClient:                      # the real require_caller on throwaway routes
    api = FastAPI(); auth.install_error_handler(api)
    router = APIRouter(prefix="/api/v1", dependencies=[auth.Caller])
    for method, template in sorted(SIX) + OWNER_TEMPLATES:
        router.add_api_route("/" + template, lambda: {}, methods=[method])
    router.add_api_route("/offerings/{key}/commercial", lambda: {}, methods=["GET"], dependencies=[auth.Member])
    api.include_router(router)
    return TestClient(api, headers=client.headers)

def _codes(client, templates):
    return [client.request(m, "/api/v1/" + t.replace("{", "").replace("}", "")).status_code for m, t in templates]

def test_the_member_writes_are_exactly_six():
    assert auth.MEMBER_OFFERING_WRITES == frozenset(SIX)

def test_who_may_call_what(signed_in):
    viewer, member, owner, machine = (_probe(signed_in(p)) for p in (person("viewer"), person("member"), person("owner"), key("member")))
    bound = _probe(signed_in(bound_key("member"), membership_role="member"))
    assert _codes(viewer, sorted(SIX) + OWNER_TEMPLATES) == [403] * 14
    for client in (member, machine):
        assert _codes(client, sorted(SIX)) == [200] * 6 and _codes(client, OWNER_TEMPLATES) == [403] * 8
    assert _codes(owner, sorted(SIX) + OWNER_TEMPLATES) == [200] * 14
    assert _codes(bound, sorted(SIX)) == [403] * 6                       # an Updraft key keeps its six writes only
    assert member.post("/api/v1/labor-roles").json()["code"] == "insufficient_role"
    assert [c.get(READ).status_code for c in (viewer, member, owner, machine)] == [403, 200, 200, 200]
    assert viewer.get(READ).json()["code"] == "insufficient_role"

def test_sign_in_off_passes_the_member_check():
    request = SimpleNamespace(state=SimpleNamespace())
    assert auth.require_member(request, None) is None and auth.is_member(None, request) is True
