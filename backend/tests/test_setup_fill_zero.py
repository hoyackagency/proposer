"""Who may say that prices are not shown: a person in their own words, never a file, a website or a guess (17-16, item 4)."""
import pytest
from app.schemas.setup_fill import Finding, SourceRead
from app.services.setup_fill import zero

RATE = zero.RATE


def found(value, source, confidence="high", path=RATE):
    return Finding(path=path, value=value, source_ids=[source], confidence=confidence)


SOURCES = [SourceRead(id=1, kind="paste", name="Pasted text 1", state="read"), SourceRead(id=2, kind="file", name="a.pdf", state="read"),
           SourceRead(id=3, kind="url", name="acme.test", state="read")]


@pytest.mark.parametrize(("text", "said"), [
    ("We fix networks.\nDon't show prices.\nCall us.", "Don't show prices."), ("We fix networks. Please do not show prices!", None),
    ("We fix networks. Do not show prices! Thanks.", "Do not show prices!"), ("- don\u2019t show my prices", "- don\u2019t show my prices"),
    ("We don't publish prices.", None), ("Our site has no prices on it.", None), ("Set 0", None), ("0", None), ("", None),
])
def test_a_sentence_of_its_own_says_it(text, said):
    assert zero.written(text) == said if said else zero.written(text) in (None, "Please do not show prices!")


def test_a_zero_of_a_batch_comes_only_from_what_a_person_pasted():
    texts = {1: "We fix networks.\nDon't show prices.", 2: "Don't show prices.", 3: "Don't show prices."}
    made = zero.only_said([found(0, 2), found(0, 3), found(150, 2)], SOURCES, texts, ["master"])
    assert [(one.value, one.source_ids, one.evidence) for one in made] == [(150, [2], None), (0, [1], "Don't show prices.")]
    assert [one.value for one in zero.only_said([found(0, 1, "provided")], SOURCES, {}, ["master"])] == [0]
    assert zero.only_said([found(0, 1), found(0, 2, "provided")], SOURCES, {1: "Our price is 0"}, ["master"]) == []
    assert zero.only_said([], SOURCES, texts, ["step:account"]) == []
    service = found({"name": "Audit", "default_billing_rate": 0}, 2, path="services.offerings")
    assert zero.only_said([service], SOURCES, {}, ["master"])[0].value == {"name": "Audit"}
