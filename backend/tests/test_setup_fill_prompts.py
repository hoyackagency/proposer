# ruff: noqa: F811 -- fixture names are also test parameters
import csv
import json
from io import StringIO

import pytest

from app.schemas.setup_fill import SetupDocument
from app.services.setup_fill import prompts, sections
from tests.settings_fixtures import http, person, signed_in  # noqa: F401

ROOT = "/api/v1/setup"


def test_identity_prompt_is_ready_to_copy(http):
    response = http.get(ROOT + "/prompts", params={"scope": "section:business.identity"})
    assert response.status_code == 200
    data = response.json()
    assert data["scope"] == "section:business.identity"
    assert data["filename"] == "setup-prompt-business-identity.md"
    md = data["markdown"]
    for phrase in ("interview me", "use what you know", "never invent", "leave out", "prepared_by", "legal_name", "colors"):
        assert phrase in md.lower()
    assert "offerings" not in md and "billing_rate" not in md


def test_field_guide_says_what_an_item_needs_only_where_it_applies():
    work = prompts.field_guide("section:experience.past_performance")
    assert "- `client_type` — The kind of client the work was for, in a few words and without the client's name" in work
    for field in ("title", "client_type", "summary"):
        line = next(line for line in work.splitlines() if line.startswith(f"- `{field}`"))
        assert line.endswith("Required")
    # The assistant reads text it cannot ask about, so its guide says what to do when the text does not say.
    reading = prompts.field_guide("section:experience.past_performance", reading=True)
    assert "city council. Leave it out when the text gives no hint" in reading and "city council. Required" not in reading
    assert reading.replace("Leave it out when the text gives no hint", "Required") == work
    # A past project is printed through its text, so only client_name may hold the client's name.
    for field in ("title", "summary", "outcomes"):
        assert "without the client's name" in next(line for line in work.splitlines() if line.startswith(f"- `{field}`"))
    assert "- `client_name` — The client's name, only when the text gives it. Put the name nowhere else" in work
    assert "- `name` — The name the source gives the service. Required" in prompts.field_guide("section:services.offerings")
    # The same field name in another section keeps its own meaning.
    assert "- `title` — Title" in prompts.field_guide("section:contracts.library")
    assert "- `title` — Title" in prompts.field_guide("section:account.person")
    assert "The kind of client" in prompts.render("step:experience")


@pytest.mark.parametrize("scope", ["section:nope", "step:offers", "foo", ""])
def test_invalid_scope_lists_choices(http, scope):
    response = http.get(ROOT + "/prompts", params={"scope": scope})
    assert response.status_code == 422
    assert "section:account.person" in response.text and "master" in response.text


@pytest.mark.parametrize("scope", sections.SCOPES)
def test_every_example_is_valid_scoped_and_safe_to_share(scope):
    md = prompts.render(scope)
    for word in ("hoyack", "updraft", "hermes", "rate_floor", "labor_cost_rates", "upwork", "check_severities"):
        assert word not in md.lower()
    assert md.count("```northstar-setup\n") == 1
    example = json.loads(md.split("```northstar-setup\n")[1].split("\n```")[0])
    assert example["format"] == "northstar-setup" and example["version"] == 1
    SetupDocument.model_validate(example)
    selected = sections.for_scope(scope)
    assert set(example) == {"format", "version", *(s.step for s in selected)}
    for entry in selected:
        assert entry.title in md
        assert example[entry.step][entry.key] == entry.example
    schema = prompts.scoped_schema(scope)
    assert set(schema["properties"]) == set(example)
    for entry in selected:
        step = schema["properties"][entry.step]["anyOf"][0]["$ref"].split("/")[-1]
        assert set(schema["$defs"][step]["properties"]) == set(example[entry.step])


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_member_access_and_scope(signed_in, role):
    client = signed_in(person(role))
    schema = client.get(ROOT + "/schema").json()
    assert len(schema["sections"]) == 12
    assert schema["format"] == "northstar-setup" and schema["version"] == 1
    assert schema["json_schema"] == SetupDocument.model_json_schema()
    md = client.get(ROOT + "/prompts?scope=step:services").json()["markdown"]
    assert "commercial" in md and "offerings" in md and "legal_name" not in md
    assert client.get(ROOT + "/templates/offers.csv").status_code == 200


def test_csv_downloads_match_registry(http):
    for name, template in sections.CSV_TEMPLATES.items():
        response = http.get(ROOT + "/templates/" + name)
        assert response.headers["content-type"].startswith("text/csv")
        rows = list(csv.reader(StringIO(response.text)))
        assert len(rows) == 2 and tuple(rows[0]) == template.headers
        assert rows[1] == template.example_row()
        assert any(";" in cell for cell in rows[1])
    assert http.get(ROOT + "/templates/nope.csv").status_code == 404


def test_plain_prompt_for_the_whole_setup_is_short_and_lists_each_kind_of_detail(http):
    data = http.get(ROOT + "/prompts", params={"scope": "master"}).json()
    text = data["plain"]
    assert text == prompts.plain("master") and len(text) < 1200
    assert text.count("\n- ") == 5
    for phrase in ("My name, job title", "legal name", "Each service I sell, listed separately", "Work I have finished",
                   "writing rules I follow", "Keep services separate", 'put "guess:" in front of it', "Plain text is fine."):
        assert phrase in text
    # The technical prompt stays for the assistant connection and for a workspace that cannot read free text.
    assert "```northstar-setup" in data["markdown"]


@pytest.mark.parametrize("scope", sections.SCOPES)
def test_plain_prompt_is_ordinary_words_and_asks_only_for_its_own_page(scope):
    text = prompts.plain(scope)
    for word in ("_", "`", "{", "json", "schema", "northstar-setup", "hoyack", "how much", " rate"):
        assert word not in text.lower()
    assert text.startswith("Please write a summary of my business") and text.endswith("Plain text is fine.\n")
    if scope != "master":
        assert text.count("\n- ") == 1
    assert ("Each service I sell" in text) == (scope in {"master", "step:services", "section:services.offerings"})


def test_plain_prompt_refuses_an_unknown_scope():
    with pytest.raises(ValueError):
        prompts.plain("section:nope")
