"""T04: one failed step never throws away finished work, and one failed job never stops the night."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common.errors import NsError, load_errors
from ns_studio import orchestrator as orch
from ns_studio import retry
from ns_studio.stages import register
from tests.helpers import make_ctx, yaml_only_channel


# ---------------------------------------------------------------- 04-02: a passing cause, the stage goes on
def _plan(monkeypatch: pytest.MonkeyPatch, name: str, tenant: str | None, run: Any) -> None:
    """Plan `keep_fmt`: one stage `name` that calls `run(ctx)`, then a stage that just finishes."""

    def stage(n: str, t: str | None, fn: Any) -> Any:
        class S:
            inputs = ()
            outputs = (f"{n}.json",)

            def run(self, ctx: Any) -> None:
                fn(ctx)
                ctx.write_json(f"{n}.json", {})

        S.name, S.tenant = n, t  # type: ignore[attr-defined]
        return S()

    register(stage(name, tenant, run))
    register(stage("keep_after", None, lambda ctx: None))
    monkeypatch.setitem(orch.FORMAT_STAGES, "keep_fmt", [name, "keep_after"])


def test_every_passing_code_is_a_code_of_the_error_table() -> None:
    assert set(retry.PASSING) <= set(load_errors())


def test_a_killed_story_model_is_asked_for_again_and_the_stage_goes_on_with_its_items(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(tmp_home, fmt="keep_fmt")
    made: list[int] = []
    killed = [True]

    def scenes(c: Any) -> None:
        for n in (1, 2, 3):
            if c.file(f"scene{n}.txt").exists():
                continue
            if n == 2 and killed:
                killed.clear()
                raise NsError("NS-E301", "connection refused") from httpx.ConnectError("refused")
            made.append(n)
            c.file(f"scene{n}.txt").write_text("x", encoding="utf-8")

    _plan(monkeypatch, "keep_scenes", "llama", scenes)
    assert orch.run_job(ctx) == ["keep_scenes", "keep_after"]
    assert made == [1, 2, 3], "a finished scene is not written twice"
    ev = [e[0] for e in ctx.services.acquirer.events]  # type: ignore[attr-defined]
    assert ev == ["acquire", "release", "acquire", "release"], "the dead model is asked for again"


def test_a_lasting_cause_is_not_tried_again(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def refused(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E502", "the key is wrong")

    _plan(monkeypatch, "keep_key", None, refused)
    with pytest.raises(NsError, match="NS-E502"):
        orch.run_job(make_ctx(tmp_home, fmt="keep_fmt"))
    assert len(calls) == 1
    bad = httpx.Response(400, request=httpx.Request("POST", "http://x"))
    err = NsError("NS-E301", "too long")
    err.__cause__ = httpx.HTTPStatusError("400", request=bad.request, response=bad)
    assert not retry.passes(err), "a request the model refuses is refused again"


def test_the_tries_are_bounded_and_wait_longer_each_time(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    waits: list[float] = []
    monkeypatch.setattr(retry, "_sleep", waits.append)

    def down(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E503", "no network")

    _plan(monkeypatch, "keep_net", None, down)
    with pytest.raises(NsError, match="NS-E503"):
        orch.run_job(make_ctx(tmp_home, fmt="keep_fmt"))
    assert len(calls) == 1 + len(retry.WAITS_S) and waits == list(retry.WAITS_S)


def test_a_channel_paused_during_the_wait_is_not_worked_on(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_common.paths import Paths
    from ns_studio.channels.crud import edit_channel

    paths = Paths.from_env()
    paths.ensure()
    ch = yaml_only_channel(paths)
    ctx = make_ctx(tmp_home, fmt="keep_fmt", channel=ch)
    calls: list[int] = []

    def down(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E503", "no network")

    _plan(monkeypatch, "keep_pause", None, down)
    paused = {"status": "paused"}
    monkeypatch.setattr(retry, "_sleep", lambda _s: edit_channel(paths, ctx.db, ch.slug, paused))
    with pytest.raises(NsError, match="NS-E330"):
        orch.run_job(ctx)
    assert len(calls) == 1


# ---------------------------------------------------------------- 03-02, 03-04: footage through an outage
class Line:
    """A stock site whose line can be cut: every request fails while `down` is set, or from the request
    number `cut_at` on for `cut_for` requests."""

    name = "stub"

    def __init__(self, *, cut_at: int = 0, cut_for: int = 0) -> None:
        self.cut = range(cut_at, cut_at + cut_for)
        self.asked = 0
        self.files: list[str] = []

    def _ask(self) -> None:
        self.asked += 1
        if self.asked in self.cut:
            raise NsError("NS-E503", "no network")

    def search(self, keyword: str, *, orientation: str, per_page: int = 80) -> list[Any]:
        from ns_studio.media.clip_sources import ClipCandidate

        self._ask()
        size = (1080, 1920) if orientation == "portrait" else (1920, 1080)
        return [ClipCandidate("stub", f"{keyword.replace(' ', '-')}-{orientation}-{i}", "u", "d", *size, 30.0,
                              (), keyword, "L") for i in range(6)]

    def download(self, c: Any, dest: Path) -> Path:
        self._ask()
        self.files.append(c.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"clip")
        return dest


def _two_part_job(ctx: Any) -> None:
    ctx.write_json("parts.json", [{"n": n, "text": "x", "hook": ""} for n in (1, 2)])
    ctx.write_json("story.json", {})
    ctx.write_json("captions/report.json", {"s1": {}, "s2": {}})
    words = [{"w": "a", "start": 0.2, "end": 0.5, "sentence_idx": 0}]
    for n in (1, 2):
        ctx.write_json(f"captions/s{n}.json", {"k": n, "audio_s": 6.0, "words": words})
    ctx.write_json("visual_plan.json", [
        {"part": n, "beat": 0, "sentence_start": 0, "sentence_end": 0, "keywords": [f"word {n}"],
         "mood": "calm", "need_vertical": True} for n in (1, 2)])


@pytest.fixture
def no_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    from ns_common import ffmpeg as ff

    monkeypatch.setattr(ff, "available", lambda: False)  # the clips are a few bytes, not videos


def test_the_network_is_cut_between_two_parts_and_the_footage_of_the_first_is_kept(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, no_probe: None
) -> None:
    from ns_studio.media import clips

    ctx = make_ctx(tmp_home, fmt="keep_fmt")
    _two_part_job(ctx)
    chosen: list[str] = []
    real = clips.assign_clips

    def counted(**kw: Any) -> Any:
        chosen.append(kw["label"])
        if kw["label"] == "s2" and chosen.count("s2") == 1:
            line.cut = range(line.asked + 1, line.asked + 2)  # the line goes as part 2 is begun
        return real(**kw)

    line = Line()
    ctx.services.clip_sources = [line]  # type: ignore[list-item]
    monkeypatch.setattr(clips, "assign_clips", counted)
    monkeypatch.setitem(orch.FORMAT_STAGES, "keep_fmt", ["clips"])
    register(clips.ClipsStage())
    assert orch.run_job(ctx) == ["clips"]
    assert chosen == ["s1", "s2", "s2"], "part 1 is not chosen again"
    assert set(ctx.read_json("clips/shots.json")) == {"s1", "s2"}
    assert len(line.files) == len(set(line.files)), "no file is downloaded twice"


def test_kept_footage_is_chosen_again_when_a_file_is_gone_or_another_video_used_it(
    tmp_home: Path, no_probe: None
) -> None:
    from ns_studio.media.clips import ClipsStage

    ctx = make_ctx(tmp_home)
    _two_part_job(ctx)
    line = Line()
    ctx.services.clip_sources = [line]  # type: ignore[list-item]
    ClipsStage().run(ctx)
    first = ctx.read_json("clips/shots.json")
    gone = first["s1"]["shots"][0]
    Path(gone["path"]).unlink()
    ClipsStage().run(ctx)
    assert line.files.count(gone["clip_id"]) == 2 and Path(gone["path"]).exists()
    used = first["s2"]["shots"][0]["clip_id"]
    from datetime import UTC, datetime

    ctx.db.execute(
        "insert into clip_usage(source, clip_id, channel, job_id, item, used_at) values (?,?,?,?,?,?)",
        ("stub", used, ctx.channel.slug, "another-job", "s1", datetime.now(UTC).isoformat()),
    )
    ClipsStage().run(ctx)
    assert used not in [s["clip_id"] for s in ctx.read_json("clips/shots.json")["s2"]["shots"]]


def test_one_failed_search_does_not_switch_the_source_off_for_the_whole_stage() -> None:
    from ns_studio.media import clips

    line = Line(cut_at=1, cut_for=1)
    searcher = clips.Searcher([line])  # type: ignore[list-item]
    now = [0.0]
    searcher.clock = lambda: now[0]  # type: ignore[attr-defined]
    assert searcher.search("fog", "portrait") == []
    assert searcher.search("rain", "portrait") == [] and line.asked == 1, "its rest is respected"
    now[0] = 301.0
    assert searcher.search("fog", "portrait") and searcher.search("rain", "portrait")


def test_an_outage_is_never_reported_as_missing_footage(tmp_home: Path, no_probe: None) -> None:
    """The words found before the line went were reused, or the job ended with NS-E402 (a lasting cause)."""
    from ns_studio.media import clips
    from ns_studio.media.shotplan import ShotSlot

    ctx = make_ctx(tmp_home)
    line = Line(cut_at=2, cut_for=99)
    searcher = clips.Searcher([line])  # type: ignore[list-item]
    assert searcher.search("fog", "portrait")
    slots = [ShotSlot(0, float(i), float(i + 1)) for i in range(9)]  # more than the six clips of "fog"
    with pytest.raises(NsError, match="NS-E503"):
        clips.assign_clips(beats=[{"keywords": ["fog", "rain"], "mood": ""}], slots=slots, blocked=set(),
                           searcher=searcher, cache=clips.ClipCache(ctx.db, ctx.paths, [line]), seed=1)  # type: ignore[list-item]


def test_a_black_clip_is_not_downloaded_again_by_the_next_try(tmp_home: Path, no_probe: None) -> None:
    from ns_studio.media.clips import ClipCache
    from ns_studio.media.footage_kept import KeptFootage

    ctx = make_ctx(tmp_home)
    cache = ClipCache(ctx.db, ctx.paths, [])

    def choose() -> list[Any]:
        cache.excluded |= {("stub", "black"), ("stub", "unreachable")}
        cache.unreachable.add(("stub", "unreachable"))
        raise NsError("NS-E503", "no network")

    with pytest.raises(NsError):
        KeptFootage(ctx, cache).part("s1", [1], set(), set(), choose)
    again = ClipCache(ctx.db, ctx.paths, [])
    KeptFootage(ctx, again)
    assert again.excluded == {("stub", "black")}


# ---------------------------------------------------------------- 03-04: what is already rendered
def test_a_master_goes_on_at_the_chapter_that_was_not_rendered(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.media import longform as lf
    from ns_studio.media.master import ChapterTiming

    ctx = make_ctx(tmp_home, fmt="keep_fmt")
    timeline = [ChapterTiming(n, f"C{n}", n * 10.0, n * 10.0 + 1, n * 10.0 + 10) for n in (0, 1, 2)]
    ctx.write_json("audio/manifest.json", {f"c{n}": {"path": f"c{n}.wav"} for n in (0, 1, 2)})
    ctx.write_json("clips/shots.json", {"long": {"shots": []}})
    ctx.write_json("captions/report.json", {})
    rendered: list[int] = []

    def segment(_c: Any, t: Any, _s: Any, _t: Any, _card: Any, out: Path) -> Path:
        rendered.append(t.n)
        if t.n == 1 and rendered.count(1) == 1:
            out.write_bytes(b"half")  # cut off in the middle
            raise NsError("NS-E401", "the machine went away")
        out.write_bytes(b"video")
        return out

    monkeypatch.setattr(lf, "render_segment", segment)
    monkeypatch.setattr(lf, "load_chapters", lambda _c: timeline)
    monkeypatch.setattr(lf, "timeline_from_manifest", lambda _c: timeline)
    monkeypatch.setattr(lf, "assemble_audio", lambda _p, out: out)
    monkeypatch.setattr(lf, "loudnorm", lambda *_a, **_k: None)
    monkeypatch.setattr(lf, "run_ffmpeg", lambda _a, *, out, **_k: out.write_bytes(b"master"))
    monkeypatch.setattr(lf.ff, "duration_s", lambda _p: 30.0)
    monkeypatch.setitem(orch.FORMAT_STAGES, "keep_fmt", ["render_master"])
    register(lf.RenderMasterStage())
    with pytest.raises(NsError, match="NS-E401"):
        orch.run_job(ctx)
    assert orch.run_job(ctx) == ["render_master"]
    assert rendered == [0, 1, 1, 2], "chapter 0 is kept, the half one is made again"
    assert not list(ctx.file("long").glob("seg_*.mp4"))


def _derive_job(tmp_home: Path, monkeypatch: pytest.MonkeyPatch, fault: Any) -> tuple[Any, list[int]]:
    """A master-first job with three Shorts; `fault(k, nth try)` may raise for a Short."""
    from ns_studio.media import derive
    from ns_studio.media.master import ShortSpec

    ctx = make_ctx(tmp_home, fmt="master_first")
    ctx.write_json("shorts_timing.json", [{"k": k} for k in (1, 2, 3)])
    ctx.write_json("audio/manifest.json", {})
    ctx.write_json("captions/report.json", {"long": {}})
    ctx.write_json("visual_plan.json", [])
    ctx.write_json("short_combos.json", {})
    made: list[int] = []

    def one(c: Any, spec: Any, *_a: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        made.append(spec.k)
        fault(spec.k, made.count(spec.k))
        out = c.subdir(f"shorts/s{spec.k}") / "short.mp4"
        out.write_bytes(b"short")
        return {"path": str(out), "duration_s": 30.0, "shots": 1}, {"total_s": 30.0, "shots": []}

    monkeypatch.setattr(derive, "derive_short", one)
    specs = [ShortSpec(k, 1, 0, 1, "h", "c") for k in (1, 2, 3)]
    monkeypatch.setattr(derive, "load_shorts", lambda _c: specs)
    return ctx, made


def test_shorts_go_on_at_the_one_that_was_not_finished(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.media.derive import ShortsDeriveStage

    def cut(k: int, nth: int) -> None:
        if k == 2 and nth == 1:
            raise NsError("NS-E503", "no network")

    ctx, made = _derive_job(tmp_home, monkeypatch, cut)
    with pytest.raises(NsError, match="NS-E503"):
        ShortsDeriveStage().run(ctx)
    ShortsDeriveStage().run(ctx)
    assert made == [1, 2, 2, 3], "Short 1 is kept"
    assert list(ctx.read_json("render/report.json")) == ["s1", "s2", "s3"]
    assert not ctx.file("render/dropped.json").exists()


# ---------------------------------------------------------------- 03-13, 03-05, 03-07: one Short only
@pytest.mark.parametrize("code", ["NS-E402", "NS-E404"])
def test_a_short_that_cannot_be_made_is_left_out_and_the_rest_is_kept(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    from ns_studio.media.derive import ShortsDeriveStage
    from ns_studio.media.dropped import dropped_items

    def bad(k: int, _nth: int) -> None:
        if k == 2:
            raise NsError(code, "s2: 190 s")

    ctx, made = _derive_job(tmp_home, monkeypatch, bad)
    ShortsDeriveStage().run(ctx)
    assert made == [1, 2, 3] and list(ctx.read_json("render/report.json")) == ["s1", "s3"]
    assert list(dropped_items(ctx)) == ["s2"] and code in dropped_items(ctx)["s2"]


def test_ffmpeg_refusing_every_short_is_an_error_not_three_dropped_shorts(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.media.derive import ShortsDeriveStage

    def bad(_k: int, _nth: int) -> None:
        raise NsError("NS-E401", "no encoder")

    ctx, _made = _derive_job(tmp_home, monkeypatch, bad)
    with pytest.raises(NsError, match="NS-E401"):
        ShortsDeriveStage().run(ctx)
    assert not ctx.file("render/report.json").exists()


def test_a_second_qc_pass_measures_every_rendered_short_again(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pass took the failed Short out of the report it reads: its evidence was gone (03-07)."""
    from ns_common.models import QcCheck, QcResult
    from ns_studio.media import qc

    ctx = make_ctx(tmp_home)
    ctx.write_json("render/report.json", {s: {"path": str(ctx.file(f"{s}.mp4"))} for s in ("s1", "s2")})
    ctx.write_json("captions/report.json", {})
    before = ctx.file("render/report.json").read_bytes()
    seen: list[str] = []

    def measure(item: str, *_a: Any, **_k: Any) -> QcResult:
        seen.append(item)
        good = item == "s1"
        return QcResult(item=item, passed=good, checks={"duration": QcCheck(passed=good, value=1, limit="x")},
                        reason=None if good else "duration")

    monkeypatch.setattr(qc, "run_qc", measure)
    qc.QcStage().run(ctx)
    qc.QcStage().run(ctx)
    assert seen == ["s1", "s2", "s1", "s2"]
    assert ctx.file("render/report.json").read_bytes() == before
    assert set(ctx.read_json("qc/report.json")) == {"s1", "s2"}


