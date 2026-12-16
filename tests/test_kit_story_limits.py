"""11-04: what K3 measures of the story and the plain limits it holds it to (`dev/kit/gpukit.py`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from dev.kit import gpukit as kit


def _job(
    tmp_path: Path,
    *,
    words: list[int],
    budgets: list[int] | None = None,
    openings: list[str] | None = None,
    clips: list[str] | None = None,
) -> Path:
    chapters = []
    for n, w in enumerate(words, start=1):
        first = (openings or [f"night {n} came slowly and quietly"] * len(words))[n - 1]
        rest = ["x"] * (w - len(first.split()))
        chapters.append({"n": n, "title": f"T{n}", "text": " ".join([first, *rest])})
    plan = [{"n": n, "word_budget": b} for n, b in enumerate(budgets or [300] * len(words), start=1)]
    (tmp_path / "clips").mkdir()
    (tmp_path / "story.json").write_text(json.dumps({"chapters": chapters}), encoding="utf-8")
    (tmp_path / "plan.json").write_text(json.dumps({"chapters": plan}), encoding="utf-8")
    shots = [{"source": "p", "clip_id": c} for c in clips or [f"c{i}" for i in range(10)]]
    (tmp_path / "clips" / "shots.json").write_text(json.dumps({"long": {"shots": shots}}), encoding="utf-8")
    return tmp_path


def _problems(job: Path) -> list[str]:
    return kit.story_problems(kit.story_numbers(job))


def test_a_good_story_has_its_numbers_and_no_problem(tmp_path: Path) -> None:
    job = _job(tmp_path, words=[300, 310, 290, 305, 295])
    numbers = kit.story_numbers(job)
    assert numbers["words"] == 1500 and numbers["distinct_openings"] == 5
    assert numbers["reused_shots_share"] == 0 and numbers["shots"] == 10
    assert [round(c["ratio"], 2) for c in numbers["chapters"]][:2] == [1.0, 1.03]
    assert kit.story_problems(numbers) == []
    assert kit.story_text(job).startswith("## 1. T1\n\nnight 1 came")


@pytest.mark.parametrize(("ratio_words", "ok"), [(180, True), (179, False), (450, True), (451, False)])
def test_a_chapter_is_held_to_its_budget_at_both_ends(tmp_path: Path, ratio_words: int, ok: bool) -> None:
    job = _job(tmp_path, words=[300, 300, ratio_words, 300, 300])
    assert (_problems(job) == []) is ok, _problems(job)
    if not ok:
        assert f"chapter 3 has {ratio_words} words against a budget of 300" in _problems(job)


def _in(tmp_path: Path, name: str, **kw: Any) -> list[str]:
    folder = tmp_path / name
    folder.mkdir()
    return _problems(_job(folder, **kw))


def test_openings_and_reused_footage_have_their_own_limits(tmp_path: Path) -> None:
    alike = ["the door was open again"] * 5
    assert _in(tmp_path, "a", words=[300] * 5, openings=alike) == ["only 1 of 5 chapters open differently"]
    # 4 of 5 distinct is exactly the limit (0.8)
    four = ["the door was open again", *[f"night {n} came slowly and quietly" for n in range(2, 6)]]
    assert _in(tmp_path, "b", words=[300] * 5, openings=four) == []
    # 3 shots of 10 repeat a clip: 30 % is the limit, 40 % is over it
    at_limit = [f"c{i}" for i in range(7)] + ["c0", "c1", "c2"]
    assert _in(tmp_path, "c", words=[300] * 5, clips=at_limit) == []
    over = [f"c{i}" for i in range(6)] + ["c0", "c1", "c2", "c3"]
    assert _in(tmp_path, "d", words=[300] * 5, clips=over) == [
        "40% of the shots show footage already shown (at most 30%)"
    ]


def test_too_few_chapters_and_missing_files_are_problems_not_passes(tmp_path: Path) -> None:
    assert "the story has 2 chapters" in _in(tmp_path, "two", words=[300, 300])[0]
    empty = tmp_path / "empty"
    empty.mkdir()
    problems = kit.story_problems(kit.story_numbers(empty))
    assert any("0 chapters" in p for p in problems) and any("no shots" in p for p in problems)
    assert kit.story_text(empty) == ""


def test_the_limits_are_written_in_one_place() -> None:
    limits: dict[str, Any] = kit.STORY_LIMITS
    assert set(limits) == {"min_chapters", "words_vs_budget_min", "words_vs_budget_max",
                           "distinct_openings_min", "reused_shots_max"}  # fmt: skip


def test_parts_of_one_long_clip_are_not_footage_seen_again(tmp_path: Path) -> None:
    """The footage rules (T12) fill several shots from one clip, each with a part of its own: only a part that
    was on screen before counts."""
    job = _job(tmp_path, words=[300] * 5)
    cut = [{"source": "p", "clip_id": "c", "ss": 3.0 * i, "start": 3.0 * i, "end": 3.0 * i + 3}
           for i in range(9)]  # fmt: skip
    again = {**cut[0], "ss": 1.0, "start": 27.0, "end": 30.0}
    shots = {"long": {"shots": [*cut, again]}}
    (job / "clips" / "shots.json").write_text(json.dumps(shots), encoding="utf-8")
    numbers = kit.story_numbers(job)
    assert numbers["shots"] == 10 and numbers["reused_shots_share"] == 0.1
    assert kit.story_problems(numbers) == []
