# ruff: noqa: F811 -- pytest fixtures
"""What a batch saves without a yes, and how a value is accepted, skipped and undone (17-08, 5.2 to 5.4)."""
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.core import auth
from app.models import Campaign, SetupFill
from app.schemas.setup_fill import Finding, SetupFieldRead
from app.services import settings_store
from app.services.setup_fill import decide, kinds
from app.services.setup_fill.combine import combine
from app.services.setup_fill.sections import SECTIONS
from PIL import Image
from sqlmodel import select
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, person, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import ROOT

RATE, LOGO = decide.RATE, decide.LOGO
S, P, F = "services.offerings[%d]", "experience.past_performance[%d]", "facts.facts[%d]"
LEGAL, WEB = "business.identity.legal_name", "business.identity.website"
NAME, MAIL, TITLE = (f"account.person.{key}" for key in ("full_name", "email", "title"))
WORK = {"title": "Shop network", "client_name": "Birch Market", "client_type": "Grocer", "summary": "A new network."}


@pytest.fixture
def owner():
    return person("owner", CLIENT_ORG)


class Batch:
    def __init__(self, client, session, owner):
        self.client, self.session, self.owner, self.id = client, session, owner, None

    def add(self, values, *, sources=None, about=None, near=None, logo=None):
        """values: {path: value or (value, {field: ...})}. One pasted source unless said otherwise, and each source is headed
        with its own names and written to nobody."""
        about = {key: {"written_to": {}, "signed": True, "headed": dict.fromkeys(item.get("business", ()), True), **item} for key, item in (about or {}).items()}
        sections = {}
        for path, value in values.items():
            value, more = value if isinstance(value, tuple) else (value, {})
            section = next(s for s in SECTIONS.values() if path == s.id or path.startswith((s.id + ".", s.id + "[")))
            field = SetupFieldRead(**{"path": path, "label": path, "proposed": value, "confidence": "high", "source_ids": [1],
                                      "default_accept": True, "status": "new_item" if "[" in path else "empty", **more})
            sections.setdefault(section.id, {"id": section.id, "step": section.step, "title": section.title, "state": "ready",
                                             "fields": []})["fields"].append(field.model_dump(mode="json"))
        now = datetime.now(UTC)
        row = SetupFill(id=uuid4(), organization_id=CLIENT_ORG, membership_id=self.owner.person.person_id, path="batch",
                        status="completed", source_kind="paste", source_sha256="0" * 64, source_chars=1, scope=["master"],
                        warnings=[], created_at=now, updated_at=now, finished_at=now, attachment=logo,
                        attachment_type="image/png" if logo else None, result_json={
                            "sections": list(sections.values()), "about": about, "near": near or {}, "reads": 1,
                            "sources": sources or [{"id": 1, "kind": "paste", "name": "Pasted text 1", "state": "read", "ours": True}]})
        self.session.add(row)
        self.session.commit()
        self.id = row.id
        return self

    def post(self, action, code=200, **body):
        answer = self.client.post(f"{ROOT}/{self.id}/{action}", json=body or None)
        assert answer.status_code == code, answer.text
        return answer.json()

    def save(self):
        self.post("save-stated")
        return self

    def accept(self, *paths, code=200, **edits):
        return self.post("apply", code, accept=list(paths), edits=edits.get("edits", {}))

    def field(self, path):
        body = self.client.get(f"{ROOT}/{self.id}").json()
        return next((f for s in body["sections"] for f in s["fields"] if f["path"] == path), None)

    def state(self, path):
        """The decision, or else what holds the value."""
        field = self.field(path)
        return field["decision"]["state"] if field["decision"] else field["hold"]

    def settings(self):
        self.session.expire_all()
        return settings_store.get_org_settings(self.session, CLIENT_ORG)

    def services(self):
        self.session.expire_all()
        return {row.name: row for row in self.session.exec(select(Campaign).where(Campaign.kind == "offering"))}

    def write(self, group, **values):
        settings_store.merge_group(self.session, CLIENT_ORG, group, lambda _: values, actor=OLIVE)
        self.session.commit()


@pytest.fixture
def batch(signed_in, monkeypatch, db_session, owner):
    monkeypatch.setattr(auth, "resolve_membership", lambda *_, person_id, **__: SimpleNamespace(id=person_id, role="owner"))
    monkeypatch.setattr(auth, "organization_name", lambda organization_id: "Acme")
    return Batch(signed_in(owner), db_session, owner)


def rated(batch, rate=90):
    batch.write("commercial", default_billing_rate=rate)
    return batch


# ---- the table of 5.2 ----

@pytest.mark.parametrize(("path", "value", "state"), [
    (LEGAL, "Acme LLC", "saved"), (LEGAL, "Birch IT", "whose"), (WEB, "https://acme.test", "whose"),
    (WEB, ("https://acme.test", {"near": ["Acme"]}), "saved"), (WEB, ("https://birch.test", {"near": ["Birch IT"]}), "whose"),
    ("business.identity.footer", ("Acme, confidential", {"near": ["Acme"]}), "saved"),
    ("business.identity.footer", ("Net 30", {"near": ["Acme"]}), "commitment"),
    ("business.identity.colors", ({"primary": "#112233"}, {"near": ["Acme"]}), "saved"),
    (NAME, "Owner Person", "saved"), (NAME, "Jane Reed", "whose"), (TITLE, ("CEO", {"near": ["Owner Person"]}), "detail"),
    (S % 0, {"name": "Managed IT"}, "rate_needed"), (S % 0, {"name": "Managed IT for $90"}, "price"),
    (S % 0, ({"name": "Managed IT"}, {"origin": "guess"}), "guess"),
    (RATE, 90, "price"), ("services.commercial.default_support_annual_percent", 15, "price"),
    ("services.commercial.validity_days", 30, "commitment"),
    (P % 0, WORK, "saved"), (P % 0, {**WORK, "summary": "A network for Birch Market."}, "client_named"),
    (P % 0, ({**WORK, "summary": None}, {"status": "invalid", "missing_fields": [
        {"field": "summary", "label": "Summary", "help": "x"}]}), "detail"),
    (F % 0, "We work in three cities.", "saved"), (F % 0, ("We work.", {"confidence": "low"}), "unsure"),
    (F % 0, "Reviews cost $90.", "price"), (F % 0, ("We work.", {"origin": "guess"}), "guess"),
    ("facts.rules[0]", "Never use jargon.", "rule"), ("contracts.details.governing_law_state", "Texas", "contract"),
    ("contracts.library[0]", {"kind": "msa", "title": "Our MSA", "body_markdown": "Text"}, "contract"),
    ("proposal.defaults.pricing_method", "fixed_price", "price"), ("proposal.defaults.include_charts", False, "saved"),
    ("proposal.visual_style", "Calm line drawings.", "saved"),
    ("proposal.visual_style", ("Calm.", {"origin": "guess"}), "guess"), ("proposal.brief", "A site for a school.", "saved"),
    (LEGAL, ("Acme LLC", {"options": [{"value": "Acme LLC", "source_ids": [1]}, {"value": "Acme Inc", "source_ids": [1]}]}),
     "conflict"),
])
def test_each_row_of_the_table(batch, path, value, state):
    near = None
    if isinstance(value, tuple) and "near" in value[1]:
        near, value = {path: [{"source_id": 1, "value": value[0], "names": value[1]["near"]}]}, value[0]
    batch.add({path: value}, near=near).save()
    assert batch.state(path) == state


def test_what_the_website_reader_leaves_unticked_waits(batch):
    site = [{"id": 1, "kind": "url", "name": "acme.test", "state": "read"}]
    batch.add({LEGAL: ("Acme LLC", {"default_accept": False}), "business.identity.prepared_by": "Acme"}, sources=site,
              about={"1": {"domain": "acme.test", "business": ["Acme"]}}).save()
    assert batch.state(LEGAL) == "guess" and batch.state("business.identity.prepared_by") == "saved"


