# ruff: noqa: F811 -- pytest fixtures
"""What a batch saves without a yes, and how a value is accepted, skipped and undone (17-08, 5.2 to 5.4)."""
import io
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.core import auth
from app.models import Campaign, SetupFill
from app.schemas.setup_fill import SetupFieldRead
from app.services import settings_store
from app.services.setup_fill import decide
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
        """values: {path: value or (value, {field: ...})}. One pasted source unless said otherwise."""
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
                            "sections": list(sections.values()), "about": about or {}, "near": near or {}, "reads": 1,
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


# ---- whose ----

FILE = [{"id": 1, "kind": "file", "name": "brochure.pdf", "state": "read"}]


def test_a_clients_document_gives_nothing_until_a_yes(batch):
    rated(batch).add({LEGAL: "Birch IT", NAME: "Jane Reed", F % 0: "We work.", S % 0: {"name": "Audits"}}, sources=FILE,
                     about={"1": {"business": ["Birch IT"], "mentions": ["Birch IT"]}}).save()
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
    assert batch.state(LEGAL) == batch.state("proposal.visual_style") == "conflict"
    batch.post("skip", paths=["source:2"])
    assert batch.state(LEGAL) == "saved" and batch.settings().identity.legal_name == "Acme LLC"
    field = batch.field("proposal.visual_style")
    assert (field["proposed"], field["hold"], field["options"]) == ("Plain", "unsure", [])
    batch.accept("source:2")  # changed their mind
    assert batch.state("proposal.visual_style") == "conflict" and len(batch.field("proposal.visual_style")["options"]) == 2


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
