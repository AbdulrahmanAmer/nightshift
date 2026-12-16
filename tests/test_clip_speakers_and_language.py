"""T13: caption colours never claim to know who speaks (02-06), and a language the installed speech model
cannot hear is said before the work, not after it (02-12)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from ns_common import ffmpeg
from ns_common.config import load_channel, save_channel, save_runtime
from ns_common.errors import NsError
from ns_common.models import Runtime, Segment, Transcript, Word
from ns_dashboard.errors import ApiError
from ns_studio.clipper import cli, source, transcribe_stage
from ns_studio.clipper import stages_clip as sc
from ns_studio.clipper.models import ClipParams
from ns_studio.media.caption_plan import speaker_plan
from tests.fixtures.clipper.make_sample import shared_sample
from tests.helpers import make_channel
from tests.test_clip_disk_and_uploads import ffmpeg_copy
from tests.test_clipper_stages import make_job
from tests.test_job_disk_room import make

needs_ffmpeg = pytest.mark.skipif(not ffmpeg.available(), reason="ffmpeg not available")


class Heard:
    """Stands in for the real transcriber; a pass over the sound is counted."""

    name = "whisper"

    def __init__(self) -> None:
        self.passes = 0


# ---------- 02-06 ----------
def one_person_with_pauses() -> Transcript:
    """What the speech model gives: three sentences, long pauses, a question, and no word on who speaks."""
    segs = [Segment(i=i, start=i * 10.0, end=i * 10.0 + 6, text=t) for i, t in
            enumerate(("So what happened next?", "Well, I opened the door.", "And nobody was there."))]
    words = [Word(w=f"w{n}", start=s.start + n * 0.4, end=s.start + n * 0.4 + 0.3, seg=s.i)
             for s in segs for n in range(14)]
    return Transcript(source="v.mp4", duration_s=30.0, segments=segs, words=words)


def test_pauses_and_questions_do_not_make_a_second_speaker() -> None:
    out = transcribe_stage.finalize(one_person_with_pauses())
    assert [s.speaker for s in out.segments] == [None, None, None]
    who = {s.i: s.speaker for s in out.segments}
    assert speaker_plan(out.words, [who[w.seg] for w in out.words], "clean_white") == ({}, [])


def test_speakers_a_transcript_really_names_are_kept() -> None:
    tr = one_person_with_pauses()
    tr.segments[0].speaker, tr.segments[1].speaker = 0, 1
    assert [s.speaker for s in transcribe_stage.finalize(tr).segments] == [0, 1, None]


# ---------- 02-12 ----------
def clip_job(tmp_path: Path, *, language: str = "en", model: str = "distil-large-v3") -> Any:
    ctx = make_job(tmp_path)
    ctx.channel.language = language
    ctx.runtime.whisper.model = model
    ctx.services.transcriber = Heard()  # type: ignore[assignment]
    return ctx


@needs_ffmpeg
@pytest.mark.parametrize("language", ["es", "pt-BR", "Japanese", "nl"])
def test_a_channel_language_the_model_cannot_hear_stops_before_the_video_is_touched(
    tmp_home: Path, tmp_path: Path, language: str
) -> None:
    ctx = clip_job(tmp_path, language=language)
    with pytest.raises(NsError) as e:
        sc.ImportStage().run(ctx)
    assert e.value.code == "NS-E405" and language in e.value.detail and "English" in e.value.detail
    assert not (ctx.paths.home / "imports" / "clipper").exists()


@needs_ffmpeg
@pytest.mark.parametrize(
    ("language", "model"), [("en-GB", "distil-large-v3"), ("es", "large-v3"), ("es", "tiny")]
)
def test_a_language_the_model_hears_goes_on(
    tmp_home: Path, tmp_path: Path, language: str, model: str
) -> None:
    ctx = clip_job(tmp_path, language=language, model=model)
    sc.ImportStage().run(ctx)
    assert ctx.file("source.json").exists()


def tagged(src: Path, dst: Path, language: str) -> Path:
    ffmpeg.run(["-i", str(src), "-t", "4", "-c", "copy", "-metadata:s:a:0", f"language={language}", str(dst)])
    return dst


@needs_ffmpeg
def test_a_video_marked_in_another_language_is_refused_before_it_is_copied(
    tmp_home: Path, tmp_path: Path
) -> None:
    ctx = clip_job(tmp_path)
    for tag, refused in (("spa", True), ("eng", False), ("und", False)):
        video = tagged(shared_sample().video, tmp_path / f"{tag}.mp4", tag)
        ClipParams(source=str(video), channel=ctx.channel.slug, rights_confirmed=True).save(ctx.job_dir)
        if refused:
            with pytest.raises(NsError) as e:
                sc.ImportStage().run(ctx)
            assert e.value.code == "NS-E405" and "spa" in e.value.detail
            assert not (ctx.paths.home / "imports" / "clipper").exists()
        else:
            sc.ImportStage().run(ctx)


@needs_ffmpeg
def test_a_link_in_another_language_gives_its_download_back(
    tmp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = clip_job(tmp_path)
    link = ClipParams(source="https://example.com/v", channel=ctx.channel.slug, rights_confirmed=True)
    link.save(ctx.job_dir)

    def download(url: str, dest: Path, progress: Any) -> Path:
        dest.mkdir(parents=True)
        said = json.dumps({"title": "T", "language": "es-MX"})
        (dest / "source.info.json").write_text(said, encoding="utf-8")
        return ffmpeg_copy(shared_sample().video, dest / "source.mp4")

    monkeypatch.setattr(source, "import_url", download)
    with pytest.raises(NsError) as e:
        sc.ImportStage().run(ctx)
    assert e.value.code == "NS-E405" and "es-MX" in e.value.detail
    assert not list((ctx.paths.home / "imports").rglob("source.mp4"))


@needs_ffmpeg
def test_a_finished_transcript_is_not_refused_when_its_clips_are_cut_again(
    tmp_home: Path, tmp_path: Path
) -> None:
    ctx = clip_job(tmp_path)
    sc.ImportStage().run(ctx)
    ctx.channel.language = "es"
    sc.ImportStage().run(ctx)


def spanish_home(paths: Any, *, model: str) -> None:
    rt = Runtime.default("cpu-dev")
    rt.whisper.model = model
    save_runtime(paths, rt)
    save_channel(paths, make_channel().model_copy(update={"language": "es"}))


def test_the_command_says_it_before_a_job_exists(tmp_home: Path, tmp_path: Path) -> None:
    from ns_common.paths import Paths

    paths = Paths.from_env()
    paths.ensure()
    spanish_home(paths, model="distil-large-v3")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    args = [str(video), "--channel", make_channel().slug, "--confirm-rights"]
    out = CliRunner().invoke(cli.app, args)
    assert out.exit_code == 1 and "NS-E405" in out.output and "English" in out.output
    assert not list(paths.job_dir("x").parent.glob("*"))


def test_the_dashboard_says_it_before_the_video_is_sent(tmp_home: Path) -> None:
    d = make(tmp_home)
    slug = make_channel().slug
    spanish_home(d.state.paths, model="distil-large-v3")
    assert load_channel(d.state.paths, slug).language == "es"
    d.state.fake_services = False
    body = {"channel": slug, "rights_confirmed": True}
    with pytest.raises(ApiError) as e:
        d.jobs._clip_options(body)
    assert (e.value.status, e.value.code) == (422, "NS-E405") and "English" in e.value.message
    spanish_home(d.state.paths, model="large-v3")
    assert d.jobs._clip_options(body)[0] == slug
    spanish_home(d.state.paths, model="distil-large-v3")
    d.state.fake_services = True
    assert d.jobs._clip_options(body)[0] == slug
