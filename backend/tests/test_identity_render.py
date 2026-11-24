"""The export identity (Unified Settings step 6): its scope, the signature it renders and the matchers built from it.

The seed renders today's blocks byte for byte; the matchers know the current block, every earlier one and the legacy
Hoyack block, so a draft written under an earlier signature is still recognised; a neutral identity renders nothing.
"""

from app.services.identity import (
    ExportIdentity, bound_for_proposal, cover_lines, cover_url, current_identity, executive_signature_re,
    identity_for, identity_scope, known_signatures, render_signature, render_upwork_signature, scrub_addresses,
    seed_identity_scope, signature_closing_lines, signature_first_lines, with_export_identity,
)
from app.services.org_settings_seed import HOYACK_SIGNATURE, LEGACY_ADDRESS_VARIANTS, neutral_identity
from app.services.settings_store import get_org_settings, write_group
from tests.identity_fixtures import SEED_EXECUTIVE_SIGNATURE, SEED_UPWORK_SIGNATURE, identity, other_identity
from tests.settings_fixtures import ACME, CLIENT_ORG, OLIVE, make_proposal


def _other() -> ExportIdentity:
    return ExportIdentity(other_identity(), ACME)


def test_seed_signature_renders_todays_block_byte_for_byte():
    assert render_signature(seed_identity_scope().settings.signature) == SEED_EXECUTIVE_SIGNATURE
    assert render_upwork_signature(seed_identity_scope().settings.signature) == SEED_UPWORK_SIGNATURE


def test_a_block_without_a_scheduling_link_ends_at_its_last_phone():
    rendered = render_signature(other_identity().signature)
    assert rendered == ("-Nora West\nPrincipal, Northwind Consulting\nnora@northwind.example\n(207) 555-0142 - Office")
    assert "(207) 555-0142 - Office" in signature_closing_lines(_other())
    assert render_upwork_signature(other_identity().signature) == "-Nora West\nPrincipal, Northwind Consulting"


def test_a_phone_without_a_label_and_a_block_without_a_title():
    block = other_identity().signature.model_copy(update={"title": "", "email": None})
    block.phones[0] = block.phones[0].model_copy(update={"label": ""})
    assert render_signature(block) == "-Nora West\n(207) 555-0142"
    assert render_upwork_signature(block) == "-Nora West"


def test_signature_pattern_matches_the_current_and_every_earlier_block():
    ident = ExportIdentity(identity(signature=other_identity().signature, signature_history=[HOYACK_SIGNATURE]), None)
    for block in (other_identity().signature, HOYACK_SIGNATURE):
        match = executive_signature_re(ident).search("Thanks.\n\n" + render_signature(block))
        assert match and match.group(0).strip().endswith(render_signature(block).splitlines()[-1])


def test_known_signatures_put_the_current_first_and_the_seed_tuple_is_the_hoyack_block():
    assert known_signatures(seed_identity_scope()) == (HOYACK_SIGNATURE,)
    ident = ExportIdentity(identity(signature=other_identity().signature, signature_history=[HOYACK_SIGNATURE]), None)
    assert known_signatures(ident) == (other_identity().signature, HOYACK_SIGNATURE)
    assert signature_first_lines(ident) == frozenset({"-Nora West", "-Brandon Cross"})
    assert signature_closing_lines(seed_identity_scope()) == frozenset({"https://calendly.com/hoyack"})


def test_the_seed_pattern_matches_what_the_writer_matched_before():
    pattern = executive_signature_re(seed_identity_scope())
    text = "Summary.\n\nWarm regards,\n\n" + SEED_EXECUTIVE_SIGNATURE
    match = pattern.search(text)
    assert match and text[: match.start()].strip() == "Summary." and match.group(0).endswith("https://calendly.com/hoyack")