def test_a_failed_short_does_not_send_a_failed_master_back_to_its_footage() -> None:
    from ns_studio.policy.regen import earliest_stage

    names = ["ideas", "voice", "clips", "render_master", "shorts_derive", "qc"]
    assert earliest_stage("NS-E404", names, "long: aspect; s2: black_frames") == "render_master"
    assert earliest_stage("NS-E404", names, "long: black_frames; s2: aspect") == "clips"


class _Final:
    """A final check that fails while one of `bad` is among the videos of the job."""

    name, code = "clip_reuse", "NS-E611"

    def __init__(self, details: dict[str, str]) -> None:
        self.details, self.runs = details, 0

    def hint(self, _ctx: Any) -> None:
        return None

    def run(self, ctx: Any) -> Any:
        from ns_studio.media.dropped import dropped_items
        from ns_studio.policy.base import fail, ok

        self.runs += 1
        found = [d for item, d in sorted(self.details.items()) if item not in dropped_items(ctx)]
        return fail("; ".join(found)) if found else ok("fine")


def _final_gate(ctx: Any, monkeypatch: pytest.MonkeyPatch, details: dict[str, str]) -> _Final:
    from ns_studio.policy import gate

    monkeypatch.setattr(gate, "recheck_ledger", lambda *_a: None)
    monkeypatch.setattr(gate, "compute_advice", lambda _c: gate.PolicyAdvice())
    shot = {"relaxed": False, "source": "pexels"}
    ctx.write_json("clips/shots.json", {"long": {"shots": [{**shot, "clip_id": "7"}]}})
    ctx.write_json("clips/shorts_shots.json", {"s1": {"shots": [{**shot, "clip_id": "8"}]},
                                              "s2": {"shots": [{**shot, "clip_id": "9"}]}})
    check = _Final(details)
    gate.PolicyFinalStage([check]).run(ctx)  # type: ignore[list-item]
    return check