def test_a_saved_value_is_never_replaced_without_a_yes(batch):
    rated(batch)
    batch.write("identity", legal_name="Acme Old LLC")
    batch.add({S % 0: {"name": "Managed IT"}}).save()
    batch.add({LEGAL: "Acme LLC", S % 0: {"name": "Managed IT", "description": "New"}}).save()
    assert (batch.state(LEGAL), batch.state(S % 0)) == ("replaces", "replaces")
    batch.accept(LEGAL, S % 0)
    assert batch.settings().identity.legal_name == "Acme LLC" and batch.services()["Managed IT"].description == "New"
    batch.post("undo", paths=[LEGAL, S % 0])
    assert batch.settings().identity.legal_name == "Acme Old LLC"
    row = batch.services()["Managed IT"]
    assert row.is_active and row.description != "New"


# ---- services, the rate, and details that wait ----

def test_a_service_is_saved_without_its_price_and_never_at_125(batch):
    rated(batch).add({S % 0: {"name": "Managed IT", "default_billing_rate": 150, "deliverables": ["Backups", "24/7 help"]}}).save()
    row = batch.services()["Managed IT"]
    assert row.default_billing_rate == 90 and "24/7" not in row.default_deliverables_json
    rate, promise = S % 0 + ".default_billing_rate", S % 0 + ".deliverables[1]"
    assert (batch.state(S % 0), batch.state(rate), batch.state(promise)) == ("saved", "price", "commitment")
    batch.accept(rate, promise)
    row = batch.services()["Managed IT"]
    assert row.default_billing_rate == 150 and "24/7" in row.default_deliverables_json
    assert batch.post("undo", paths=[rate, promise])["refused"] == []
    row = batch.services()["Managed IT"]
    assert row.default_billing_rate == 90 and "24/7" not in row.default_deliverables_json
    assert batch.post("undo", paths=[S % 0])["refused"] == [] and not batch.services()["Managed IT"].is_active


def test_the_rate_saves_what_waits_except_what_was_removed(batch):
    batch.add({S % 0: {"name": "Managed IT"}, S % 1: {"name": "Audits"}, S % 2: {"name": "Backups"}, "facts.rules[0]": "Be brief."}).save()
    assert not batch.services() and batch.state(RATE) == "rate_needed"
    batch.post("skip", paths=[S % 1])
    batch.post("skip", all=True)
    assert [batch.state(path) for path in (RATE, "facts.rules[0]", S % 0)] == ["skipped", "skipped", "rate_needed"]
    batch.accept(RATE, edits={RATE: 80})
    assert {name: row.default_billing_rate for name, row in batch.services().items()} == {"Managed IT": 80, "Backups": 80}
    assert batch.state(S % 1) == "skipped"


def test_a_yes_before_the_rate_is_kept_until_the_rate(batch):
    batch.add({S % 0: ({"name": "Managed IT"}, {"origin": "guess"})}).save()
    assert batch.accept(S % 0)["offerings"][0]["status"] == "needs_rate" and not batch.services()
    rated(batch, 70).save()
    assert batch.services()["Managed IT"].default_billing_rate == 70


def test_a_disputed_price_is_a_question_and_the_service_is_saved(batch):
    options = [{"value": {"default_billing_rate": rate}, "source_ids": [1]} for rate in (90, 110)]
    rated(batch, 50).add({S % 0: ({"name": "Managed IT"}, {"options": options, "hold": "conflict"})}).save()
    path = S % 0 + ".default_billing_rate"
    assert batch.state(S % 0) == "saved" and batch.state(path) == "conflict"
    assert [option["value"] for option in batch.field(path)["options"]] == [90, 110]
    batch.accept(path, code=422)
    batch.accept(path, edits={path: 110})
    assert batch.services()["Managed IT"].default_billing_rate == 110


def test_a_second_service_of_one_name_needs_its_own(batch):
    rated(batch).add({S % 0: {"name": "Support", "description": "For shops"},
                      S % 1: ({"name": "Support", "description": "Of old software"}, {"hold": "same_name"})}).save()
    assert (batch.state(S % 0), batch.state(S % 1)) == ("saved", "same_name")
    batch.accept(S % 1, code=422)
    batch.accept(S % 1, edits={S % 1: {"name": "Software support", "description": "Of old software"}})
    assert {name: row.description for name, row in batch.services().items()} == {
        "Support": "For shops", "Software support": "Of old software"}


def test_a_project_gets_its_service_once_that_is_saved(batch):
    batch.add({S % 0: {"name": "Networks"}, P % 0: {**WORK, "offerings": ["Networks"]}}).save()
    assert batch.state(P % 0) == "saved" and batch.settings().writer.past_performance[0].offerings == []
    batch.accept(RATE, edits={RATE: 80})
    assert batch.settings().writer.past_performance[0].offerings == [batch.services()["Networks"].offering_key]
    assert batch.post("undo", paths=[P % 0])["refused"] == [] and batch.settings().writer.past_performance == []


def test_permission_to_name_a_client_is_its_own_question(batch):
    batch.add({P % 0: {**WORK, "may_name_client": True}}).save()
    path = P % 0 + ".may_name_client"
    assert batch.state(path) == "permission" and not batch.settings().writer.past_performance[0].may_name_client
    batch.accept(path)
    assert batch.settings().writer.past_performance[0].may_name_client


# ---- one bad value, limits, contracts, the logo ----

def test_one_bad_value_does_not_stop_its_neighbors(batch):
    style, bad = "proposal.visual_style", "x" * 700
    batch.add({LEGAL: "Acme LLC", WEB: "not a url at all" * 40, F % 0: "We work.", F % 1: bad, style: "Calm.", NAME: "Owner Person",
               MAIL: "owner@acme.test"}, near={WEB: [{"source_id": 1, "value": "x", "names": ["Acme"]}]}).save()
    assert [batch.state(path) for path in (LEGAL, WEB, F % 0, F % 1, style, NAME, MAIL)] == [
        "saved", "not_saved", "saved", "not_saved", "saved", "saved", "saved"]
    assert batch.field(F % 1)["invalid_reason"]
    assert batch.settings().contract.msa_field_defaults.project_manager != "Owner Person"  # contract terms need a yes


@pytest.mark.parametrize(("there", "saved", "rest"), [(0, 10, "unsure"), (49, 1, "not_saved"), (50, 0, "not_saved")])
def test_facts_stay_within_both_limits(batch, there, saved, rest):
    batch.write("writer", facts=[f"Old {n}" for n in range(there)])
    batch.add({F % n: f"New {n}" for n in range(12)}).save().save()
    states = [batch.state(F % n) for n in range(12)]
    assert states == ["saved"] * saved + [rest] * (12 - saved) and len(batch.settings().writer.facts) == there + saved


def test_an_unchanged_contract_default_completes_the_step(batch):
    def done():
        steps = batch.client.get("/api/v1/setup/status").json()["steps"]
        return next(step["complete"] for step in steps if step["id"] == "contracts")

    path = "contracts.details.initial_term_months"
    batch.add({path: batch.settings().contract.msa_field_defaults.initial_term_months}).save()
    assert not done()
    batch.accept(path)
    assert done()
    batch.post("undo", paths=[path])
    assert not done()


def png():
    data = io.BytesIO()
    Image.new("RGB", (40, 20), "navy").save(data, "PNG")
    return data.getvalue()


def test_the_logo_survives_other_saves_but_not_another_logo(batch):
    field = ("logo", {"default_accept": False, "current": {"logo_light": None, "version": 1}})
    site = [{"id": 1, "kind": "url", "name": "acme.test", "state": "read"}]
    about = {"1": {"domain": "acme.test", "business": ["Acme"]}}
    batch.add({LOGO: field, LEGAL: "Acme LLC"}, logo=png(), sources=site, about=about).save()
    assert batch.state(LEGAL) == "saved" and batch.state(LOGO) == "guess"
    batch.accept(LOGO)
    assert batch.settings().identity.logo_light and batch.state(LOGO) == "saved"
    assert batch.post("undo", paths=[LOGO])["refused"] == [] and batch.settings().identity.logo_light is None


def test_all_the_rest_is_put_back_without_a_logo_that_is_no_longer_kept(batch):
    site = [{"id": 1, "kind": "url", "name": "acme.test", "state": "read"}]
    batch.add({LOGO: ("logo", {"current": {"logo_light": None, "version": 1}}), LEGAL: "Acme LLC"}, logo=png(), sources=site,
              about={"1": {"domain": "acme.test", "business": ["Acme"]}}).save()
    assert batch.state(LOGO) == "saved"
    batch.post("undo", all=True)
    assert batch.settings().identity.logo_light is None and batch.settings().identity.legal_name == ""
    batch.accept(LOGO, LEGAL)
    assert batch.settings().identity.legal_name == "Acme LLC" and batch.state(LOGO) == "skipped"


