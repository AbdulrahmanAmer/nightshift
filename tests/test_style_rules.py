"""Style rules (reading level, long sentences, worn phrases, a familiar opening) ask for one fix and leave a
note; only a wrong length can fail a story (2026-12-16: 57 of 75 real drafts were refused as too simple)."""

from __future__ import annotations

from pathlib import Path

from ns_studio.stages import REGISTRY
from ns_studio.text.stages_shorts import style_fixes
from ns_studio.text.validators import Violation, check_reading_level, must_fix, raise_if
from tests.test_story_quality import Drafter, body, scored
from tests.test_story_robust import _master


def simple(words: int) -> str:
    """A story of `words` one-syllable words: below the reading level the prompts ask for."""
    line = "The dog ran to the door and sat down by the old red chair. "
    return " ".join((line * words).split()[: words - 1]) + " home."


def critic_run(tmp_home: Path, critiques: list[dict], make_text, rewrite: str | None = None):
    from ns_studio.text.stages_shorts import ideas_budget
    from tests.helpers import make_ctx

    ctx = make_ctx(tmp_home)
    for stage in ("ideas", "plan"):
        REGISTRY[stage].run(ctx)
    words = ideas_budget(ctx).words
    text = make_text(words)

    class One(Drafter):
        def complete_text(self, **kw):
            if kw["prompt_name"] == "revise" and rewrite is not None:
                self.calls.append({"prompt_name": "revise", "user": kw["user"]})
                return rewrite.format(body=body(words - 1, "two"))
            return super().complete_text(**kw)

    ctx.services.llm = One(critiques, [text] * 20)
    REGISTRY["draft"].run(ctx)
    REGISTRY["critic_revise"].run(ctx)
    return ctx, text


def test_only_the_length_can_fail_a_text():
    style = [Violation(r, "x") for r in ("reading_level", "sentence_length", "banned_phrase",
                                         "opening_similarity", "cliff_repeat")]
    raise_if(style)                                             # nothing raised
    assert must_fix([*style, Violation("length", "9 words")]) == [Violation("length", "9 words")]


def test_a_story_in_simple_words_is_scored_and_kept_without_a_rewrite(tmp_home: Path):
    ctx, text = critic_run(tmp_home, [scored(9, "none")], simple)
    assert ctx.read_json("story.json")["text"] == text
    assert ctx.services.llm.named("revise") == []


def worn(words: int) -> str:
    return "Buckle up. " + body(words - 2, "one")


def test_a_worn_phrase_is_rewritten_once_and_the_cleaner_version_is_kept(tmp_home: Path):
    ctx, text = critic_run(tmp_home, [scored(9, "none"), scored(9, "none")], worn, rewrite="{body}")
    asked = ctx.services.llm.named("revise")
    assert len(asked) == 1 and "buckle up" in asked[0]["user"]
    assert "Buckle up" not in ctx.read_json("story.json")["text"]


def test_a_fix_that_makes_the_story_worse_is_dropped_and_the_job_goes_on(tmp_home: Path):
    ctx, text = critic_run(tmp_home, [scored(9, "none"), scored(4, "bad")], worn, rewrite="{body}")
    assert ctx.read_json("story.json")["text"] == text and ctx.read_json("story.json")["critic_avg"] == 9


def test_a_chapter_with_a_worn_phrase_does_not_end_a_long_story(tmp_home: Path, monkeypatch):
    ctx = _master(monkeypatch, tmp_home)
    draft = ctx.read_json("story_draft.json")
    draft["chapters"][1]["text"] = "Buckle up. " + draft["chapters"][1]["text"]
    ctx.write_json("story_draft.json", draft)
    REGISTRY["chapters_critic"].run(ctx)
    assert len(ctx.read_json("story_revised.json")["chapters"]) == len(draft["chapters"])


def test_a_text_that_is_too_hard_is_asked_for_in_simpler_words():
    """2026-12-16, on the card: a draft at grade 11.86 was kept as it was."""
    hard = "The epistemological ramifications of the aforementioned investigation remained indeterminate."
    found = [v for v in [check_reading_level(hard)] if v]
    assert found and "simpler" in " ".join(style_fixes(hard, found))
    easy = "The dog ran home. The cat sat on the mat. We went to bed early."
    assert style_fixes(easy, [v for v in [check_reading_level(easy)] if v]) == []
