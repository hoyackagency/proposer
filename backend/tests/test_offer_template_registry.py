"""The commercial-template registry fails closed (AC-21)."""
import pytest

from app.offer_templates import registry
from app.offer_templates.registry import UnknownTemplate, get_template, list_templates, register
from tests.offer_template_fixtures import STUB_KEY, StubTemplate, stub_template  # noqa: F401


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch):
    monkeypatch.setattr(registry, "_TEMPLATES", {})
    monkeypatch.setattr(registry, "BUILTIN_MODULES", ())


def test_unknown_key_fails_closed() -> None:
    with pytest.raises(UnknownTemplate) as caught:
        get_template("software_development")
    assert caught.value.key == "software_development" and isinstance(caught.value, LookupError)
    assert list_templates() == []


def test_registered_template_is_found_by_key_and_pinned_version() -> None:
    stub = register(StubTemplate())
    assert get_template("stub") is stub and get_template("stub", "1") is stub
    with pytest.raises(UnknownTemplate) as caught:  # version unavailable
        get_template("stub", "2")
    assert (caught.value.key, caught.value.version) == ("stub", "2")


def test_register_refuses_a_non_template_and_a_second_owner_of_a_key() -> None:
    with pytest.raises(TypeError):
        register(object())
    stub = register(StubTemplate())
    assert register(stub) is stub
    with pytest.raises(ValueError, match="stub"):
        register(StubTemplate())


def test_list_is_sorted_by_key() -> None:
    class Alpha(StubTemplate):
        key = "alpha"

    register(StubTemplate())
    register(Alpha())
    assert [template.key for template in list_templates()] == ["alpha", "stub"]


def test_a_builtin_that_cannot_be_imported_is_not_swallowed(monkeypatch) -> None:
    monkeypatch.setattr(registry, "BUILTIN_MODULES", ("app.offer_templates.no_such_template",))
    with pytest.raises(ModuleNotFoundError):
        get_template("stub")


def test_the_stub_fixture_adds_to_the_registry_it_finds(stub_template) -> None:
    class Alpha(StubTemplate):
        key = "alpha"

    register(Alpha())
    assert get_template(STUB_KEY) is stub_template and get_template(STUB_KEY, "1") is stub_template
    assert [template.key for template in list_templates()] == ["alpha", "stub"]