# ---- whose ----

FILE = [{"id": 1, "kind": "file", "name": "brochure.pdf", "state": "read"}]


def test_a_clients_document_gives_nothing_until_a_yes(batch):
    rated(batch).add({LEGAL: "Birch IT", NAME: "Jane Reed", F % 0: "We work.", S % 0: {"name": "Audits"}}, sources=FILE,
                     about={"1": {"business": ["Birch IT"]}}).save()
    assert {batch.state(path) for path in (LEGAL, NAME, F % 0, S % 0)} == {"whose"}
    batch.accept("source:1")
    assert [batch.state(path) for path in (LEGAL, NAME, F % 0, S % 0)] == ["saved", "whose", "saved", "saved"]


def test_no_to_a_source_leaves_out_what_only_it_says(batch):
    batch.add({F % 0: "We work."}, sources=FILE).save()
    batch.post("skip", paths=["source:1"])
    assert batch.save().state(F % 0) == "skipped"
    batch.accept("source:1")  # changed their mind
    assert batch.state(F % 0) == "saved"


def test_no_to_a_source_ends_its_dispute(batch):
    def sides(*values):
        return {"options": [{"value": value, "source_ids": [at]} for at, value in enumerate(values, 1)], "source_ids": [1, 2],
                "hold": "conflict"}

    ours = {"id": 1, "kind": "paste", "name": "Pasted text 1", "state": "read", "ours": True}
    batch.add({LEGAL: ("Acme LLC", sides("Acme LLC", "Birch LLC")), "proposal.visual_style": ("Dark", sides("Plain", "Dark"))},
              sources=[ours, {**FILE[0], "id": 2}]).save()
    # What the file says is no side while it waits for its own answer. What we say ourselves stands.
    assert batch.state(LEGAL) == "saved" and batch.settings().identity.legal_name == "Acme LLC"
    assert (batch.field("proposal.visual_style")["proposed"], batch.state("proposal.visual_style")) == ("Plain", "unsure")
    batch.post("skip", paths=["source:2"])
    assert batch.state(LEGAL) == "saved"
    field = batch.field("proposal.visual_style")
    assert (field["proposed"], field["hold"], field["options"]) == ("Plain", "unsure", [])
    batch.accept("source:2")  # changed their mind
    assert batch.state("proposal.visual_style") == "conflict" and len(batch.field("proposal.visual_style")["options"]) == 2
    # The other name is a question now too, and nothing is saved in its place until it has its answer.
    assert batch.state(LEGAL) == "conflict" and batch.settings().identity.legal_name != "Acme LLC"


def test_what_was_removed_can_be_put_back(batch):
    batch.add({S % 0: {"name": "Audits"}, S % 1: {"name": "Backups"}}).save()
    batch.post("skip", paths=[S % 1])
    assert [batch.state(S % at) for at in (0, 1)] == ["rate_needed", "skipped"]
    batch.accept(S % 1)  # one that waits for the rate
    assert batch.state(S % 1) == "rate_needed" and batch.services() == {}
    batch.accept(RATE, edits={RATE: 90})
    assert set(batch.services()) == {"Audits", "Backups"}
    batch.post("undo", paths=[S % 0])
    assert batch.state(S % 0) == "undone" and not batch.services()["Audits"].is_active
    batch.accept(S % 0)  # one that was saved
    assert batch.state(S % 0) == "saved" and all(row.is_active for row in batch.services().values()) and len(batch.services()) == 2


def test_a_skipped_rate_stays_skipped(batch):
    batch.add({S % 0: {"name": "Audits"}}).save()
    assert batch.state(RATE) == "rate_needed"
    batch.post("skip", paths=[RATE])
    assert batch.state(RATE) == "skipped" and batch.save().state(RATE) == "skipped" and batch.state(S % 0) == "rate_needed"


# ---- skip, undo, change, twice ----

def test_a_decision_stays_until_a_yes(batch):
    batch.add({F % 0: "We work.", F % 1: "We paint.", "facts.rules[0]": "Be brief."}).save()
    batch.post("undo", paths=[F % 0])
    batch.post("skip", paths=["facts.rules[0]", F % 1])
    batch.save().save()
    assert [batch.state(p) for p in (F % 0, F % 1, "facts.rules[0]")] == ["undone", "saved", "skipped"]
    assert batch.settings().writer.facts == ["We paint."]
    batch.accept(F % 0, "facts.rules[0]")
    batch.accept(F % 0)  # twice
    assert batch.settings().writer.facts == ["We paint.", "We work."] and batch.settings().writer.policies == ["Be brief."]


def test_undo_restores_only_what_nobody_changed(batch):
    batch.add({LEGAL: "Acme LLC", F % 0: "We work.", NAME: "Owner Person", MAIL: "owner@acme.test"}).save()
    before = batch.settings().identity
    assert before.signature.name == "Owner Person"
    batch.write("identity", legal_name="Acme GmbH")
    refused = batch.post("undo", paths=[LEGAL, F % 0, MAIL])["refused"]
    assert [(one["path"], one["message"]) for one in refused] == [(LEGAL, decide.CHANGED)]
    after = batch.settings()
    assert after.identity.legal_name == "Acme GmbH" and after.writer.facts == [] and after.identity.signature is None
    assert batch.state(NAME) == "undone" and batch.state(LEGAL) == "saved"


def test_a_saved_value_can_be_changed_and_one_undo_takes_it_back(batch):
    rated(batch).add({LEGAL: "Acme LLC", F % 0: "We work.", S % 0: {"name": "Audits"}, P % 0: WORK}).save()
    before = ""
    batch.accept(LEGAL, F % 0, S % 0, P % 0, edits={LEGAL: "Acme Inc", F % 0: "We play.", S % 0: {"name": "Checks"},
                                                 P % 0: {**WORK, "title": "Shop"}})
    now = batch.settings()
    assert (now.identity.legal_name, now.writer.facts, now.writer.past_performance[0].title) == ("Acme Inc", ["We play."], "Shop")
    assert list(batch.services()) == ["Checks"]
    assert batch.post("undo", paths=[LEGAL, F % 0, S % 0, P % 0])["refused"] == []
    now = batch.settings()
    assert (now.identity.legal_name, now.writer.facts, now.writer.past_performance) == (before, [], [])
    assert not batch.services()["Checks"].is_active
    batch.accept(S % 0)
    assert batch.services()["Checks"].is_active and len(batch.services()) == 1


def test_a_second_tab_works_on_what_the_first_one_left(batch, db_session, owner):
    batch.add({F % 0: "We work."})
    stale = db_session.get(SetupFill, batch.id)
    db_session.expunge(stale)
    batch.save()
    assert batch.post("undo", paths=[F % 0])["refused"] == []
    db_session.expire_all()
    decide.save_stated(db_session, stale, owner)
    assert batch.state(F % 0) == "undone" and batch.settings().writer.facts == []


def test_a_yes_checks_what_it_is_given(batch):
    batch.add({F % 0: "We work."}).save()
    batch.accept("facts.facts[7]", code=422)
    batch.post("apply", 422, accept=[F % 0], edits={LEGAL: "x"})
    batch.accept("source:9", code=422)
    batch.post("skip", 422, paths=["nothing"])


def test_a_member_and_a_read_that_is_not_done_are_refused(batch, signed_in, db_session):
    batch.add({F % 0: "We work."})
    row = db_session.get(SetupFill, batch.id)
    row.status = "running"
    db_session.commit()
    assert batch.client.post(f"{ROOT}/{batch.id}/save-stated").status_code == 409
    member = signed_in(person("member", CLIENT_ORG))
    assert member.post(f"{ROOT}/{batch.id}/apply", json={"accept": [F % 0]}).status_code == 403


# ---- after the review of 17-08: permissions, the owner's own words, and what goes with an item ----

ALLOW, OUTCOME = P % 0 + ".may_name_client", P % 0 + ".outcomes[0]"


def projects(batch):
    return {entry.title: entry for entry in batch.settings().writer.past_performance}


