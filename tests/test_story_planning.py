"""T06C: a long story is planned once for everybody (P-01, P-02, P-05, P-12), read by an editor before it is
written (P-03), and judged as a whole (P-04); pool labels reach the model with their meaning (08b-04)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from ns_common.errors import NsError
from ns_common.textstats import word_count
from ns_studio.stages import REGISTRY
from ns_studio.text import prompts as P
from tests.test_story_robust import BAD, FIXTURES_LLM, GOOD, ScriptedLlm, _calls, _chapter, _cut, _master

PLAN = json.loads((FIXTURES_LLM / "long_plan.json").read_text(encoding="utf-8"))
PROBLEM = {"chapter": 3, "problem": "Nothing changes in chapter 3.", "fix": "Let her lose the key."}


def _plan_calls(ctx: Any) -> list[dict[str, Any]]:
    return _calls(ctx, "long_plan")


def test_the_editor_reads_the_plan_and_its_problems_are_solved_in_one_more_planning(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = _master(monkeypatch, tmp_home)
    better = {**PLAN, "working_title": "The Second Plan"}
    ctx.services.llm = ScriptedLlm(
        {}, overrides={"long_plan": [PLAN, better], "plan_review": {"problems": [PROBLEM]}}
    )
    REGISTRY["long_plan"].run(ctx)
    first, second = _plan_calls(ctx)
    assert "An editor read it" not in first["user"]
    assert PROBLEM["problem"] in second["user"] and PROBLEM["fix"] in second["user"]
    assert PLAN["chapters"][0]["turn"] in second["user"]  # with the plan it is about
    assert ctx.read_json("plan_meta.json")["working_title"] == "The Second Plan"
    assert ctx.read_json("plan_meta.json")["review"] == [PROBLEM]


def test_a_good_plan_is_planned_once_and_an_unreadable_review_stops_nothing(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = _master(monkeypatch, tmp_home)
    ctx.services.llm = ScriptedLlm({})
    REGISTRY["long_plan"].run(ctx)
    assert len(_plan_calls(ctx)) == 1 and len(_calls(ctx, "plan_review")) == 1

    class Unreadable(ScriptedLlm):
        def complete_json(self, *, prompt_name: str, **kw: Any) -> dict:
            if prompt_name == "plan_review":
                raise NsError("NS-E302", "not JSON")
            return super().complete_json(prompt_name=prompt_name, **kw)

    ctx.services.llm = Unreadable({})
    REGISTRY["long_plan"].run(ctx)
    assert len(ctx.read_json("plan.json")["chapters"]) == 5


def test_every_chapter_is_shown_the_people_the_places_and_the_whole_story(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = _master(monkeypatch, tmp_home)
    ctx.services.llm = ScriptedLlm({})
    REGISTRY["long_plan"].run(ctx)
    shutil.rmtree(ctx.job_dir / "drafts")  # the chapters of the same plan would be used again
    REGISTRY["chapters_draft"].run(ctx)
    plant = PLAN["bible"]["plants"][0]
    for c in PLAN["chapters"]:
        user = _calls(ctx, f"chapter_draft_{c['n']}")[0]["user"]
        assert PLAN["bible"]["cast"][1]["wants"] in user and PLAN["bible"]["rules"][0] in user
        assert all(other["turn"] in user for other in PLAN["chapters"])
        assert "Study the craft" in user  # a good story of the channel (P-12)
        assert "as its last sentence" not in user  # the planner's note is not the chapter's last line (P-05)
        assert ("nobody says that it matters" in user) is (c["n"] == plant["planted_in"])
        assert ("now decides something" in user) is (c["n"] == plant["pays_off_in"])


def test_a_weak_chapter_goes_on_in_its_best_version_and_the_whole_story_decides(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    ctx = _master(monkeypatch, tmp_home)
    # chapter 1 stays weak (draft and two rewrites), the other four and the whole story are good
    ctx.services.llm = ScriptedLlm({"revise": [_chapter(1)]}, overrides={"critic": [BAD] * 3 + [GOOD] * 5})
    REGISTRY["chapters_critic"].run(ctx)
    report = ctx.read_json("critic.json")
    assert report["chapters"][0]["avg"] < 8 <= report["whole"]["avg"] == report["critic_avg"]
    last = _calls(ctx, "critic")[-1]["user"]
    assert "a whole story of 5 chapters" in last and _chapter(5).split("\n")[0] in last


def test_a_chapter_that_met_the_bar_is_not_rewritten_again_for_the_score_after_its_length_repair(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Seen on the real model: 8.0, then 7.3 after the length repair, then a third rewriting for nothing."""
    ctx = _master(monkeypatch, tmp_home)
    short = _cut(_chapter(1), 210)
    ctx.services.llm = ScriptedLlm({"revise": [short]}, overrides={"critic": [BAD, GOOD, BAD, *[GOOD] * 5]})
    REGISTRY["chapters_critic"].run(ctx)
    assert len(_calls(ctx, "revise")) == 1
    assert 247 <= word_count(ctx.read_json("story_revised.json")["chapters"][0]["text"]) <= 371


