"""The owner check of settings writes (Unified Settings step 3): an owner passes, a machine key never does."""

from types import SimpleNamespace

import pytest
from northstar_auth import InsufficientRole

from app.core import auth
from tests.settings_fixtures import bound_key, key, person


def test_sign_in_off_passes_the_owner_check():
    assert auth.require_owner(None) is None


def test_an_owner_passes_and_a_member_or_viewer_is_refused():
    assert auth.require_owner(person("owner")).role == "owner"
    for role in ("member", "viewer"):
        with pytest.raises(InsufficientRole, match="Only an owner of the organization can change settings."):
            auth.require_owner(person(role))


def test_a_machine_key_is_never_an_owner():
    with pytest.raises(auth.MachineKeyReadOnly) as caught:
        auth.require_owner(key())
    assert (caught.value.status, caught.value.code) == (403, "machine_key_read_only")
    assert caught.value.message == "A machine key can read settings and cannot change them."
    with pytest.raises(auth.MachineKeyReadOnly):
        auth.require_owner(key("owner"))


def test_a_key_reading_history_is_told_only_an_owner_can_read_it():
    message = "Only an owner of the organization can read the change history."
    with pytest.raises(InsufficientRole, match=message):
        auth.require_history_reader(key())
    with pytest.raises(InsufficientRole, match=message):
        auth.require_history_reader(person("member"))
    owner = person("owner")
    assert auth.require_history_reader(owner) is owner
    assert auth.require_history_reader(None) is None


def _request(membership_role: str | None = None):
    return SimpleNamespace(state=SimpleNamespace(membership_role=membership_role))


def test_who_sees_internal_pricing():
    callers = (None, key(), person("owner"), person("member"), person("viewer"))
    seen = [auth.sees_internal_pricing(p, _request()) for p in callers]
    assert seen == [True, True, True, False, False]


def test_a_bound_key_sees_internal_pricing_only_through_an_owners_membership():
    seen = [auth.sees_internal_pricing(bound_key(), _request(role)) for role in ("owner", "member", "viewer", None)]
    assert seen == [True, False, False, False]
    assert auth.sees_internal_pricing(bound_key("owner"), _request("member")) is False