def test_undoing_a_permission_takes_back_every_text_that_names_the_client(batch):
    batch.add({P % 0: {**WORK, "may_name_client": True, "outcomes": ["Birch Market now has one network.", "Faster checkout."]}}).save()
    assert [batch.state(path) for path in (P % 0, ALLOW, OUTCOME)] == ["saved", "permission", "client_named"]
    batch.accept(ALLOW)
    assert batch.state(OUTCOME) == "saved" and "Birch Market now has one network." in projects(batch)["Shop network"].outcomes
    assert batch.post("undo", paths=[ALLOW])["refused"] == []
    entry = projects(batch)["Shop network"]
    assert not entry.may_name_client and entry.outcomes == ["Faster checkout."]
    assert [batch.state(path) for path in (P % 0, ALLOW, OUTCOME)] == ["saved", "undone", "client_named"]
    batch.accept(OUTCOME)  # the owner says yes to this text by itself, so it stays
    batch.accept(ALLOW)
    assert batch.post("undo", paths=[ALLOW])["refused"] == [] and batch.state(OUTCOME) == "saved"


def test_a_result_saved_inside_the_project_goes_with_the_permission_too(batch):
    batch.add({P % 0: ({**WORK, "summary": None, "may_name_client": True, "outcomes": ["Birch Market now has one network."]},
                       {"status": "invalid", "missing_fields": [{"field": "summary", "label": "Summary", "help": "x"}]})}).save()
    batch.accept(ALLOW)
    value = {**batch.field(P % 0)["proposed"], "summary": "A new network.", "outcomes": ["Birch Market now has one network."]}
    batch.accept(P % 0, edits={P % 0: value})
    assert projects(batch)["Shop network"].outcomes == ["Birch Market now has one network."]
    batch.post("undo", paths=[ALLOW])
    assert projects(batch)["Shop network"].outcomes == []
    assert "Birch Market now has one network." in [f["proposed"] for s in batch.client.get(f"{ROOT}/{batch.id}").json()["sections"]
                                                   for f in s["fields"] if f["hold"] == "client_named"]


def test_a_project_that_names_the_client_itself_is_undone_with_the_permission(batch):
    named = {**WORK, "summary": "A network for Birch Market.", "may_name_client": True, "outcomes": ["Birch Market is faster."]}
    batch.add({P % 0: named}).save()
    assert batch.state(P % 0) == "client_named"
    batch.accept(ALLOW)
    assert batch.state(P % 0) == batch.state(OUTCOME) == "saved"
    assert batch.post("undo", paths=[ALLOW])["refused"] == []
    assert not projects(batch) and [batch.state(path) for path in (P % 0, OUTCOME)] == ["client_named", "client_named"]
    batch.accept(ALLOW)
    assert batch.state(P % 0) == "saved"
    entries = [{**entry.model_dump(mode="json"), "tags": ["mine"]} for entry in batch.settings().writer.past_performance]
    batch.write("writer", past_performance=entries)
    refused, = batch.post("undo", paths=[ALLOW])["refused"]
    assert refused["message"] == decide.NAMED and projects(batch)["Shop network"].may_name_client


def test_a_permission_is_for_one_project_only(batch):
    second = {**WORK, "title": "Till repair", "summary": "Tills for Birch Market."}
    batch.write("commercial", default_billing_rate=90)
    batch.add({P % 0: {**WORK, "may_name_client": True, "summary": "A network for Birch Market."}, P % 1: second,
               F % 0: "Birch Market trusts us with every shop.",
               S % 0: {"name": "Managed IT", "description": "Built for Birch Market."}}).save()
    batch.accept(ALLOW)
    assert batch.state(P % 0) == "saved"
    assert [batch.state(path) for path in (P % 1, F % 0, S % 0 + ".description")] == ["client_named"] * 3
    # A permission that was there before a new read frees nothing in it either.
    batch.add({F % 0: "Birch Market trusts us with every shop.", P % 0: {**second, "title": "Birch Market tills"}}).save()
    assert batch.state(F % 0) == batch.state(P % 0) == "client_named"


def test_a_held_text_never_replaces_the_owners_own_words(batch):
    rated(batch).add({S % 0: {"name": "Managed IT", "description": "Help within 4 hours", "default_billing_rate": 150,
                              "deliverables": ["Backups", "24/7 help"]}}).save()
    text, rate = S % 0 + ".description", S % 0 + ".default_billing_rate"
    row = batch.services()["Managed IT"]
    row.description, row.default_billing_rate = "My own words", 120
    batch.session.add(row)
    batch.session.commit()
    batch.save()
    assert (batch.state(text), batch.field(text)["current"]) == ("replaces", "My own words")
    assert (batch.state(rate), batch.field(rate)["current"]) == ("replaces", 120)
    batch.accept(S % 0 + ".deliverables[1]")  # one more entry replaces nothing
    row = batch.services()["Managed IT"]
    assert row.description == "My own words" and "24/7 help" in row.default_deliverables_json
    batch.accept(text)
    assert batch.services()["Managed IT"].description == "Help within 4 hours"
    batch.post("undo", paths=[text])
    assert batch.services()["Managed IT"].description == "My own words"


def test_a_text_that_becomes_safe_is_not_saved_over_the_owners(batch):
    batch.add({P % 0: {**WORK, "outcomes": []}, P % 1: {**WORK, "title": "Till repair"}}).save()
    rated(batch).add({S % 0: {"name": "Managed IT", "description": "Made for Northwind"}}).save()
    row = batch.services()["Managed IT"]
    row.description = "My own words"
    batch.session.add(row)
    batch.session.commit()
    batch.write("identity", prepared_by="Northwind")  # now the name is the business's own
    batch.save()
    assert batch.state(S % 0 + ".description") == "replaces" and batch.services()["Managed IT"].description == "My own words"


def test_a_guess_adds_only_what_the_owner_left_empty(batch):
    rated(batch).add({S % 0: {"name": "Managed IT"}, S % 1: ({"name": "Managed IT", "description": "Guessed", "exclusions": ["Tills"]},
                                                             {"origin": "guess"}),
                      S % 2: ({"name": "Managed IT", "description": "Guessed too"}, {"origin": "guess"})}).save()
    row = batch.services()["Managed IT"]
    row.description = "My own words"
    batch.session.add(row)
    batch.session.commit()
    batch.accept(S % 1)
    row = batch.services()["Managed IT"]
    assert row.description == "My own words" and "Tills" in row.default_exclusions_json
    assert batch.accept(S % 2)["offerings"][-1]["message"] == decide.OWN_WORDS and batch.state(S % 2) == "skipped"


def test_a_yes_that_waited_for_the_rate_does_not_replace_a_service_made_meanwhile(batch):
    batch.add({S % 0: ({"name": "Managed IT", "description": "Read"}, {"origin": "guess"}),
               S % 1: ({"name": "Audits"}, {"origin": "guess"})}).save()
    batch.accept(S % 0, S % 1)
    other = Batch(batch.client, batch.session, batch.owner)
    rated(other).add({S % 0: {"name": "Managed IT", "description": "By hand"}}).save()
    batch.save()
    assert batch.services()["Managed IT"].description == "By hand" and "Audits" in batch.services()
    assert batch.state(S % 0) == "replaces"
    batch.accept(S % 0)
    assert batch.services()["Managed IT"].description == "Read"


def test_a_yes_to_a_source_reopens_only_what_was_left_out_for_its_sake(batch):
    sources = [{"id": 1, "kind": "file", "name": "a.pdf", "state": "read"}]
    facts = {F % 0: "We work in English.", F % 1: "We work in Salem.", "facts.rules[0]": "Be brief."}
    batch.add(facts, sources=sources).save()
    batch.post("skip", paths=[F % 0])
    batch.post("skip", paths=["source:1"])
    batch.accept("source:1")
    assert [batch.state(path) for path in facts] == ["skipped", "saved", "rule"]
    batch.add({**facts, F % 1: "We work in Boise."}, sources=sources).save()
    batch.post("skip", paths=[F % 0])
    batch.post("skip", all=True)
    batch.accept("source:1")
    assert [batch.state(path) for path in facts] == ["skipped", "saved", "rule"]