def test_a_middle_chapter_is_not_judged_by_its_hook(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = _master(monkeypatch, tmp_home)
    flat_opening = {**GOOD, "scores": {**GOOD["scores"], "hook": 2}}
    ctx.services.llm = ScriptedLlm({}, overrides={"critic": [GOOD, flat_opening, GOOD, GOOD, GOOD, GOOD]})
    REGISTRY["chapters_critic"].run(ctx)
    assert _calls(ctx, "revise") == []


def test_a_pool_label_is_sent_with_its_meaning_and_the_owners_own_as_written():
    assert P.label_meaning("slow_burn").startswith("slow burn (small wrong details pile up")
    assert P.label_meaning("my_own_way") == "my own way"
    from ns_common.models import Pools

    pools = Pools()
    for label in [*pools.hooks, *pools.structures, *pools.pov_tones, *pools.pacings]:
        assert "(" in P.label_meaning(label), label


def test_the_planners_note_is_cut_when_the_chapter_ends_with_it(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """P-05, seen on the real model: told never to copy the note, it ended two chapters with it."""
    ctx = _master(monkeypatch, tmp_home)
    ctx.services.llm = ScriptedLlm({})
    REGISTRY["long_plan"].run(ctx)
    shutil.rmtree(ctx.job_dir / "drafts")
    plan = ctx.read_json("plan.json")
    plan["chapters"][0]["cliff"] = "He must stop the press or accept the replacement."
    plan["chapters"][1]["cliff"] = "He must find the 'Head' before it's too late."
    ctx.write_json("plan.json", plan)
    end = "The plate came down on the bar."
    copied = "He had to stop the press or accept the replacement."
    ctx.services.llm = ScriptedLlm({}, overrides={
        "chapter_draft_1": {"text": f"{_chapter(1)}\n\n{end} {copied}", "summary": "S."},
        "chapter_draft_2": {"text": f"{_chapter(2)}\n\n{end}", "summary": "S."},
    })  # fmt: skip
    REGISTRY["chapters_draft"].run(ctx)
    one, two = ctx.read_json("story_draft.json")["chapters"][:2]
    assert one["text"] == f"{_chapter(1)}\n\n{end}"
    assert two["text"] == f"{_chapter(2)}\n\n{end}"  # an ending of its own is left alone


def test_the_one_rewrite_for_the_whole_story_gets_its_length_repaired_and_is_judged(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Seen on the real model: 7.9 against 8, and the rewrite was dropped unread because it was too long."""
    ctx = _master(monkeypatch, tmp_home)
    short = _cut(_chapter(1), 210)
    ctx.services.llm = ScriptedLlm({"revise": [short]}, overrides={"critic": [*[GOOD] * 5, BAD, GOOD]})
    REGISTRY["chapters_critic"].run(ctx)
    report = ctx.read_json("critic.json")
    assert report["whole"]["avg"] >= 8
    assert len([c for c in _calls(ctx, "critic") if "a whole story of" in c["user"]]) == 2
    assert 247 <= word_count(ctx.read_json("story_revised.json")["chapters"][0]["text"]) <= 371


def test_a_chapter_reads_every_earlier_chapter_in_full_and_shows_what_is_planted_in_it(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Seen on the real model: told the earlier chapters in two sentences each, the writer sent a man home in
    chapter 5 and had him inside in chapter 6, and used a key in chapter 5 that chapter 1 never showed."""
    ctx = _master(monkeypatch, tmp_home)
    ctx.services.llm = ScriptedLlm({})
    REGISTRY["long_plan"].run(ctx)
    shutil.rmtree(ctx.job_dir / "drafts")
    ctx.runtime.profile, ctx.runtime.llama.flags.ctx = "gpu", 16384
    REGISTRY["chapters_draft"].run(ctx)
    written = [c["text"] for c in ctx.read_json("story_draft.json")["chapters"]]
    plant = PLAN["bible"]["plants"][0]
    for n in range(1, 6):
        user = _calls(ctx, f"chapter_draft_{n}")[0]["user"]
        assert all(text in user for text in written[: n - 1])
        beats = user.split("Beats to cover:")[1].split("By the end of the chapter")[0]
        assert (plant["what"] in beats) is (n in (plant["planted_in"], plant["pays_off_in"]))


def test_a_small_context_keeps_the_summaries(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    ctx = _master(monkeypatch, tmp_home)
    ctx.services.llm = ScriptedLlm({})
    REGISTRY["long_plan"].run(ctx)
    shutil.rmtree(ctx.job_dir / "drafts")
    ctx.runtime.profile, ctx.runtime.llama.flags.ctx = "gpu", 8192
    REGISTRY["chapters_draft"].run(ctx)
    first = ctx.read_json("story_draft.json")["chapters"][0]
    user = _calls(ctx, "chapter_draft_3")[0]["user"]
    assert first["summary"] in user and first["text"] not in user
