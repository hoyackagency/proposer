from tests.offer_template_api import clients, offer_templates_on  # noqa: F401
from tests.offer_template_fixtures import stub_template  # noqa: F401
from tests.settings_fixtures import GLOBEX, http, signed_in  # noqa: F401

T = "/api/v1/offering-templates"

def test_library_activation_and_roles(signed_in, stub_template, offer_templates_on):          # FT-01, FT-02
    acme, globex = clients(signed_in), clients(signed_in, GLOBEX)
    stub = next(t for t in acme.viewer.get(T).json() if t["key"] == "stub")     # other templates may be registered
    assert (stub["version"], stub["sample_keys"], stub["enabled"]) == ("1", ["stub_basic"], False)
    assert "configuration_schema" in acme.viewer.get(f"{T}/stub").json()
    assert [s["sample_key"] for s in acme.viewer.get(f"{T}/stub/samples").json()] == ["stub_basic"]
    for client in (acme.viewer, acme.member, acme.key):
        assert client.put(f"{T}/stub/activation", json={"enabled": True}).status_code == 403
    on = acme.owner.put(f"{T}/stub/activation", json={"enabled": True})
    assert on.status_code == 200 and on.json()["enabled"] is True
    assert globex.owner.get(f"{T}/stub").json()["enabled"] is False            # another organization's switch
    assert acme.owner.put(f"{T}/stub/activation", json={"enabled": False}).json()["enabled"] is False
    missing = acme.owner.get(f"{T}/consulting")
    assert missing.status_code == 404 and missing.json()["code"] == "unknown_commercial_template"

def test_the_library_is_404_while_the_setting_is_off(http, stub_template):
    assert http.get(T).json()["code"] == "offer_templates_disabled"
