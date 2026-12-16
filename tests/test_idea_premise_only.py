"""P-17: the model sometimes writes its whole form into the premise ("... The twist is ... Setting: ...").

On the real model all 5 runs that started so were refused; 9 of the 12 clean ones passed the critic."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import ns_studio.text.stages_shorts as S
from ns_studio.stages import REGISTRY
from tests.helpers import make_ctx
from tests.test_story_robust import ScriptedLlm


class FormLlm(ScriptedLlm):
    """Answers the ideas prompt with one idea whose premise holds the whole form."""

    def complete_json(self, *, prompt_name: str, **kw: Any) -> dict[str, Any]:
        answer = super().complete_json(prompt_name=prompt_name, **kw)
        if prompt_name != "ideas":
            return answer
        return {"ideas": [{"premise": FORM, "twist": "It is me.", "setting": "warehouse",
                           "protagonist": "guard", "why_chapters": "", "keywords": ["camera"]}]}  # fmt: skip

STORY = "I watch the feeds of an empty warehouse. A figure in the corner stares back with my eyes."
FORM = (
    f"{STORY} The twist is that the figure is an earlier me. Setting: Abandoned warehouse. "
    "Protagonist: Guard. Why chapters: Each one shows a new angle. Keywords: camera, lens, static. n/a"
)


@pytest.mark.parametrize("said", [
    FORM, STORY, f"{STORY} Twist: it is me.", f"{STORY} setting: a warehouse", f"{STORY}\nKeywords: a, b",
])  # fmt: skip
def test_only_the_premise_is_left(said: str) -> None:
    assert S.premise_only(said) == STORY


@pytest.mark.parametrize("said", [
    "The setting sun never reaches the house. A key turns by itself.",
    "She learns the twist is in the rope. It tightens at night.",
    "Setting: a lighthouse where the lamp is lit by nobody.",  # nothing before the label: kept whole
])  # fmt: skip
def test_a_premise_that_only_uses_such_words_is_left_alone(said: str) -> None:
    assert S.premise_only(said) == said


def test_a_drawn_idea_and_the_earlier_ones_shown_to_the_model_are_premises_only(tmp_home: Path) -> None:
    ctx = make_ctx(tmp_home)
    ctx.db.execute(
        "insert into ideas(channel, premise, twist, created_at, used) values (?,?,?,?,1)",
        (ctx.channel.slug, FORM.replace("warehouse", "lighthouse"), "t", "2026-11-01"),
    )
    llm: Any = FormLlm({})
    ctx.services.llm = llm
    REGISTRY["ideas"].run(ctx)
    assert ctx.read_json("idea.json")["premise"] == STORY
    assert [i["premise"] for i in ctx.read_json("ideas_all.json")] == [STORY]
    assert ctx.db.one("select premise from ideas order by idea_id desc limit 1")["premise"] == STORY
    asked = next(c["user"] for c in llm.calls if c["prompt_name"] == "ideas")
    earlier = asked.split("earlier premises:")[1].split("Give 8")[0]
    assert "empty lighthouse" in earlier and "Keywords" not in earlier and "The twist is" not in earlier
