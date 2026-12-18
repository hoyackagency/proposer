"""The art director call: the brief it sends, guard checks, one retry with the problems, then a clear failure."""

from types import SimpleNamespace

import pytest

from app.services.hermes_client import HermesInvalidReply
from app.services.visuals.art_direction import ArtDirection, ArtDirectionError, SceneOut, build_user_message, write_scenes
from app.services.visuals.config import VisualConfig
from tests.visual_fixtures import DRAFT

CLIENT = SimpleNamespace(company_name="Lighting Maintenance Inc.", legal_name=None, contact_name="Michael Yoder",
                         website="https://lmi.com", industry="Commercial electrical contracting", location="Maryland",
                         known_context="Family-owned contractor with five service locations.")
SCENE = "A commercial highway corridor at dusk with rows of roadway lights along a gently curving road."
CAPTION = "One record at the centre of every workflow"


def reply(**scenes) -> ArtDirection:
    return ArtDirection(slots=[SceneOut(slot=key, scene=value[0], caption=value[1]) for key, value in scenes.items()])


class FakeAsk:
    def __init__(self, *replies: ArtDirection) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def __call__(self, profile, system, user, model_cls, *, timeout):
        self.calls.append({"profile": profile, "system": system, "user": user, "model": model_cls, "timeout": timeout})
        return self.replies.pop(0)


def test_the_brief_carries_context_sections_slots_and_approved_scenes() -> None:
    text = build_user_message(CLIENT, DRAFT, ["banner_issues", "concept_1"], {"cover": SCENE})
    assert "Commercial electrical contracting" in text and "Maryland" in text and "five service locations" in text
    assert "## Issues You Face" in text and DRAFT.issues_you_face in text and "## Executive Summary" in text
    assert "- banner_issues (Issues banner, no caption): show the friction the client feels" in text
    assert "- concept_1 (Concept 1, caption required)" in text
    assert f"- cover: {SCENE}" in text
    assert "Lighting Maintenance Inc." not in text.split("Draft sections:")[0]


def test_happy_path_returns_scenes_and_concept_captions() -> None:
    ask = FakeAsk(reply(cover=(SCENE, None), concept_1=(SCENE, CAPTION)))
    scenes = write_scenes(CLIENT, DRAFT, ["cover", "concept_1"], {}, VisualConfig(), timeout=30, ask=ask)
    assert scenes == {"cover": (SCENE, None), "concept_1": (SCENE, CAPTION)}
    assert ask.calls[0]["profile"] == "art-director" and ask.calls[0]["model"] is ArtDirection and ask.calls[0]["timeout"] == 30


def test_banner_captions_are_dropped() -> None:
    ask = FakeAsk(reply(banner_overview=(SCENE, "A caption nobody asked for")))
    assert write_scenes(CLIENT, DRAFT, ["banner_overview"], {}, VisualConfig(), timeout=5, ask=ask) == {"banner_overview": (SCENE, None)}


def test_guard_failure_is_retried_once_with_the_problems() -> None:
    bad = reply(cover=(SCENE + " Vans of Lighting Maintenance Inc.", None))
    ask = FakeAsk(bad, reply(cover=(SCENE, None)))
    assert write_scenes(CLIENT, DRAFT, ["cover"], {}, VisualConfig(), timeout=5, ask=ask) == {"cover": (SCENE, None)}
    assert len(ask.calls) == 2
    assert "previous answer had these problems" in ask.calls[1]["user"] and "Lighting Maintenance Inc." in ask.calls[1]["user"]


def test_second_failure_raises_with_the_reasons() -> None:
    bad = reply(cover=("Short.", None))
    with pytest.raises(ArtDirectionError, match="cover: the scene is shorter than 40"):
        write_scenes(CLIENT, DRAFT, ["cover"], {}, VisualConfig(), timeout=5, ask=FakeAsk(bad, bad))


@pytest.mark.parametrize("answer, problem", [
    (reply(cover=(SCENE, None)), "concept_1: missing from the reply"),
    (reply(cover=(SCENE, None), concept_1=(SCENE, CAPTION), banner_issues=(SCENE, None)), "banner_issues: this slot was not requested"),
    (reply(cover=(SCENE, None), concept_1=(SCENE, None)), "concept_1: a caption is required"),
    (reply(cover=(SCENE, None), concept_1=(SCENE, "Saves $40k")), "concept_1: the caption contains $"),
])
def test_reply_shape_problems(answer, problem) -> None:
    with pytest.raises(ArtDirectionError, match=problem.replace("$", r"\$")):
        write_scenes(CLIENT, DRAFT, ["cover", "concept_1"], {}, VisualConfig(), timeout=5, ask=FakeAsk(answer, answer))


def test_duplicate_slots_are_a_problem() -> None:
    twice = ArtDirection(slots=[SceneOut(slot="cover", scene=SCENE), SceneOut(slot="cover", scene=SCENE)])
    with pytest.raises(ArtDirectionError, match="appears twice"):
        write_scenes(CLIENT, DRAFT, ["cover"], {}, VisualConfig(), timeout=5, ask=FakeAsk(twice, twice))


def test_invalid_json_restarts_with_a_shorter_brief():
    draft = SimpleNamespace(
        executive_summary="A description of the client's workflow. " * 100,
        overview_objectives=DRAFT.overview_objectives,
        issues_you_face=DRAFT.issues_you_face,
        solutions_that_define_success=DRAFT.solutions_that_define_success,
    )
    messages = []

    def ask(profile, system, user, model_cls, *, timeout):
        messages.append(user)
        if len(messages) == 1:
            raise HermesInvalidReply("the reply contains no JSON object")
        return reply(cover=(SCENE, None))

    assert write_scenes(CLIENT, draft, ["cover"], {}, VisualConfig(), timeout=5, ask=ask) == {
        "cover": (SCENE, None),
    }
    assert len(messages[1]) < len(messages[0])
    assert "- cover (Cover, no caption)" in messages[1]