def test_the_final_gate_leaves_out_the_short_at_fault_and_keeps_the_master(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(tmp_home, fmt="master_first")
    check = _final_gate(ctx, monkeypatch, {"s2": "pexels/9 already used on this channel by old-job"})
    assert check.runs == 2 and ctx.read_json("policy_final.json")["passed"] is True
    assert list(ctx.read_json("policy_dropped.json")) == ["s2"]


def test_the_final_gate_still_stops_a_job_whose_master_is_at_fault(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(tmp_home, fmt="master_first")
    with pytest.raises(NsError, match="NS-E611"):
        _final_gate(ctx, monkeypatch, {"long": "pexels/7 already used on this channel by old-job",
                                       "s2": "pexels/9 used twice in s2"})
    assert not ctx.file("policy_dropped.json").exists()


# ---------------------------------------------------------------- 05-04: a series part is not made twice
def test_a_series_part_the_gate_refuses_says_where_to_change_it_and_is_not_made_again(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio.policy import regen

    runs: list[int] = []

    def refuse(_c: Any) -> None:
        runs.append(1)
        raise NsError("NS-E602", "too close to an earlier story")

    _plan(monkeypatch, "keep_gate", None, refuse)
    _plan(monkeypatch, "script_import_fake", None, lambda _c: None)
    monkeypatch.setitem(orch.FORMAT_STAGES, "keep_fmt", ["script_import_fake", "keep_gate"])
    ctx = make_ctx(tmp_home, fmt="keep_fmt")
    ctx.write_json("series_context.json", {"title": "T", "part": 1})
    with pytest.raises(NsError, match="NS-E602") as ei:
        regen.run_job_guarded(ctx)
    assert len(runs) == 1 and "Workshop" in ei.value.data["hint"]


# ---------------------------------------------------------------- 03-12: declared inputs
@pytest.mark.parametrize(
    ("stage", "reads"),
    [
        ("captions", ("parts.json", "visual_plan.json", "shorts_plan.json")),
        ("clips", ("parts.json",)),
        ("render", ("audio/manifest.json", "captions/report.json")),
        ("render_master", ("audio/manifest.json", "visual_plan.json")),
        ("shorts_derive", ("audio/manifest.json", "shorts_plan.json")),
        ("qc", ("long/chapters.json",)),
        ("outbox", ("render/report.json", "render/long.json", "clips/shots.json", "clips/shorts_shots.json",
                    "long/chapters.json", "policy_final.json")),
    ],
)
def test_a_stage_declares_the_files_it_reads(tmp_home: Path, stage: str, reads: tuple[str, ...]) -> None:
    from ns_studio.media import stages_media
    from ns_studio.stages import inputs_hash

    (one,) = {s.name: s for s in (*stages_media.SHORTS_MEDIA_STAGES, *stages_media.MASTER_MEDIA_STAGES)
              if s.name == stage}.values()
    ctx = make_ctx(tmp_home)
    for name in reads:
        ctx.write_json(name, {"v": 1})
        before = inputs_hash(ctx, one)
        ctx.write_json(name, {"v": 2})
        assert inputs_hash(ctx, one) != before, name


# ---------------------------------------------------------------- kept footage and the footage rules (T12)
def _two_shots_of_one_part() -> dict[str, Any]:
    from ns_studio.media.shotplan import Shot

    shots = [Shot(0, s, s + 2.0, "stub", "a", "x.mp4", 0.0, 1080, 1920, "u", "l", "kw", False).to_json()
             for s in (0.0, 2.0)]  # fmt: skip
    return {"total_s": 4.0, "treatment": "t", "shots": shots}


def test_footage_seen_twice_in_a_short_that_was_left_out_does_not_fail_the_rest(tmp_home: Path):
    from ns_studio.media.dropped import POLICY_DROPPED, write_dropped
    from ns_studio.policy.final_checks import repeated_clips

    ctx = make_ctx(tmp_home)
    ctx.write_json("clips/shorts_shots.json", {"s2": _two_shots_of_one_part()})
    assert repeated_clips(ctx) == {("stub", "a", "s2")}
    write_dropped(ctx, POLICY_DROPPED, {"s2": "used twice"})
    assert repeated_clips(ctx) == set()


def test_the_cache_cleanup_keeps_the_clips_a_half_made_job_goes_on_with(tmp_home: Path):
    """The shot file is written when every part has its footage: until then only progress.json names it."""
    from ns_studio.media.footage import files_of_unfinished_jobs, norm_path
    from ns_studio.media.footage_kept import PROGRESS

    ctx = make_ctx(tmp_home)
    ctx.write_json(PROGRESS, {"_excluded": {"key": "", "files": {}, "clips": [["stub", "b"]]},
                              "c1": {"key": "k", "files": {}, **_two_shots_of_one_part()}})  # fmt: skip
    assert files_of_unfinished_jobs(ctx.paths) == {norm_path("x.mp4")}