def test_a_yes_to_a_guess_is_no_yes_to_its_price_and_a_yes_to_a_replacement_is(batch):
    rated(batch).add({S % 0: {"name": "Managed IT"}}).save()
    table = [{"milestone": "Start", "estimate": 1200}]
    more = {"default_billing_rate": 150, "pricing_table": table}
    batch.add({S % 0: {"name": "Managed IT", "description": "New", **more}, S % 1: ({"name": "Audits", **more}, {"origin": "guess"}),
               P % 0: ({**WORK, "may_name_client": True}, {"origin": "guess"})}).save()
    assert [batch.state(path) for path in (S % 0, S % 1, P % 0)] == ["replaces", "guess", "guess"]
    for path in (S % 0, S % 1):
        assert batch.state(path + ".default_billing_rate") == batch.state(path + ".pricing_table") == "price"
        assert set(batch.field(path)["proposed"]) <= {"name", "description"}
    batch.accept(S % 0, S % 1, P % 0)
    rows = batch.services()
    # The card of a replacement shows the new prices, so they are saved with it. A guess still asks for each price.
    assert (rows["Managed IT"].description, rows["Managed IT"].default_billing_rate) == ("New", 150)
    assert json.loads(rows["Managed IT"].default_pricing_table_json) == table and rows["Audits"].default_billing_rate == 90
    assert not projects(batch)["Shop network"].may_name_client and batch.state(ALLOW) == "permission"
    batch.accept(S % 1 + ".default_billing_rate")
    assert batch.services()["Audits"].default_billing_rate == 150


def test_the_price_in_a_guess_about_a_stated_service_is_asked_at_that_service(batch):
    rated(batch).add({S % 0: {"name": "Managed IT"}, S % 1: ({"name": "Managed IT", "default_billing_rate": 150},
                                                             {"origin": "guess"})}).save()
    assert batch.field(S % 1) is None and batch.state(S % 0 + ".default_billing_rate") == "price"
    batch.accept(S % 0 + ".default_billing_rate")
    assert batch.services()["Managed IT"].default_billing_rate == 150


def test_the_details_of_an_item_go_and_come_back_with_it(batch):
    rated(batch).add({S % 0: {"name": "Managed IT", "description": "Help within 4 hours", "default_billing_rate": 150,
                              "deliverables": ["Backups", "24/7 help"]}}).save()
    text, rate, entry = (S % 0 + end for end in (".description", ".default_billing_rate", ".deliverables[1]"))
    batch.accept(text, rate)
    batch.post("undo", paths=[S % 0])
    assert [batch.state(path) for path in (S % 0, text, rate, entry)] == ["undone", "undone", "undone", "skipped"]
    assert "first" in batch.accept(entry, code=422)["detail"] and batch.state(entry) == "skipped"
    batch.accept(S % 0)
    row = batch.services()["Managed IT"]
    assert row.is_active and row.description == "Help within 4 hours"
    assert [batch.state(path) for path in (S % 0, text, entry)] == ["saved", "saved", "commitment"]
    assert row.default_billing_rate == 90 and batch.state(rate) == "price"  # a price of its own needs its yes again
    assert batch.post("undo", paths=[text])["refused"] == [] and not batch.services()["Managed IT"].description


def test_a_permission_is_asked_again_when_its_project_comes_back(batch):
    batch.add({P % 0: {**WORK, "may_name_client": True, "outcomes": ["Birch Market is faster."]}}).save()
    batch.accept(ALLOW)
    batch.post("undo", paths=[P % 0])
    assert [batch.state(path) for path in (P % 0, ALLOW, OUTCOME)] == ["undone"] * 3 and not projects(batch)
    batch.accept(P % 0)
    entry = projects(batch)["Shop network"]
    assert (entry.may_name_client, entry.outcomes) == (False, []) and batch.state(ALLOW) == "permission"
    assert batch.state(OUTCOME) == "client_named"


def test_a_detail_accepted_together_with_its_item_is_in_it(batch):
    batch.add({S % 0: ({"name": "Audits", "default_billing_rate": 150}, {"origin": "guess"}),
               P % 0: {**WORK, "summary": "A network for Birch Market.", "may_name_client": True}}).save()
    batch.accept(S % 0, S % 0 + ".default_billing_rate", P % 0, ALLOW)
    assert batch.services()["Audits"].default_billing_rate == 150 and projects(batch)["Shop network"].may_name_client
    batch.add({S % 0: {"name": "Backups", "description": "Help within 4 hours"}}).save()
    batch.post("skip", paths=[S % 0])
    assert batch.state(S % 0 + ".description") == "skipped"
    assert "first" in batch.accept(S % 0 + ".description", code=422)["detail"]


def test_odd_edits_are_refused_with_a_sentence(batch):
    rated(batch).add({P % 0: WORK, S % 0: {"name": "Managed IT", "deliverables": ["Backups", "24/7 help"]}}).save()
    for edit in ({"title": 5}, {"name": "Ok"}):
        assert batch.accept(P % 0, edits={P % 0: edit})["past_performance"][-1]["status"] == "refused"
    assert batch.accept(S % 0, edits={S % 0: {"name": 5}})["offerings"][-1]["status"] == "refused"
    promise = S % 0 + ".deliverables[1]"
    for edit in ([], "", 5, {}):
        batch.accept(promise, code=422, edits={promise: edit})
    batch.accept(promise, edits={promise: "Help\u200b desk"})
    assert "Help desk" in batch.services()["Managed IT"].default_deliverables_json
    assert projects(batch)["Shop network"].summary == "A new network."


# ---- a rate of 0: proposals do not show prices (17-10, D) ----

def test_typing_0_answers_the_rate_and_saves_what_waits_at_0(batch):
    batch.add({S % 0: {"name": "Managed IT"}}).save()
    assert batch.state(RATE) == "rate_needed"
    batch.accept(RATE, edits={RATE: 0})
    assert batch.settings().commercial.default_billing_rate == 0 and batch.state(RATE) == "saved"
    assert batch.services()["Managed IT"].default_billing_rate == 0 and batch.state(S % 0) == "saved"
    status = batch.client.get("/api/v1/setup/status").json()
    assert "Hourly rate" not in next(step for step in status["steps"] if step["id"] == "services")["missing"]
    assert batch.accept(RATE, edits={RATE: -1})["groups"][0]["status"] == "refused"
    batch.add({S % 0: {"name": "Audits"}}).save()
    assert batch.field(RATE) is None and batch.services()["Audits"].default_billing_rate == 0


def test_a_0_found_in_a_source_is_never_saved_without_a_yes(batch):
    batch.add({RATE: 0}).save()
    assert batch.state(RATE) == "price" and batch.settings().commercial.default_billing_rate is None
    rated(batch).add({S % 0: {"name": "Managed IT", "default_billing_rate": 0}}).save()
    detail = S % 0 + ".default_billing_rate"
    assert batch.state(detail) == "price" and batch.services()["Managed IT"].default_billing_rate == 90
    batch.accept(detail)
    assert batch.services()["Managed IT"].default_billing_rate == 0
    batch.post("undo", paths=[detail])
    assert batch.services()["Managed IT"].default_billing_rate == 90


# ---- the kind of work, and the planning method that comes with it (17-16, 6.1 item 1) ----

KIND, METHOD, FORMAL = (f"proposal.defaults.{key}" for key in ("document_profile", "bidding_methodology", "proposal_template"))


def chosen(batch):
    defaults = batch.settings().document_defaults
    return defaults.document_profile, defaults.bidding_methodology


def test_a_kind_of_work_waits_for_one_yes_that_saves_its_method_too(batch):
    batch.add({KIND: "software_development", METHOD: "bottom_up", FORMAL: "gov"}).save()
    assert [batch.state(path) for path in (KIND, METHOD, FORMAL)] == ["unsure"] * 3 and chosen(batch) == ("general", "sfp")
    assert batch.field(METHOD)["proposed"] == "story_points"  # it follows the kind, whatever a source says
    batch.accept(KIND)
    assert chosen(batch) == ("software_development", "story_points") and batch.state(METHOD) == "saved"
    batch.post("undo", paths=[KIND])
    assert chosen(batch) == ("general", "sfp") and batch.state(METHOD) == "undone"


def test_another_kind_is_chosen_on_the_card_and_a_skip_leaves_both(batch):
    batch.add({KIND: ("msp", {"options": [{"value": "msp", "source_ids": [1]}, {"value": "agency", "source_ids": [1]}]})}).save()
    assert batch.state(KIND) == "conflict"
    batch.accept(KIND, code=422, edits={KIND: "gov"})
    batch.accept(KIND, edits={KIND: "software_development"})
    assert chosen(batch) == ("software_development", "story_points")
    batch.id = None
    batch.add({KIND: "msp", METHOD: "sfp"}).post("skip", paths=[KIND])
    assert (batch.state(KIND), batch.state(METHOD)) == ("skipped", "skipped")
    assert chosen(batch) == ("software_development", "story_points")


