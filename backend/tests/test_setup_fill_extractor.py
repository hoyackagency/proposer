import pytest
from pydantic import ValidationError

from app.schemas.setup_fill import Finding
from app.services.setup_fill import extractor, grounding


def quote(value, evidence, confidence="high"):
    return {"value": value, "evidence": evidence, "confidence": confidence}


def test_scoped_schemas_and_grounding():
    groups = extractor.groups(["master"])
    assert len(groups) == 6
    assert ("facts.facts",) in extractor.groups(["section:facts.facts"])
    for group in groups:
        prompt = extractor.system_prompt(group)
        assert len(prompt) < 65_536
        for private in ("internal_pricing", "contracts.library", "proposal.brief", "updraft_lanes"):
            assert private not in prompt
    model = extractor.extraction_model(("business.identity",))
    answer = model.model_validate({"legal_name": quote("Brightline", "‘Brightline’ — LLC")})
    assert grounding.check(answer.legal_name, grounding.normalize("'brightline' -  LLC")).confidence == "high"
    bad = grounding.check(answer.legal_name, "something else")
    assert bad.confidence == "low" and "not found" in bad.note
    with pytest.raises(ValidationError):
        model.model_validate({"legal_name": quote("X", "a" * 201)})
    with pytest.raises(ValidationError):
        model.model_validate({"internal_pricing": quote(1, "a")})


def test_windows_cover_whole_input_and_dedupe():
    text = "a" * 159999 + "z" + "c" * 10000
    windows = extractor.windows(text)
    assert len(windows) == 4 and all(len(piece) == 40_000 for piece in windows)
    assert windows[-1].endswith("z")
    assert len(extractor.windows("x"*60000)[1]) == 21000


def test_an_empty_text_in_a_price_row_does_not_lose_the_price():
    """A model often fills a column it has nothing for with an empty text."""
    text = "Backups. Start: $1,200. Finish: $2,400."
    rows = [{"milestone": "Start", "scope": "", "notes": " ", "estimate": 1200}, {"milestone": "Finish", "scope": "", "estimate": 9999}]
    service, = grounding.verify([Finding(path="services.offerings", value={"name": "Backups", "pricing_table": rows}, source_ids=[1],
                                         confidence="high", evidence="Start: $1,200")], {1: text})
    assert service.value["pricing_table"] == [{"milestone": "Start", "estimate": 1200}]
