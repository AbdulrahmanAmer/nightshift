"""T13: clipping at volume. The number of clips follows the video, one bad moment, answer or render costs that
one clip and never the job, and the report says what was kept or dropped and why. Fake model, no FFmpeg."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common import models as m
from ns_common.errors import NsError
from ns_common.llm_client import FakeLlm
from ns_studio.clipper import stages_clip as sc
from ns_studio.clipper.models import Analysis, ClipLayout, ClipParams
from ns_studio.context import JobContext
from tests.helpers import make_ctx

LLM_FIXTURES = Path(__file__).parent / "fixtures" / "clipper" / "llm"
SPEECH = "We took the long way round the mountain and it paid off in the end."
OK = {"ok": True, "reasons": []}


def transcript(seconds: float) -> dict[str, Any]:
    """Nonstop speech for `seconds`: one sentence every 6 s."""
    segments: list[dict[str, Any]] = []
    words: list[dict[str, Any]] = []
    tokens = SPEECH.split()
    slot = 5.8 / len(tokens)
    for i in range(int(seconds / 6.0)):
        start = i * 6.0
        for j, tok in enumerate(tokens):
            at = round(start + j * slot, 3)
            words.append({"w": tok, "start": at, "end": round(at + 0.8 * slot, 3), "seg": i})
        segments.append({"i": i, "start": start, "end": words[-1]["end"], "text": SPEECH})
    return {"source": "long.mp4", "duration_s": seconds, "segments": segments, "words": words}


class Model(FakeLlm):
    """Answers every window with `per_window` moments 70 s apart; `judge` and `window` may refuse one."""

    def __init__(
        self,
        per_window: int = 8,
        judge: Callable[[str], dict[str, Any]] | None = None,
        window: Callable[[float, float], None] | None = None,
    ) -> None:
        super().__init__(LLM_FIXTURES)
        self.per_window, self.judge, self.window = per_window, judge, window
        self.asked: list[str] = []
        self.judged: list[str] = []

    def complete_json(self, **kw: Any) -> dict[str, Any]:
        name, user = kw["prompt_name"], kw["user"]
        self.asked.append(name)
        if name == "clip_select":
            found = re.search(r"Window: ([\d.]+) s to ([\d.]+) s", user)
            assert found is not None
            ws, we = float(found.group(1)), float(found.group(2))
            if self.window is not None:
                self.window(ws, we)
            spots = [ws + 12.0 + 78.0 * i for i in range(self.per_window)]
            return {"clips": [
                {"start_s": s, "end_s": s + 35.6, "title": f"Moment at {s:.0f}", "why": "it pays off",
                 "score": 0.9 - s / 100000, "keywords": ["mountain"]}
                for s in spots if s + 36 <= we
            ]}  # fmt: skip
        if name == "clip_judge":
            found = re.search(r'"(Moment at \d+)"', user)
            assert found is not None
            self.judged.append(found.group(1))
            return self.judge(found.group(1)) if self.judge else dict(OK)
        return super().complete_json(**kw)


def job(tmp_home: Path, llm: FakeLlm, seconds: float = 720.0, **params: Any) -> JobContext:
    ctx = make_ctx(tmp_home, fmt="clip")
    ctx.runtime.llama.flags.ctx = 16384  # what a tuned PC has (`ns_supervisor.tune`)
    ctx.write_json("transcript.json", transcript(seconds))
    base = {"width": 1920, "height": 1080, "aspect": 1.778, "duration_s": seconds, "fps": 30.0}
    ctx.write_json("analysis.json", Analysis.model_validate(base).model_dump(mode="json"))
    ClipParams(source="long.mp4", channel=ctx.channel.slug, rights_confirmed=True, **params).save(ctx.job_dir)
    ctx.write_json("source.json", {
        "source_id": "src-test", "path": str(ctx.job_dir / "long.mp4"), "original_name": "long.mp4",
        "title": "long", "duration_s": seconds, "fps": 30.0, "width": 1920, "height": 1080,
        "sha256": "ab" * 32,
    })  # fmt: skip
    ctx.db.execute(
        "INSERT OR IGNORE INTO sources(source_id, path, imported_at)"
        " VALUES ('src-test','p','2026-12-16T00:00:00')"
    )
    ctx.services.llm = llm
    return ctx


def plan(ctx: JobContext, status: str = "kept") -> list[dict[str, Any]]:
    return [c for c in ctx.read_json("clip_plan.json") if c["status"] == status]


# ---------- 02-02: one bad answer costs one moment ----------
def test_a_judge_answer_that_is_cut_drops_that_moment_and_not_the_job(tmp_home: Path) -> None:
    def judge(title: str) -> dict[str, Any]:
        if title == "Moment at 12":
            raise NsError("NS-E302", "clip_judge: {\"ok\": tr")
        return dict(OK)

    ctx = job(tmp_home, Model(judge=judge))
    sc.SelectStage().run(ctx)
    titles = [c["title"] for c in plan(ctx)]
    assert titles and "Moment at 12" not in titles
    lost = next(c for c in plan(ctx, "dropped") if c["title"] == "Moment at 12")
    assert "NS-E302" in lost["reasons"][0]


def test_a_window_that_stays_cut_costs_that_window_only(tmp_home: Path) -> None:
    def window(ws: float, we: float) -> None:
        if ws < 590:
            raise NsError("NS-E302", "clip_select: {\"clips\": [{")

    ctx = job(tmp_home, Model(window=window), seconds=1320.0)
    sc.SelectStage().run(ctx)
    assert plan(ctx) and all(c["start_s"] >= 590 for c in plan(ctx))
    lost = ctx.read_json("clip_report.json")["lost_windows"]
    assert lost and lost[0]["start_s"] == 0.0 and "NS-E302" in lost[0]["why"]


def test_every_window_cut_is_still_the_models_error(tmp_home: Path) -> None:
    def window(ws: float, we: float) -> None:
        raise NsError("NS-E302", "clip_select: {")

    ctx = job(tmp_home, Model(window=window))
    with pytest.raises(NsError) as ei:
        sc.SelectStage().run(ctx)
    assert ei.value.code == "NS-E302"


def _dead() -> NsError:
    err = NsError("NS-E301", "connection refused")
    err.__cause__ = httpx.ConnectError("refused")
    return err


def test_an_engine_that_is_down_stops_the_stage_and_the_next_try_asks_nothing_twice(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.text import llm_retry

    monkeypatch.setattr(llm_retry, "_sleep", lambda s: None)
    down = {"on": True}

    def judge(title: str) -> dict[str, Any]:
        if down["on"] and title != "Moment at 12":
            raise _dead()
        return dict(OK)

    llm = Model(judge=judge)
    ctx = job(tmp_home, llm)
    with pytest.raises(NsError) as ei:
        sc.SelectStage().run(ctx)
    assert ei.value.code == "NS-E301"  # never "no good moments"
    down["on"] = False
    llm.judged.clear()
    llm.asked.clear()
    sc.SelectStage().run(ctx)
    assert "Moment at 12" not in llm.judged and "clip_select" not in llm.asked
    assert "Moment at 12" in [c["title"] for c in plan(ctx)]


def test_a_moment_that_brings_the_engine_down_each_time_is_dropped_on_the_third_try(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.text import llm_retry

    monkeypatch.setattr(llm_retry, "_sleep", lambda s: None)

    def judge(title: str) -> dict[str, Any]:
        if title == "Moment at 12":
            raise _dead()
        return dict(OK)

    ctx = job(tmp_home, Model(judge=judge))
    for _ in range(2):
        with pytest.raises(NsError):
            sc.SelectStage().run(ctx)
    sc.SelectStage().run(ctx)
    assert "Moment at 12" in [c["title"] for c in plan(ctx, "dropped")]
    assert plan(ctx)


# ---------- 02-01: the count follows the length, and what fails is replaced ----------
def test_a_long_video_gives_more_clips_than_a_short_one(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(), seconds=7200.0)
    sc.SelectStage().run(ctx)
    assert len(plan(ctx)) == 30  # one for every four minutes
    short = job(tmp_home, Model(per_window=9), seconds=720.0)
    sc.SelectStage().run(short)
    assert len(plan(short)) == 6


def test_the_owners_limit_wins_over_the_length(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(), seconds=7200.0, max_clips=4)
    sc.SelectStage().run(ctx)
    assert len(plan(ctx)) == 4


def test_fewer_good_moments_than_wanted_is_not_filled_up(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(per_window=2), seconds=720.0)
    sc.SelectStage().run(ctx)
    assert len(plan(ctx)) == 2 and plan(ctx, "spare") == []


class Cutter:
    """Stands in for FFmpeg: writes a small file per clip; `bad` clips fail with `code`."""

    def __init__(self, bad: dict[str, str] | None = None, qc_bad: tuple[str, ...] = ()) -> None:
        self.bad, self.qc_bad = bad or {}, qc_bad
        self.made: list[str] = []

    def render(self, spec: Any, log: Any = None) -> tuple[Path, dict[str, Any]]:
        item = spec.out.stem
        self.made.append(item)
        if item in self.bad:
            raise NsError(self.bad[item], f"{item} cannot be cut")
        spec.out.parent.mkdir(parents=True, exist_ok=True)
        spec.out.write_bytes(item.encode() * 10)
        return spec.out, {"mode": "linear"}

    def qc(self, item: str, path: Path, kind: str, **kw: Any) -> Any:
        from ns_common.models import QcResult

        ok = item not in self.qc_bad
        return QcResult(item=item, passed=ok, reason=None if ok else "black_frames", checks={})


def cut(monkeypatch: pytest.MonkeyPatch, cutter: Cutter) -> Cutter:
    monkeypatch.setattr(sc.render, "render_clip_report", cutter.render)
    monkeypatch.setattr(sc.media_qc, "run_qc", cutter.qc)
    monkeypatch.setattr(sc.ffmpeg, "duration_s", lambda p: 36.0)
    return cutter


def to_captions(ctx: JobContext) -> None:
    sc.SelectStage().run(ctx)
    sc.SeoStage().run(ctx)
    sc.LayoutStage().run(ctx)
    sc.CaptionsStage().run(ctx)


@pytest.mark.parametrize("how", ["render", "qc"])
def test_a_clip_that_fails_is_dropped_with_its_reason_and_the_next_best_takes_its_place(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    ctx = job(tmp_home, Model(), max_clips=3)
    to_captions(ctx)
    assert len(plan(ctx)) == 3 and len(plan(ctx, "spare")) >= 1
    cut(monkeypatch, Cutter({"c2": "NS-E401"}) if how == "render" else Cutter(qc_bad=("c2",)))
    sc.RenderStage().run(ctx)
    sc.QcStage().run(ctx)
    sc.OutboxStage().run(ctx)
    assert list(ctx.read_json("outbox/manifest.json")) == ["c1", "c3", "c4"]
    report = ctx.read_json("clip_report.json")
    assert report["target"] == 3 and [c["k"] for c in report["kept"]] == [1, 3, 4]
    why = next(d["why"] for d in report["dropped"] if d.get("k") == 2)
    assert ("NS-E401" if how == "render" else "black_frames") in why
    text = ctx.file("clip_report.txt").read_text(encoding="utf-8")
    assert "3 of 3" in text and why in text
    beside = Path(ctx.read_json("outbox/manifest.json")["c1"]["mp4"]).with_name("clip report.txt")
    assert beside.read_text(encoding="utf-8") == text  # the owner finds it with the clips


def test_a_full_drive_is_not_a_bad_clip(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = job(tmp_home, Model(), max_clips=3)
    to_captions(ctx)
    cut(monkeypatch, Cutter({"c2": "NS-E104"}))
    with pytest.raises(NsError) as ei:
        sc.RenderStage().run(ctx)
    assert ei.value.code == "NS-E104"


def test_nothing_usable_left_is_an_error_with_the_cause(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = job(tmp_home, Model(), max_clips=2)
    to_captions(ctx)
    cut(monkeypatch, Cutter({f"c{k}": "NS-E401" for k in range(1, 20)}))
    with pytest.raises(NsError) as ei:
        sc.RenderStage().run(ctx)
    assert ei.value.code == "NS-E401"


def test_a_render_that_goes_on_after_a_stop_keeps_the_finished_clips(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = job(tmp_home, Model(), max_clips=3)
    to_captions(ctx)
    cut(monkeypatch, Cutter({"c3": "NS-E104"}))
    with pytest.raises(NsError):
        sc.RenderStage().run(ctx)
    again = cut(monkeypatch, Cutter())
    sc.RenderStage().run(ctx)
    assert again.made == ["c3"]


def test_titles_lost_to_a_dead_engine_stop_the_stage_and_are_not_written_twice(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.text import llm_retry

    monkeypatch.setattr(llm_retry, "_sleep", lambda s: None)
    llm = Model()
    ctx = job(tmp_home, llm, max_clips=3)
    sc.SelectStage().run(ctx)
    real, calls = llm.complete_json, {"n": 0}

    def flaky(**kw: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] > 1:
            raise _dead()
        return real(**kw)

    monkeypatch.setattr(llm, "complete_json", flaky)
    with pytest.raises(NsError) as ei:
        sc.SeoStage().run(ctx)
    assert ei.value.code == "NS-E301"
    monkeypatch.setattr(llm, "complete_json", real)
    llm.asked.clear()
    sc.SeoStage().run(ctx)
    assert len(llm.asked) == len(plan(ctx)) + len(plan(ctx, "spare")) - 1


# ---------- 02-13: one set of limits ----------
def test_the_contract_the_job_and_the_dashboard_agree_on_the_limits(tmp_home: Path) -> None:
    ask = {"channel": "after-dark", "rights_confirmed": True, "path": "x.mp4"}
    schemas = Path(__file__).parents[1] / "contracts" / "schemas"
    schema = json.loads((schemas / "job_clip_request.schema.json").read_text("utf-8"))["properties"]
    assert m.JobClipRequest.model_validate(ask).max_clips is None  # nothing asked: the video's length decides
    for clips, low, high, good in (
        (m.CLIPS_MAX, 5, 179, True), (1, 178, 179, True), (None, 20, 60, True),
        (m.CLIPS_MAX + 1, 20, 60, False), (0, 20, 60, False), (3, 4, 60, False), (3, 20, 180, False),
        (3, 60, 60, False),
    ):  # fmt: skip
        body = {**ask, "max_clips": clips, "min_s": low, "max_s": high}
        p = ClipParams(source="x", channel="after-dark", max_clips=clips, min_s=low, max_s=high)
        if good:
            m.JobClipRequest.model_validate(body)
            p.validate()
        else:
            with pytest.raises(ValueError):
                m.JobClipRequest.model_validate(body)
            with pytest.raises(ValueError):
                p.validate()
    assert schema["min_s"]["minimum"] == 5 and schema["max_s"]["maximum"] == 179
    assert str(m.CLIPS_MAX) in json.dumps(schema["max_clips"])


def test_the_layout_file_still_loads(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(), max_clips=2)
    to_captions(ctx)
    lay = ClipLayout.model_validate(ctx.read_json("clip_layout.json"))
    assert set(lay.per_clip) == {str(c["k"]) for c in [*plan(ctx), *plan(ctx, "spare")]}


# ---------- 02-03: "nothing here" is an answer, and code ranks the scores ----------
def test_the_model_may_say_that_a_window_holds_nothing() -> None:
    from ns_studio.text.prompts import PROMPT_SCHEMAS, load_prompt

    clips = PROMPT_SCHEMAS["clip_plan"]["properties"]["clips"]
    assert clips.get("minItems", 0) == 0 and clips["maxItems"] == 10
    assert "caption_text" not in clips["items"]["properties"]  # the spoken text is never sent back
    assert "empty list" in load_prompt("clip_select").system


def test_a_moment_the_model_itself_scores_low_is_not_used_as_filler(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model())
    real = ctx.services.llm.complete_json

    def low(**kw: Any) -> dict[str, Any]:
        out = real(**kw)
        for c in out.get("clips", [])[1:]:
            c["score"] = 0.2
        return out

    ctx.services.llm.complete_json = low  # type: ignore[method-assign]
    sc.SelectStage().run(ctx)
    assert [c["title"] for c in plan(ctx)] == ["Moment at 12"]
    assert all("score" in c["reasons"][0] for c in plan(ctx, "dropped"))


def test_the_judges_score_ranks_the_clips_and_a_weak_one_is_dropped(tmp_home: Path) -> None:
    scores = {"Moment at 12": 6, "Moment at 90": 9, "Moment at 168": 3}
    ctx = job(tmp_home, Model(per_window=3, judge=lambda t: {"ok": True, "score": scores[t], "reasons": []}))
    sc.SelectStage().run(ctx)
    assert [(c["title"], c["score"]) for c in plan(ctx)] == [("Moment at 90", 0.9), ("Moment at 12", 0.6)]
    assert "3 of 10" in plan(ctx, "dropped")[0]["reasons"][0]


def test_the_judge_stays_cool_and_answers_without_thinking(tmp_home: Path) -> None:
    ctx = job(tmp_home, FakeLlm(LLM_FIXTURES))
    sc.SelectStage().run(ctx)
    call = next(c for c in ctx.services.llm.calls if c["prompt_name"] == "clip_judge")  # type: ignore[attr-defined]
    assert call["temperature"] == 0.2 and call["thinking"] is False


def test_the_cleaned_words_come_with_the_title_of_a_chosen_clip(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(per_window=1))
    real = ctx.services.llm.complete_json

    def shouting(**kw: Any) -> dict[str, Any]:
        out = real(**kw)
        if kw["prompt_name"] == "clip_seo":
            out["caption_text"] = " ".join([SPEECH.upper()] * 6)
        return out

    ctx.services.llm.complete_json = shouting  # type: ignore[method-assign]
    sc.SelectStage().run(ctx)
    sc.SeoStage().run(ctx)
    shown = ctx.read_json(sc.CAPTION_WORDS_FILE)["1"]
    assert shown[:3] == ["WE", "TOOK", "THE"]


# ---------- 02-07: slow speech is speech ----------
def slow(tr: dict[str, Any], factor: float) -> dict[str, Any]:
    for row in (*tr["segments"], *tr["words"]):
        row["start"], row["end"] = row["start"] * factor, row["end"] * factor
    return {**tr, "duration_s": tr["duration_s"] * factor}


@pytest.mark.parametrize(("factor", "rate"), [(1.25, 2.0), (1.8, 1.4)])
def test_a_calm_speaker_gives_clips_too(tmp_home: Path, factor: float, rate: float) -> None:
    ctx = job(tmp_home, Model())
    tr = slow(transcript(720.0), factor)
    assert len(tr["words"]) / tr["duration_s"] == pytest.approx(rate * 15 / 15, abs=0.15)
    ctx.write_json("transcript.json", tr)
    sc.SelectStage().run(ctx)
    assert len(plan(ctx)) == 6


def test_a_mostly_silent_moment_of_a_fast_talker_is_still_dropped(tmp_home: Path) -> None:
    ctx = job(tmp_home, Model(per_window=2))
    tr = transcript(720.0)
    tr["words"] = [w for w in tr["words"] if not 10 < w["start"] < 50 or w["seg"] in (2, 7)]
    ctx.write_json("transcript.json", tr)
    sc.SelectStage().run(ctx)
    assert [c["title"] for c in plan(ctx)] == ["Moment at 90"]
    assert "words per second" in plan(ctx, "dropped")[0]["reasons"][0]


# ---------- 02-11: a saved answer belongs to its question and its model ----------
def test_another_model_or_prompt_is_asked_again_and_the_same_one_is_not(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = Model()
    ctx = job(tmp_home, llm)
    sc.SelectStage().run(ctx)
    llm.asked.clear()
    sc.SelectStage().run(ctx)
    assert llm.asked == []
    ctx.runtime.llama.model_path = "C:/models/another-model.gguf"
    sc.SelectStage().run(ctx)
    assert "clip_select" in llm.asked and "clip_judge" in llm.asked
    llm.asked.clear()
    own = ctx.paths.prompt_overrides
    own.mkdir(parents=True, exist_ok=True)
    text = (Path(sc.__file__).parents[1] / "prompts" / "clip_select.md").read_text(encoding="utf-8")
    (own / "clip_select.md").write_text(text.replace("You choose", "You, a friend, choose"), encoding="utf-8")
    sc.SelectStage().run(ctx)
    assert "clip_select" in llm.asked


def test_the_judge_is_told_the_truth_about_the_edges_and_reads_the_whole_clip(tmp_home: Path) -> None:
    ctx = job(tmp_home, FakeLlm(LLM_FIXTURES, overrides={
        "clip_select": {"clips": [{"start_s": 12.0, "end_s": 185.0, "title": "Long", "score": 0.9}]}
    }), max_s=179.0)  # fmt: skip
    tr = transcript(720.0)
    ctx.write_json("transcript.json", tr)
    sc.SelectStage().run(ctx)
    asked = [c["user"] for c in ctx.services.llm.calls if c["prompt_name"] == "clip_judge"]  # type: ignore[attr-defined]
    assert asked[0].count(SPEECH) >= 28  # 29 sentences, about 2,000 characters a minute
    assert "on sentence boundaries: yes" in asked[0]
    words = [w for w in tr["words"]]
    for w in words:
        w["w"] = w["w"].rstrip(".")  # no sentence ends anywhere: the cut stays where the model put it
    ctx.write_json("transcript.json", {**tr, "words": words})
    sc.SelectStage().run(ctx)
    asked = [c["user"] for c in ctx.services.llm.calls if c["prompt_name"] == "clip_judge"]  # type: ignore[attr-defined]
    assert "on sentence boundaries: no" in asked[-1]


def test_the_windows_shrink_when_the_models_context_cannot_hold_the_speech(tmp_home: Path) -> None:
    seen: list[float] = []
    ctx = job(tmp_home, Model(window=lambda a, b: seen.append(b - a)), seconds=1440.0)
    sc.SelectStage().run(ctx)
    assert max(seen) == 720.0
    seen.clear()
    ctx.runtime.llama.flags.ctx = 12288
    sc.SelectStage().run(ctx)
    assert seen and 240.0 <= max(seen) < 720.0


def test_the_finished_job_carries_its_report(tmp_home: Path) -> None:
    """The page shows how many clips were made and why others were left out."""
    from ns_common.paths import Paths
    from ns_dashboard.svc_jobs import read_clip_report

    paths = Paths.from_env()
    folder = paths.job_dir("20261216-x-0001")
    folder.mkdir(parents=True)
    assert read_clip_report(paths, "20261216-x-0001") is None and read_clip_report(paths, None) is None
    report = {"target": 12, "duration_s": 7200.0, "kept": [], "dropped": [], "unused": [], "lost_windows": [],
              "framing_notes": {}}  # fmt: skip
    (folder / "clip_report.json").write_text(json.dumps(report), encoding="utf-8")
    assert read_clip_report(paths, "20261216-x-0001") == report
    (folder / "clip_report.json").write_text("{half", encoding="utf-8")
    assert read_clip_report(paths, "20261216-x-0001") is None