def test_a_kind_we_do_not_have_is_said_and_one_we_have_can_be_chosen_instead(batch):
    unknown = {"status": "invalid", "invalid_reason": kinds.NOT_YET, "default_accept": False}
    batch.add({KIND: ("gov", unknown)}).save()
    assert batch.state(KIND) == "not_saved" and batch.field(KIND)["invalid_reason"] == kinds.NOT_YET
    batch.accept(KIND, edits={KIND: "agency"})
    assert chosen(batch) == ("agency", "sfp") and batch.field(KIND)["status"] == "empty"


# ---- a rate that is given somewhere else ----

def _patch_rate(batch, rate):
    now = batch.client.get("/api/v1/settings").json()
    answer = batch.client.patch("/api/v1/settings/commercial", headers={"If-Match": str(now["version"])},
                                json={**now["settings"]["commercial"], "default_billing_rate": rate})
    assert answer.status_code == 200, answer.text
    # The version in the answer is the one that the next change starts from, also when a project got its service.
    assert answer.json()["version"] == batch.client.get("/api/v1/settings").json()["version"]
    return answer.json()


def _answer_rate(batch, rate):
    review = batch.client.post("/api/v1/setup/interview/answer", json={"section": "services", "text": f"${rate} an hour"}).json()
    assert batch.client.post(f"{ROOT}/{review['id']}/apply", json={"accept": [RATE]}).status_code == 200


@pytest.mark.parametrize(("give", "rate"), [(_patch_rate, 80), (_patch_rate, 0), (_answer_rate, 80), (_answer_rate, 0)])
def test_a_rate_given_anywhere_saves_what_waited_for_it_once(batch, give, rate):
    batch.add({S % 0: {"name": "Managed IT"}, S % 1: {"name": "Audits"}, S % 2: ({"name": "Backups"}, {"origin": "guess"}),
               S % 3: ({"name": "Phones"}, {"origin": "guess"}), P % 0: {**WORK, "offerings": ["Managed IT"]}}).save()
    batch.post("skip", paths=[S % 1])
    batch.accept(S % 2)
    assert not batch.services()
    give(batch, rate)
    assert {name: row.default_billing_rate for name, row in batch.services().items()} == {"Managed IT": rate, "Backups": rate}
    assert [batch.state(S % at) for at in range(4)] == ["saved", "skipped", "saved", "guess"]
    assert batch.settings().writer.past_performance[0].offerings == [batch.services()["Managed IT"].offering_key]
    give(batch, 120)
    batch.save()
    assert {name: row.default_billing_rate for name, row in batch.services().items()} == {"Managed IT": rate, "Backups": rate}


def test_only_what_waited_is_saved_and_a_failure_never_loses_the_rate(batch, monkeypatch):
    batch.add({S % 0: {"name": "Managed IT"}, F % 0: "We work."})  # nobody opened this read yet
    settings = _patch_rate(batch, 80)
    assert settings["settings"]["commercial"]["default_billing_rate"] == 80
    assert not batch.services() and batch.settings().writer.facts == []
    batch.save()
    assert list(batch.services()) == ["Managed IT"]
    batch.write("commercial", default_billing_rate=None)
    batch.add({S % 0: {"name": "Audits"}}).save()
    with monkeypatch.context() as broken:
        broken.setattr(decide._Work, "write", lambda *_, **__: 1 / 0)
        assert _patch_rate(batch, 90)["settings"]["commercial"]["default_billing_rate"] == 90
    assert batch.settings().commercial.default_billing_rate == 90 and batch.state(S % 0) == "rate_needed"


# ---- price lists: one question for a list, not one for each service ----

LISTS = [{"id": at, "kind": "file", "name": f"{name}.pdf", "state": "read", "ours": True} for at, name in ((1, "a"), (2, "b"), (3, "c"))]
FIVE = ("Backups", "Phones", "Networks", "Audits", "Training")


def _table(price):
    return [{"milestone": "Start", "estimate": price}, {"milestone": "Finish", "estimate": price * 2}]


def _questions(batch):
    return batch.client.get(f"{ROOT}/{batch.id}").json()["price_questions"]


def test_three_lists_for_named_groups_of_clients_are_three_questions(batch):
    values = {S % (5 * at + one): ({"name": f"{name} ({group})", "pricing_table": _table(100 * (at + 1))}, {"source_ids": [at + 1]})
              for at, group in enumerate(("dentists", "schools", "shops")) for one, name in enumerate(FIVE)}
    rated(batch).add({**values, KIND: "msp"}, sources=LISTS).save()
    first, second, third = _questions(batch)
    assert [(q["lists"][0]["source_id"], q["lists"][0]["prices"], len(q["lists"]), len(q["paths"])) for q in (first, second, third)] == [
        (1, 10, 1, 5), (2, 10, 1, 5), (3, 10, 1, 5)]
    batch.accept(*first["paths"], edits=first["lists"][0]["edits"])
    assert batch.services()["Audits (dentists)"].default_pricing_table_json.count("100") == 1
    batch.post("skip", paths=second["paths"])
    assert _questions(batch) == [third] and batch.state(KIND) == "unsure"
    assert batch.services()["Audits (schools)"].default_pricing_table_json in (None, "", "[]")


def test_three_lists_that_disagree_are_one_choice_and_are_never_mixed(batch):
    def sides(*at):
        return [{"value": {"pricing_table": _table(100 * key)}, "source_ids": [key]} for key in at]

    values = {S % at: ({"name": name}, {"options": sides(1, 2, 3), "hold": "conflict", "source_ids": [1, 2, 3]})
              for at, name in enumerate(FIVE)}
    values[S % 5] = ({"name": "Repairs", "pricing_table": _table(900)}, {"source_ids": [2]})
    values[S % 6] = ({"name": "Moves", "default_billing_rate": 70}, {"source_ids": [1, 2]})  # they agree on this one
    rated(batch).add(values, sources=LISTS).save()
    question, = _questions(batch)
    assert [(one["source_id"], one["prices"], len(one["paths"]), len(one["edits"])) for one in question["lists"]] == [
        (1, 10, 5, 5), (2, 13, 7, 5), (3, 10, 5, 5)]
    assert len(question["paths"]) == 7
    chosen_list = question["lists"][2]
    batch.accept(*chosen_list["paths"], edits=chosen_list["edits"])
    assert all('"estimate": 300' in batch.services()[name].default_pricing_table_json for name in FIVE)
    left, = _questions(batch)
    assert [(one["source_id"], one["prices"]) for one in left["lists"]] == [(2, 3)] and len(left["paths"]) == 2
    batch.post("skip", paths=left["paths"])
    assert _questions(batch) == []


def test_a_list_says_what_it_replaces_and_waits_for_the_question_whose_it_is(batch):
    rated(batch).add({S % 0: {"name": "Backups", "default_billing_rate": 150}}).save()
    row = batch.services()["Backups"]
    row.default_billing_rate = 120
    batch.session.add(row)
    batch.session.commit()
    batch.save()
    assert [one["replaces"] for one in _questions(batch)[0]["lists"]] == [1]
    batch.add({S % 0: {"name": "Phones", "default_billing_rate": 150}}, sources=[{**LISTS[0], "ours": False}],
              about={"1": {"domain": None, "structured": False, "business": ["Birch IT"]}}).save()
    assert batch.state(S % 0) == "whose" and _questions(batch) == []


# ---- what the last reviews found ----

def test_a_yes_before_anything_was_saved_is_no_yes_to_a_price_or_a_permission(batch):
    """The page saves what is safe first. A client that does not gets no more with its yes."""
    rated(batch).add({S % 0: {"name": "Care", "description": "Free audits for a year", "default_billing_rate": 150,
                              "deliverables": ["Backups", "24/7 help"]}, P % 0: {**WORK, "may_name_client": True}})
    batch.accept(S % 0, P % 0)
    row, project = batch.services()["Care"], batch.settings().writer.past_performance[0]
    assert row.default_billing_rate == 90 and "24/7" not in row.default_deliverables_json and "Free" not in (row.description or "")
    assert project.title == "Shop network" and not project.may_name_client
    assert [batch.state(path) for path in (S % 0 + ".default_billing_rate", S % 0 + ".description", P % 0 + ".may_name_client")] == [
        "price", "commitment", "permission"]