def test_scrub_addresses_start_with_todays_ten_and_add_current_and_earlier_ones():
    assert scrub_addresses(seed_identity_scope()) == LEGACY_ADDRESS_VARIANTS
    seed_lines = ["118 Broadway", "Suite 221", "San Antonio, Texas 78205"]
    ident = ExportIdentity(other_identity().model_copy(update={"address_history": [seed_lines]}), ACME)
    assert scrub_addresses(ident) == LEGACY_ADDRESS_VARIANTS + (
        "40 Harbor Street, Portland, Maine 04101", "40 Harbor Street", "Portland, Maine 04101",
    )  # the seed address, joined and line by line, is already among today's variants
    earlier = ExportIdentity(other_identity().model_copy(update={"address_history": [["1 Elm Road", "Bath, Maine"]]}), ACME)
    assert scrub_addresses(earlier)[-3:] == ("1 Elm Road, Bath, Maine", "1 Elm Road", "Bath, Maine")


def test_unbound_scope_is_the_seed_and_a_bound_scope_is_restored_on_exit():
    assert current_identity() == seed_identity_scope()
    with identity_scope(_other()):
        assert current_identity() == _other()
        with identity_scope(seed_identity_scope()):
            assert current_identity() == seed_identity_scope()
        assert current_identity() == _other()
    assert current_identity() == seed_identity_scope()


def test_identity_for_prefers_the_proposals_organization(db_session):
    proposal = make_proposal(db_session, ACME)
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)
    null_before = get_org_settings(db_session, None).identity
    stored = get_org_settings(db_session, ACME).identity  # other_identity() with the seed's block and address as history
    assert stored.signature == other_identity().signature and stored.signature_history == [HOYACK_SIGNATURE]
    assert identity_for(db_session, proposal=proposal, organization_id=CLIENT_ORG) == ExportIdentity(stored, ACME)
    assert identity_for(db_session, organization_id=ACME).settings == stored
    assert get_org_settings(db_session, None).identity == null_before


def test_with_export_identity_binds_the_proposals_identity(db_session, isolated_global_engine):
    import app.core.db as db

    proposal = make_proposal(db_session, ACME)
    write_group(db_session, ACME, "identity", other_identity(), expected_version=None, actor=OLIVE)

    @with_export_identity
    def export(session, proposal_id, suffix=""):
        return current_identity().settings.prepared_by + suffix

    assert export(db_session, proposal.id, suffix="!") == "Nora West!"
    assert export(db_session, None) == seed_identity_scope().settings.prepared_by
    with bound_for_proposal(db.engine, proposal.id):
        assert current_identity().organization_id == ACME
    assert current_identity() == seed_identity_scope()


def test_a_client_organization_reads_the_neutral_identity(db_session):
    client = identity_for(db_session, organization_id=CLIENT_ORG)
    assert client.settings.prepared_by == "Proposal team"
    assert client.settings.legal_name == ""
    assert client.settings.signature is None


def test_neutral_identity_renders_no_lines():
    neutral = ExportIdentity(neutral_identity(), CLIENT_ORG)
    assert cover_lines(neutral, upwork_safe=False) == [] and cover_lines(neutral, upwork_safe=True) == []
    assert cover_url(neutral) == ""
    assert render_signature(None) == "" and render_upwork_signature(None) == ""
    assert known_signatures(neutral) == (HOYACK_SIGNATURE,)
    assert executive_signature_re(neutral).search(SEED_EXECUTIVE_SIGNATURE)


def test_cover_lines_and_url_of_the_seed():
    seed = seed_identity_scope()
    assert cover_lines(seed, upwork_safe=False) == ["Hoyack, LLC", "118 Broadway", "Suite 221", "San Antonio, Texas 78205"]
    assert cover_lines(seed, upwork_safe=True) == ["Hoyack, LLC"]
    assert cover_url(seed) == "http://www.hoyack.com/"
    with_scheme = ExportIdentity(identity(website="https://example.com/x"), None)
    assert cover_url(with_scheme) == "https://example.com/x"
