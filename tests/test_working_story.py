"""T06B: a text is held in scenes and brought to its length one scene at a time."""

from __future__ import annotations

from pathlib import Path

from ns_common.textstats import split_sentences, word_count
from ns_studio.context import FIXTURES_LLM
from ns_studio.text.budget import Budget
from ns_studio.text.working_story import WorkingStory, fit_length, next_edit, split_scenes
from tests.helpers import make_ctx


def _budget(words: int) -> Budget:
    return Budget(words, round(words * 0.9), round(words * 1.1), 1, words, 155)


def _say(n: int, word: str = "door") -> str:
    """`n` words in sentences of five."""
    return " ".join(f"The {word} {i} moved again." for i in range(n // 5))


class Writer:
    """A model that answers a scene edit with as many words as it was asked for, times `miss`."""

    def __init__(self, inner, miss: float = 1.0) -> None:
        self.inner, self.miss, self.asked = inner, miss, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def complete_text(self, *, prompt_name, system, user, **kw) -> str:
        assert prompt_name == "scene_edit"
        want = int(user.split("Write it in about ")[1].split()[0])
        self.asked.append((want, user))
        return _say(round(want * self.miss), "lamp")


def _story() -> str:
    return (FIXTURES_LLM / "chapter_draft_1.json").read_text(encoding="utf-8")


def test_scenes_joined_again_are_the_same_text():
    import json

    text = json.loads(_story())["text"].strip()
    for count in (1, 3, 5, 8):
        scenes = split_scenes(text, count)
        assert len(scenes) == count
        assert split_sentences(WorkingStory(scenes).text) == split_sentences(text)
        assert WorkingStory(scenes).text.count("\n\n") == text.count("\n\n")
    assert len(split_scenes("Too short to cut.", 5)) == 1


def test_a_long_text_is_cut_scene_by_scene_and_the_rest_stays_word_for_word(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.services.llm = llm = Writer(ctx.services.llm)
    story = WorkingStory.hold(_say(200), 5, ctx.file("working/story.json"))
    before = [s.text for s in story.scenes]
    assert fit_length(ctx, story, _budget(170), ["He opens it."]) == 1
    assert 153 <= story.words <= 187
    changed = [i for i, s in enumerate(story.scenes) if s.text != before[i]]
    assert len(changed) == 1 and story.scenes[changed[0]].older == [before[changed[0]]]
    assert "He opens it." in llm.asked[0][1] and "fewer words" in llm.asked[0][1]


def test_a_text_four_times_too_long_still_reaches_its_window(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.services.llm = Writer(ctx.services.llm)
    story = WorkingStory.hold(_say(755), 5)
    fit_length(ctx, story, _budget(160), [])
    assert 144 <= story.words <= 176


def test_a_short_text_grows_by_events_not_by_mood(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.services.llm = llm = Writer(ctx.services.llm)
    story = WorkingStory.hold(_say(100), 5)
    fit_length(ctx, story, _budget(170), [])
    assert 153 <= story.words <= 187
    assert "Add something that happens" in llm.asked[0][1]


def test_edits_that_make_it_worse_are_dropped_and_the_loop_ends(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.services.llm = llm = Writer(ctx.services.llm, miss=9.0)
    text = _say(200)
    story = WorkingStory.hold(text, 5)
    fit_length(ctx, story, _budget(120), [])
    assert story.text == text and len(llm.asked) == 5  # every scene once


def test_a_stopped_job_goes_on_from_the_saved_scenes(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    path = ctx.file("working/story.json")
    story = WorkingStory.hold(_say(200), 5, path)
    story.replace(2, "Something else happened there tonight.")
    again = WorkingStory.hold(story.text, 5, path)
    assert again.text == story.text and len(again.scenes) == 5
    assert again.scenes[2].older == story.scenes[2].older != []
    path.write_text("{broken", encoding="utf-8")
    assert WorkingStory.load(path) is None


def test_the_scene_furthest_from_its_share_is_chosen():
    story = WorkingStory.hold(_say(100), 4)
    story.scenes[2].text += " " + _say(50)
    assert next_edit(story, 100, set()) == (2, 25)
    assert next_edit(story, 100, {0, 1, 2, 3}) is None
    assert word_count(story.text) == 150