def test_undoing_a_permission_takes_back_a_name_written_as_one_word_too(batch):
    batch.add({P % 0: {**WORK, "may_name_client": True, "outcomes": ["birchmarket.example is faster", "It opened on time"]}}).save()
    assert batch.settings().writer.past_performance[0].outcomes == ["It opened on time"]
    batch.accept(P % 0 + ".may_name_client")
    assert len(batch.settings().writer.past_performance[0].outcomes) == 2
    assert batch.post("undo", paths=[P % 0 + ".may_name_client"])["refused"] == []
    assert batch.settings().writer.past_performance[0].outcomes == ["It opened on time"]


def _named(*ids):
    return [{"id": at, "kind": "file", "name": f"{at}.pdf", "state": "read"} for at in ids]


def test_a_no_to_a_source_takes_back_what_was_saved_from_it_without_a_yes(batch):
    about = {"1": {"business": ["Acme"]}, "2": {"business": ["Acme"]}}
    rated(batch).add({F % 0: "We work in Salem.", F % 1: ("We work in teams.", {"source_ids": [1, 2]}), F % 2: "Reviews cost $90.",
                      F % 3: "We work in Boise.", S % 0: {"name": "Audits", "deliverables": ["Report"], "default_billing_rate": 150},
                      P % 0: WORK, "proposal.visual_style": "Calm."}, sources=_named(1, 2), about=about).save()
    batch.accept(F % 2)
    facts = batch.settings().writer.facts
    batch.write("writer", facts=["We work in Boise and Nampa." if fact == "We work in Boise." else fact for fact in facts])
    batch.post("skip", paths=["source:1"])
    now = batch.settings()
    # A yes stays, and so do what another source says too and what the owner has changed since.
    assert sorted(now.writer.facts) == ["Reviews cost $90.", "We work in Boise and Nampa.", "We work in teams."]
    assert now.writer.past_performance == [] and now.visuals.style_prompt != "Calm." and not batch.services()["Audits"].is_active
    gone = (F % 0, S % 0, P % 0, "proposal.visual_style")
    assert {batch.state(path) for path in gone} == {"skipped"} and {batch.field(path)["hold"] for path in gone} == {"whose"}
    assert batch.field(S % 0 + ".default_billing_rate") is None  # it comes after a yes to its service
    batch.accept("source:1")  # changed their mind
    now = batch.settings()
    assert "We work in Salem." in now.writer.facts and now.visuals.style_prompt == "Calm."
    # A service or a project is never saved by itself again. It is one question, with all that the file says.
    assert now.writer.past_performance == [] and not batch.services()["Audits"].is_active
    assert batch.state(S % 0) == batch.state(P % 0) == "unsure" and batch.field(S % 0)["proposed"]["deliverables"] == ["Report"]
    batch.accept(S % 0, P % 0)
    row = batch.services()["Audits"]
    assert len(batch.settings().writer.past_performance) == 1 and row.is_active and row.default_billing_rate == 90
    assert batch.state(S % 0 + ".default_billing_rate") == "price"


def test_a_no_leaves_a_question_where_the_other_source_is_not_known_either(batch):
    batch.add({F % 0: ("We work in Salem.", {"source_ids": [1, 2]})}, sources=_named(1, 2), about={"1": {"business": ["Acme"]}}).save()
    assert batch.state(F % 0) == "saved"
    batch.post("skip", paths=["source:1"])
    assert batch.state(F % 0) == "whose" and batch.settings().writer.facts == []


def test_a_service_changed_since_a_no_is_not_written_over_by_a_later_yes(batch):
    rated(batch).add({S % 0: {"name": "Audits", "description": "Read"}}, sources=_named(1), about={"1": {"business": ["Acme"]}}).save()
    batch.post("skip", paths=["source:1"])
    row = batch.services()["Audits"]
    row.description = "Written by hand"
    batch.session.add(row)
    batch.session.commit()
    batch.accept("source:1")
    assert batch.services()["Audits"].description == "Written by hand" and batch.state(S % 0) == "replaces"


def test_what_waits_in_a_batch_is_never_part_of_a_yes_to_everything(batch):
    """An assistant that is told "all" leaves out each row that says so (mcp-server, tools/setup.py)."""
    about = {"2": {"business": ["Birch IT"]}}
    sources = [{"id": 1, "kind": "paste", "name": "Pasted text 1", "state": "read", "ours": True}, *_named(2)]
    values = {F % 0: "We work.", F % 1: ("We bake.", {"source_ids": [2]}), F % 2: ("We sing.", {"origin": "guess"}),
              F % 3: "Work done for Northwind", "facts.rules[0]": "Be brief.", F % 4: "We rest.", S % 0: {"name": "Audits"}}
    batch.add(values, sources=sources, about=about)
    assert all(batch.field(path).get("own_yes") for path in values)  # nothing is looked at yet
    batch.save().post("skip", paths=[F % 2])
    assert {path for path in values if not batch.field(path).get("own_yes")} == {F % 0, F % 4, S % 0}


def test_a_rate_given_while_a_newer_read_runs_saves_what_waited(batch, db_session):
    batch.add({S % 0: {"name": "Audits"}}).save()
    first = batch.id
    batch.add({F % 0: "We work."})
    row = db_session.get(SetupFill, batch.id)
    row.status = "running"
    db_session.add(row)
    db_session.commit()
    _patch_rate(batch, 80)
    assert list(batch.services()) == ["Audits"]
    batch.id = first
    assert batch.state(S % 0) == "saved"


def test_a_kind_of_a_template_that_is_not_there_is_refused_at_once(batch):
    batch.add({kinds.KIND: "msp"}).save()
    answer = batch.accept(kinds.KIND, code=422, edits={kinds.KIND: "ws_nonexistent"})
    assert answer["detail"] == kinds.NOT_YET and batch.settings().document_defaults.document_profile == "general"
    batch.add({kinds.KIND: "ws_nonexistent"}).save()
    batch.accept(kinds.KIND, code=422)


def test_price_lists_that_name_nobody_become_one_choice_or_move_to_the_next(batch):
    def read():
        rows = [Finding(path="services.offerings", value={"name": "Backups", "default_billing_rate": rate}, source_ids=[at],
                        confidence="high", evidence=f"{rate}") for at, rate in ((1, 90), (2, 110), (3, 130))]
        one, = combine(rows, set())
        batch.add({S % 0: (one.value, {"source_ids": one.source_ids, "hold": one.hold,
                                       "options": [side.model_dump() for side in one.options]})}, sources=_named(1, 2, 3)).save()

    rate = S % 0 + ".default_billing_rate"
    rated(batch, 50)
    read()
    assert batch.state(S % 0) == batch.state(rate) == "whose"
    batch.accept("source:1")
    question, = _questions(batch)  # the prices of the other two come with their own yes
    assert [one["paths"] for one in question["lists"]] == [[rate]] and batch.field(rate)["proposed"] == 90 and batch.state(S % 0) == "saved"
    batch.accept("source:2", "source:3")
    question, = _questions(batch)
    assert [one["edits"][rate] for one in question["lists"]] == [90, 110, 130]
    batch.post("undo", paths=[S % 0])
    batch.session.delete(batch.services()["Backups"])
    batch.session.commit()
    read()
    batch.post("skip", paths=["source:1"])
    assert batch.state(S % 0) == "whose" and [side["value"] for side in batch.field(rate)["options"]] == [110, 130]
    batch.post("skip", paths=["source:2"])
    batch.accept("source:3")
    assert batch.state(S % 0) == "unsure"  # after a no to a file that names it, only a yes to it saves it
    batch.accept(S % 0)
    assert batch.state(S % 0) == "saved" and batch.state(rate) == "price" and batch.field(rate)["proposed"] == 130


