"""T13: how a clip is framed (02-04 whole screens, 02-05 shot by shot)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from ns_common import ffmpeg
from ns_common.models import CANVAS_W, ClipLayout, Crop, Rect
from ns_studio.clipper import analyze, detect, framing, report
from ns_studio.clipper import layout as lay
from ns_studio.clipper import render as rd
from ns_studio.clipper import stages_clip as sc
from ns_studio.clipper.models import Analysis, ClipParams, SeenFrame
from ns_studio.errors import StudioError
from tests.helpers import make_channel, make_ctx

needs_ffmpeg = pytest.mark.skipif(not ffmpeg.available(), reason="ffmpeg not available")
W, H = 1280, 720
LEFT, RIGHT = Rect(x=200, y=200, w=160, h=180), Rect(x=900, y=200, w=160, h=180)


def seen(*spans: tuple[int, int, list[Rect]]) -> list[SeenFrame]:
    return [SeenFrame(t=float(t), boxes=b, motion=[1.0] * len(b)) for a, z, b in spans for t in range(a, z)]


def analysis(cuts: list[float], found: list[SeenFrame] | None, **kw: object) -> Analysis:
    base = {"width": W, "height": H, "aspect": 1.778, "duration_s": 60.0, "fps": 30.0, "scene_cuts": cuts,
            "faces_detected": found is not None}  # fmt: skip
    return Analysis.model_validate({**base, "seen": found, **kw})


def anything(template: str, people: int) -> tuple[str, str | None]:
    return template, None


def run_layout(tmp_home: Path, an: Analysis, allowed: list[str] | None = None, **params: object):
    ctx = make_ctx(tmp_home, fmt="clip", channel=make_channel(formats_allowed=allowed) if allowed else None)
    ctx.write_json("analysis.json", an.model_dump(mode="json"))
    ctx.write_json("source.json", {"source_id": "s", "path": "x", "width": W, "height": H})
    clip = {"k": 1, "title": "One", "start_s": 0.0, "end_s": 30.0, "score": 0.9, "status": "kept"}
    ctx.write_json("clip_plan.json", [clip])
    ClipParams(source="x", channel=ctx.channel.slug, rights_confirmed=True, **params).save(ctx.job_dir)  # type: ignore[arg-type]
    sc.LayoutStage().run(ctx)
    return ctx, ClipLayout.model_validate(ctx.read_json("clip_layout.json"))


# ---------- 02-04: a screen keeps its whole width ----------
def test_a_video_without_faces_is_shown_whole(tmp_home: Path) -> None:
    _, out = run_layout(tmp_home, analysis([], seen((0, 60, []))))
    assert out.crops[0].region.w == W, "the sides of the screen are cut off"
    assert out.note is None  # nothing is lost, so nothing to say
    tpl = lay.load_templates()[out.per_clip["1"]]
    panel = lay.canvas_panels(tpl, out.crops[0])["fg"]
    assert panel.w == CANVAS_W and panel.h == 608
    assert 220 <= panel.y and panel.bottom < lay.caption_y_pct(tpl, out.crops[0]) / 100 * 1920


def test_a_centre_crop_is_only_made_when_asked_for_and_is_reported(tmp_home: Path) -> None:
    ctx, out = run_layout(tmp_home, analysis([], seen((0, 60, []))), template="center_crop")
    assert out.per_clip == {"1": "center_crop"} and out.crops[0].region.w < W / 2
    assert "only the middle of the picture" in out.notes["1"]
    assert "only the middle" in report.report_text(report.build_report(ctx))


@pytest.mark.parametrize(("w", "h"), [(1920, 1080), (1280, 1024), (1080, 1080), (1080, 1920), (3440, 1440)])
def test_the_whole_frame_fits_between_the_safe_margins(w: int, h: int) -> None:
    tpl = lay.load_templates()["whole_frame"]
    crop = lay.plan_layout("whole_frame", w, h, ClipLayout(template="whole_frame"), t_start=0, t_end=5)[0]
    p = lay.canvas_panels(tpl, crop)["fg"]
    assert p.w / p.h == pytest.approx(w / h, rel=0.01)
    assert p.x >= 0 and p.right <= CANVAS_W and p.y >= 220 and p.bottom <= 1920 - 320


# ---------- 02-05: shot by shot ----------
def test_a_podcast_cut_between_two_cameras_follows_whoever_is_shown(tmp_home: Path) -> None:
    """Each face is there half the time, so no face is "stable" over the video."""
    faces = seen((0, 10, [LEFT]), (10, 20, [RIGHT]), (20, 30, [LEFT, RIGHT]))
    _, out = run_layout(tmp_home, analysis([10.0, 20.0], faces))
    by_shot = {c.t_start: c for c in out.crops if c.cut or c.t_start == 0.0}
    assert [by_shot[t].template for t in (0.0, 10.0, 20.0)] == [
        "talking_head", "talking_head", "podcast_stacked"]  # fmt: skip
    for t, face in ((0.0, LEFT), (10.0, RIGHT)):
        crop = by_shot[t].region
        assert crop.x <= face.x and face.right <= crop.right
    assert out.note is None


def test_broll_between_two_shots_of_a_speaker_is_shown_whole() -> None:
    an = analysis([10.0, 15.0], seen((0, 10, [LEFT]), (10, 15, []), (15, 30, [LEFT])))
    got = framing.frame_clip(an, 0.0, 30.0, "auto", anything)
    assert got is not None and got.template == "talking_head"
    assert [(s[0].template, s[0].t_start) for s in rd.shots_of(got.crops)] == [
        ("talking_head", 0.0), ("whole_frame", 10.0), ("talking_head", 15.0)]  # fmt: skip


def test_a_speaker_who_walks_about_is_followed() -> None:
    walk = [SeenFrame(t=float(t), boxes=[Rect(x=60 + 35 * t, y=200, w=150, h=180)], motion=[1.0])
            for t in range(30)]  # fmt: skip
    got = framing.frame_clip(analysis([], walk), 0.0, 30.0, "auto", anything)
    assert got is not None and got.template == "talking_head"
    assert got.crops[-1].region.x - got.crops[0].region.x > 400


def test_a_tiny_face_beside_the_slides_is_not_the_subject() -> None:
    corner = Rect(x=1180, y=600, w=70, h=80)
    got = framing.frame_clip(analysis([], seen((0, 30, [corner]))), 0.0, 30.0, "auto", anything)
    assert got is not None and got.template == "whole_frame"


def test_very_short_shots_are_framed_with_their_neighbour() -> None:
    assert framing.shots_in([5.0, 5.5, 9.0, 29.5], 0.0, 30.0) == [(0.0, 5.0), (5.0, 9.0), (9.0, 30.0)]
    assert framing.shots_in([], 3.0, 9.0) == [(3.0, 9.0)]


def test_a_corner_box_without_a_face_is_no_face_cam() -> None:
    box = Rect(x=944, y=16, w=320, h=180)
    inside = Rect(x=1050, y=50, w=90, h=100)
    minimap = framing.frame_clip(analysis([], seen((0, 30, [])), facecam=box), 0.0, 30.0, "auto", anything)
    assert minimap is not None and minimap.template == "whole_frame" and "no face in it" in minimap.notes[0]
    cam = framing.frame_clip(analysis([], seen((0, 30, [inside])), facecam=box), 0.0, 30.0, "auto", anything)
    assert cam is not None and cam.template == "gaming_facecam" and cam.notes == []
    # no faces were looked for, or the owner says it is one: taken as it is
    for an, asked in ((analysis([], None, facecam=box), "auto"),
                      (analysis([], seen((0, 30, [])), facecam=box), "gaming_facecam")):  # fmt: skip
        got = framing.frame_clip(an, 0.0, 30.0, asked, anything)
        assert got is not None and got.template == "gaming_facecam"


def test_the_owners_layout_is_used_in_the_shots_it_fits() -> None:
    an = analysis([10.0], seen((0, 10, [LEFT, RIGHT]), (10, 30, [])))
    got = framing.frame_clip(an, 0.0, 30.0, "podcast_single", anything)
    assert got is not None
    assert [s[0].template for s in rd.shots_of(got.crops)] == ["podcast_single", "whole_frame"]
    assert got.notes == []
    none = framing.frame_clip(analysis([], seen((0, 30, []))), 0.0, 30.0, "podcast_single", anything)
    assert none is not None
    assert none.notes == ["NS-W402: podcast_single does not apply here, used whole_frame"]


def test_a_channel_that_allows_only_face_layouts(tmp_home: Path) -> None:
    an = analysis([10.0], seen((0, 10, []), (10, 30, [LEFT])))
    _, out = run_layout(tmp_home, an, allowed=["clip_talking_head"])
    assert out.per_clip == {"1": "talking_head"} and "shown whole" in out.notes["1"]
    with pytest.raises(StudioError) as e:
        run_layout(tmp_home, analysis([], seen((0, 60, []))), allowed=["clip_talking_head"])
    assert e.value.code == "NS-E320" and "clip_center_crop" in e.value.detail


def test_an_analysis_made_before_still_works() -> None:
    old = analysis([], None, faces=[{"t": float(t), "boxes": [LEFT.model_dump(), RIGHT.model_dump()],
                                     "speaking": 0} for t in range(60)], n_stable_faces=2)  # fmt: skip
    got = framing.frame_clip(old, 0.0, 30.0, "auto", anything)
    assert got is not None and got.template == "podcast_stacked" and {c.speaking for c in got.crops} == {0}


def test_the_prompt_is_told_about_people_in_an_edited_video() -> None:
    cuts = [float(t) for t in range(5, 60, 5)]
    an = analysis(cuts, seen((0, 30, [LEFT]), (30, 60, [RIGHT])), scene_cuts_per_min=11.0)
    assert "people" in analyze.kind_of_video(an)
    assert "screen" in analyze.kind_of_video(analysis(cuts, seen((0, 60, [])), scene_cuts_per_min=11.0))


# ---------- the picture itself ----------
def test_a_still_stretch_before_a_glide_stays_still() -> None:
    """The old pan went from the middle of the still crop to the glide: four seconds of drifting."""
    crops = [Crop(t_start=0, t_end=10, region=Rect(x=100, y=0, w=404, h=720)),
             Crop(t_start=10, t_end=10.25, region=Rect(x=200, y=0, w=404, h=720)),
             Crop(t_start=10.25, t_end=20, region=Rect(x=300, y=0, w=404, h=720))]  # fmt: skip
    spec = rd.RenderSpec(video=Path("v.mp4"), out=Path("o.mp4"), start=0, end=20, crops=crops, src_w=W,
                         src_h=H, template=lay.load_templates()["talking_head"])  # fmt: skip
    assert "if(lt(t,9.750),100,100+(200-100)*(t-9.750)/0.250)" in rd.build_filter_graph(spec)


@needs_ffmpeg
def test_a_face_that_never_rests_renders(tmp_path: Path) -> None:
    """One nested condition per step: FFmpeg stops at a hundred."""
    video = tmp_path / "v.mp4"
    _video(video, "testsrc2=s=640x360:r=30:d=60")
    crops = [Crop(t_start=i / 4, t_end=(i + 1) / 4, region=Rect(x=2 * (i % 100), y=0, w=202, h=360))
             for i in range(240)]  # fmt: skip
    spec = rd.RenderSpec(video=video, out=tmp_path / "o.mp4", start=0, end=60, crops=crops, src_w=640,
                         src_h=360, template=lay.load_templates()["talking_head"])  # fmt: skip
    assert abs(ffmpeg.duration_s(rd.render_clip(spec)) - 60) < 0.2


def _video(path: Path, *pictures: str) -> None:
    n = len(pictures)
    inputs = [a for p in pictures for a in ("-f", "lavfi", "-i", p)]
    graph = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0,format=yuv420p[v]"
    ffmpeg.run([*inputs, "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=48000",
                "-filter_complex", graph, "-map", "[v]", "-map", f"{n}:a", "-shortest",
                "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path)])  # fmt: skip


def _pixel(video: Path, t: float, x: int, y: int, tmp: Path) -> tuple[int, int, int]:
    raw = tmp / "px.raw"
    ffmpeg.run(["-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1", "-vf", f"crop=2:2:{x}:{y}",
                "-f", "rawvideo", "-pix_fmt", "rgb24", str(raw)])  # fmt: skip
    r, g, b = raw.read_bytes()[:3]
    return r, g, b


@needs_ffmpeg
def test_the_framing_jumps_on_the_frame_of_the_cut(tmp_path: Path) -> None:
    """Red with a green left third, then blue with a white right edge: each shot has its own framing."""
    video = tmp_path / "v.mp4"
    _video(video, "color=red:s=1280x720:r=30:d=4,drawbox=x=0:y=0:w=404:h=720:color=lime:t=fill",
           "color=blue:s=1280x720:r=30:d=3,drawbox=x=1200:y=0:w=80:h=720:color=white:t=fill")  # fmt: skip
    crops = [Crop(t_start=1, t_end=4, region=Rect(x=0, y=0, w=404, h=720), template="talking_head"),
             Crop(t_start=4, t_end=7, region=Rect(x=0, y=0, w=1280, h=720), template="whole_frame", cut=True)]
    spec = rd.RenderSpec(video=video, out=tmp_path / "o.mp4", start=1, end=7, crops=crops, src_w=W, src_h=H,
                         template=lay.load_templates()["talking_head"])  # fmt: skip
    out = rd.render_clip(spec)
    assert ffmpeg.video_size(out) == (1080, 1920) and abs(ffmpeg.duration_s(out) - 6.0) < 0.1
    r, g, b = _pixel(out, 2.95, 540, 960, tmp_path)  # the last frame of the first shot
    assert g > 180 and r < 90 and b < 90
    r, g, b = _pixel(out, 2.99, 540, 910, tmp_path)  # the first frame of the second
    assert b > 180 and r < 90 and g < 90
    assert min(_pixel(out, 4.0, 1050, 910, tmp_path)) > 180  # its right edge is in the picture


class _ByColour:
    """A face on the left while the picture is red, on the right while it is blue."""

    def detect(self, frame_bgr: np.ndarray) -> list[detect.BoxT]:
        b, _, r = frame_bgr[10, 10]
        return [(100, 100, 80, 90)] if r > b else [(450, 100, 80, 90)]


@needs_ffmpeg
def test_two_cameras_from_the_file_to_the_layout(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ctx(tmp_home, fmt="clip")
    video, wav = ctx.file("v.mp4"), ctx.file("audio.wav")
    _video(video, "color=red:s=1280x720:r=30:d=10", "color=blue:s=1280x720:r=30:d=10")
    ffmpeg.run(["-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
    ctx.write_json("source.json", {"source_id": "s", "path": str(video), "width": W, "height": H,
                                   "duration_s": 20.0, "fps": 30.0})  # fmt: skip
    clip = {"k": 1, "title": "One", "start_s": 0.0, "end_s": 20.0, "score": 0.9, "status": "kept"}
    ctx.write_json("clip_plan.json", [clip])
    ClipParams(source="x", channel=ctx.channel.slug, rights_confirmed=True).save(ctx.job_dir)
    monkeypatch.setattr(detect, "load_detector", lambda model: _ByColour())
    sc.AnalyzeStage().run(ctx)
    sc.LayoutStage().run(ctx)
    out = ClipLayout.model_validate(ctx.read_json("clip_layout.json"))
    assert out.per_clip == {"1": "talking_head"}
    assert [(c.t_start, c.region.x < 400) for c in out.crops] == [(0.0, True), (10.0, False)]


@needs_ffmpeg
def test_a_frame_is_sampled_at_its_own_second(tmp_path: Path) -> None:
    """FFmpeg's default rounding gives the frame half a second later: at a cut, the next shot."""
    video = tmp_path / "v.mp4"
    _video(video, "color=black:s=320x180:r=30:d=2.3", "color=white:s=320x180:r=30:d=2.7")
    frames = detect.sample_range(video, 0.0, 5.0, (320, 180), tmp_path / "t")
    assert [int(f.gray.mean()) > 128 for f in frames] == [False, False, False, True, True]
