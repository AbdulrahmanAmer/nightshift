"""08b-08: the model is asked only for the fields of a split part that the code uses."""

from __future__ import annotations

from pathlib import Path

import ns_studio.text.stages_shorts  # noqa: F401  (registers the shorts stages)
from ns_common.llm_client import FakeLlm
from ns_studio.context import FIXTURES_LLM
from ns_studio.stages import REGISTRY
from ns_studio.text import prompts as P
from tests.helpers import make_ctx

STORY = (
    "The porch light flickered twice before it died. I stood very still and counted the seconds. "
    "Somewhere behind me the floorboards gave one long, patient creak."
)


def test_the_model_facing_split_schema_asks_for_text_and_cliffhanger_only():
    part = P.PROMPT_SCHEMAS["split"]["properties"]["parts"]["items"]
    assert set(part["properties"]) == {"text", "cliffhanger"}
    assert set(part["required"]) == {"text", "cliffhanger"}


def test_the_split_prompt_does_not_ask_for_numbers_the_code_works_out():
    asked = (P.PROMPTS_DIR / "split.md").read_text(encoding="utf-8")
    for name in ("word_count", "est_seconds", "1-based", "hook"):
        assert name not in asked, name


def test_split_works_from_text_and_cliffhanger_alone(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.write_json("story.json", {"text": STORY, "word_count": 29, "revisions": 0, "critic_avg": 9.0})
    answer = {"parts": [{"text": STORY, "cliffhanger": True}]}
    ctx.services.llm = FakeLlm(FIXTURES_LLM, overrides={"split": answer})
    REGISTRY["split"].run(ctx)
    (part,) = ctx.read_json("parts.json")
    assert part["n"] == 1 and part["word_count"] > 0 and part["est_seconds"] > 0
    assert part["hook"] == "The porch light flickered twice before it died."
    assert part["cliffhanger"] is False  # the last part never ends on a cliffhanger
