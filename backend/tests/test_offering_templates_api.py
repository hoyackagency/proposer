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

def test_two_first_activations_at_once_last_writer_wins(db_session, stub_template, monkeypatch):   # never a 500
    from sqlmodel import Session, select

    from app.models import OfferingTemplateActivation
    from app.services.offer_templates import lifecycle
    read, raced = lifecycle._activation, []
    def the_rival_inserts_first(session, commercial_template):   # after this writer saw no row, before it inserts
        row = read(session, commercial_template)
        if not raced:
            raced.append(True)
            with Session(db_session.get_bind()) as other:
                assert lifecycle.set_activation(other, commercial_template, False).enabled is False
        return row
    monkeypatch.setattr(lifecycle, "_activation", the_rival_inserts_first)
    assert lifecycle.set_activation(db_session, "stub", True).enabled is True
    rows = db_session.exec(select(OfferingTemplateActivation)).all()
    assert raced and [(r.commercial_template, r.enabled) for r in rows] == [("stub", True)]
