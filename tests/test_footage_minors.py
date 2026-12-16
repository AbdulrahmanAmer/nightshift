"""T12 minors: 03-09 (the fallback beat), 03-10 (thumbnails), 03-08 (the black check's holes)."""

from __future__ import annotations

from pathlib import Path

from ns_studio.media.clips import fallback_beat
from ns_studio.media.transcribe import Word
from tests.helpers import make_channel, make_ctx


def test_the_fallback_beat_takes_its_words_from_the_narration_and_its_mood_from_the_channel(tmp_home: Path):
    ctx = make_ctx(tmp_home)  # niche: "original short horror fiction set in everyday places"
    text = "The lighthouse keeper heard the lighthouse bell ring. Nobody rang the bell. The keeper froze."
    words = [Word(w, i * 0.3, i * 0.3 + 0.2, 0 if i < 7 else 1) for i, w in enumerate(text.split())]
    beat = fallback_beat(ctx, words)
    assert beat["keywords"][:2] == ["lighthouse", "keeper"] and len(beat["keywords"]) == 3
    assert beat["mood"] == "horror" and beat["sentence_start"] == 0 and beat["sentence_end"] == 1


def test_a_channel_that_is_not_horror_does_not_get_an_eerie_mood(tmp_home: Path):
    ctx = make_ctx(tmp_home, channel=make_channel(niche="slow home cooking for busy weeknights",
                                                  seed_keywords=["pasta", "garlic", "kitchen"]))
    beat = fallback_beat(ctx)
    assert beat["mood"] == "" and beat["keywords"] == ["pasta", "garlic", "kitchen"]


def test_the_thumbnails_stage_does_not_read_the_whole_master_to_know_whether_it_is_up_to_date(
    tmp_home: Path, monkeypatch
):
    """03-10: `inputs_hash` read every input file whole; a 15 minute master is over a gigabyte."""
    from ns_studio.media.thumbnails import ThumbnailsStage
    from ns_studio.stages import inputs_hash

    ctx = make_ctx(tmp_home, fmt="master_first")
    ctx.subdir("long")
    ctx.file("long/master.mp4").write_bytes(b"not a video, but big in real life")
    ctx.write_json("render/long.json", {"path": "m", "duration_s": 600.0, "chapters": 5, "shots": 90})
    ctx.write_json("clips/shots.json", {"long": {"shots": [{"clip_id": "a"}]}})
    ctx.write_json("seo_long.json", {"title": "A title"})
    real = Path.read_bytes

    def no_master(self: Path) -> bytes:
        assert self.name != "master.mp4", "the master was read whole"
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", no_master)
    first = inputs_hash(ctx, ThumbnailsStage())
    assert inputs_hash(ctx, ThumbnailsStage()) == first
    ctx.write_json("clips/shots.json", {"long": {"shots": [{"clip_id": "b"}]}})  # other footage: new frames
    assert inputs_hash(ctx, ThumbnailsStage()) != first


def test_a_job_without_ffmpeg_says_that_its_footage_is_not_checked_for_black(tmp_home: Path, monkeypatch):
    """03-08 hole 1: with no FFmpeg the probe was dropped without a word."""
    import json

    from ns_common import ffmpeg as ff
    from ns_studio.media.clips import job_probe
    from ns_studio.media.presets import visual_treatment

    ctx = make_ctx(tmp_home)
    treatment = visual_treatment(ctx.combo.visual_treatment)
    monkeypatch.setattr(ff, "available", lambda: False)
    assert job_probe(ctx, treatment, (1080, 1920)) is None
    events = [json.loads(line) for f in ctx.paths.logs.glob("studio-*.jsonl")
              for line in f.read_text(encoding="utf-8").splitlines()]
    off = [e for e in events if e["event"] == "clip_black_check_off"]
    assert len(off) == 1 and off[0]["level"] == "WARN"
    monkeypatch.setattr(ff, "available", lambda: True)
    assert callable(job_probe(ctx, treatment, (1080, 1920)))