def test_a_price_that_only_an_unclear_source_gives_waits_for_that_source(batch):
    rows = [Finding(path="services.offerings", value=value, source_ids=[at], confidence="high", evidence="x")
            for at, value in ((1, {"name": "Backups"}), (2, {"name": "Backups", "default_billing_rate": 110}))]
    one, = combine(rows, set())
    rated(batch, 50).add({S % 0: (one.value, {"source_ids": one.source_ids, "hold": one.hold, "options": [
        side.model_dump() for side in one.options]})}, sources=_named(1, 2)).save()
    batch.accept("source:1")
    assert batch.services()["Backups"].default_billing_rate == 50 and batch.state(S % 0 + ".default_billing_rate") == "whose"
    batch.accept("source:2")
    assert batch.state(S % 0 + ".default_billing_rate") == "price"


def test_a_yes_to_a_file_that_names_two_companies_makes_neither_of_them_ours(batch):
    sides = {"options": [{"value": value, "source_ids": [1]} for value in ("Harbor Lane LLC", "Birch IT")], "hold": "conflict"}
    batch.add({LEGAL: ("Harbor Lane LLC", sides), F % 0: "We work.", F % 1: ("We bake.", {"source_ids": [2]})}, sources=_named(1, 2),
              about={"1": {"business": ["Harbor Lane LLC", "Birch IT"]}, "2": {"business": ["Birch IT"]}}).save()
    batch.accept("source:1")
    assert [batch.state(path) for path in (LEGAL, F % 0, F % 1)] == ["conflict", "saved", "whose"]


@pytest.mark.parametrize("given", ["Harbor Lane LLC", "Harbor Lane", "HARBOR LANE LLC", "Harbor Lane, L.L.C.", "Harbor Lane Ltd",
                                   "The Harbor Lane"])
def test_a_disputed_name_is_not_trusted_in_another_spelling_either(batch, given):
    sides = {"options": [{"value": value, "source_ids": [1]} for value in ("Harbor Lane LLC", "Birch IT")], "hold": "conflict"}
    batch.add({LEGAL: ("Harbor Lane LLC", sides), F % 0: "We work.", F % 1: ("We bake.", {"source_ids": [2]}),
               F % 2: ("We bill.", {"source_ids": [3]})}, sources=_named(1, 2, 3),
              about={"1": {"business": [given, "Birch IT", "Harbor Lane IT Services Inc."]}, "2": {"business": ["Harbor Lane LLC"]},
                     "3": {"business": ["Harbor Lane IT Services Inc."]}})  # nobody was asked about 2 and 3 yet
    batch.accept("source:1")
    # The third name is another company's as far as anyone can tell, and nobody disputes it. The yes is for its own file all the same.
    assert [batch.state(path) for path in (LEGAL, F % 0, F % 1, F % 2)] == ["conflict", "saved", "whose", "whose"]


@pytest.mark.parametrize("given", ["Harbor Lane Technology LLC", "HARBOR LANE TECHNOLOGY, L.L.C."])
def test_a_file_that_gives_the_saved_legal_name_as_it_is_is_ours(batch, given):
    batch.write("identity", legal_name="Harbor Lane Technology LLC")
    batch.add({F % 0: "We work."}, sources=FILE, about={"1": {"business": [given]}}).save()
    assert batch.state(F % 0) == "saved"


@pytest.mark.parametrize("written, wanted", [({"Harbor Lane": True, "Birch IT": False}, "whose"), (None, "whose"),
                                             ({"Harbor Lane": False, "Birch IT": True}, "saved")])
def test_a_file_that_is_written_to_a_name_confirmed_later_is_not_ours(batch, written, wanted):
    batch.add({F % 0: "We work."}, sources=FILE, about={"1": {"business": ["Harbor Lane LLC"], "written_to": written}})
    batch.write("identity", legal_name="Harbor Lane LLC")
    batch.save()
    assert batch.state(F % 0) == wanted


@pytest.mark.parametrize("asked", [True, False])
def test_a_yes_to_one_file_is_no_yes_to_the_next_one_with_that_name(batch, asked):
    """Whether the owner was asked about the other one already or not: each file has its own answer (17-50, 2)."""
    about = {key: {"business": ["Harbor Lane Technology LLC"]} for key in ("1", "2")}
    batch.add({F % 0: "We work.", F % 1: ("We bake.", {"source_ids": [2]})}, sources=_named(1, 2), about=about)
    if asked:
        batch.save()
        assert [batch.state(path) for path in (F % 0, F % 1)] == ["whose", "whose"]
    batch.accept("source:1")
    assert [batch.state(path) for path in (F % 0, F % 1)] == ["saved", "whose"]


@pytest.mark.parametrize("kind", ["file", "url"])
def test_nothing_of_a_source_is_saved_while_it_is_asked_whose_it_is(batch, kind):
    """One detail that may be another business's opens the question. The card says that nothing is saved until the answer."""
    sources = [{"id": 1, "kind": "paste", "name": "Pasted text 1", "state": "read", "ours": True},
               {"id": 2, "kind": kind, "name": "two", "state": "read", "ours": kind == "url"}]
    values = {LEGAL: "Birch IT Ltd", F % 0: "We work.", F % 1: "It costs $90.", S % 0: {"name": "Audits", "default_billing_rate": 150},
              P % 0: WORK, "proposal.visual_style": "Calm."}
    batch_values = {path: (value, {"source_ids": [2]}) for path, value in values.items()} | {F % 2: ("We rest.", {"source_ids": [1, 2]})}
    rated(batch).add(batch_values, sources=sources, about={"2": {"business": ["Acme"] if kind == "file" else []}}).save()
    assert {path: batch.state(path) for path in values} == dict.fromkeys(values, "whose")
    assert batch.state(S % 0 + ".default_billing_rate") == "whose"
    assert batch.state(F % 2) == "saved" and batch.settings().writer.facts == ["We rest."] and batch.services() == {}
    batch.accept(F % 0, code=422)  # no card offers it
    assert batch.settings().writer.facts == ["We rest."] and batch.state(P % 0) == "whose"
    batch.accept("source:2")
    assert {path: batch.state(path) for path in values} == dict.fromkeys(values, "saved") | {F % 1: "price"}
    assert batch.state(S % 0 + ".default_billing_rate") == "price"


def test_a_no_while_everything_of_a_file_waits_leaves_it_all_out(batch):
    batch.add({LEGAL: "Birch IT Ltd", F % 0: "We work."}, sources=FILE, about={"1": {"business": ["Acme"]}}).save()
    batch.post("skip", paths=["source:1"])
    assert batch.state(LEGAL) == batch.state(F % 0) == "skipped" and batch.settings().writer.facts == []


def test_a_promise_beside_a_price_is_told_too(batch):
    both = "$99 per user per month, with 1-hour response, 24/7, and a money-back guarantee"
    table = [{"milestone": "Start", "scope": "Results guaranteed", "estimate": 90}]
    batch.add({F % 0: both, F % 1: "Reviews cost $90.", F % 2: "Results guaranteed", S % 0: {"name": "Audits", "pricing_table": table}}).save()
    warned = "This also holds a promise or an offer. If you save it, it could go into every proposal. Save it only if you always keep it."
    assert [(batch.state(path), batch.field(path)["note"]) for path in (F % 0, F % 1, F % 2, S % 0 + ".pricing_table")] == [
        ("price", warned), ("price", None), ("commitment", None), ("price", warned)]
    batch.accept(F % 0)
    assert batch.field(F % 0)["note"] is None and batch.settings().writer.facts == [both]


def test_undoing_a_detail_leaves_no_copy_of_it_in_the_facts(batch):
    """Reads from before 17-18 hold such copies. One that a person said yes to, or that was there before, stays."""
    batch.write("writer", facts=["Acme LLC."])
    rated(batch).add({LEGAL: "Acme LLC", NAME: "Owner Person", MAIL: "owner@acme.test", S % 0: {"name": "Audits"}, S % 1: {"name": "Backups"},
                      F % 0: "The legal name is Acme LLC", F % 1: "Owner Person", F % 2: "We offer audits and backups",
                      F % 3: "We offer backups", F % 4: "Audits since 2014", F % 5: "Acme LLC.", F % 6: ("Audits by Acme", {"confidence": "low"})}).save()
    batch.accept(F % 6)
    assert len(batch.settings().writer.facts) == 7
    batch.post("undo", paths=[LEGAL, NAME, S % 0])
    assert batch.settings().writer.facts == ["Acme LLC.", "We offer backups", "Audits since 2014", "Audits by Acme"]
    assert [batch.state(F % at) for at in (0, 1, 2, 3, 6)] == ["undone", "undone", "undone", "saved", "saved"]
