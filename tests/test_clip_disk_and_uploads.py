"""T13: room on the drive for long videos (02-09) and uploads that a refusal or a failure costs (07-09)."""

from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from ns_common import diskneed, ffmpeg
from ns_common.db import Db
from ns_common.errors import NsError
from ns_common.paths import Paths
from ns_dashboard.errors import ApiError
from ns_dashboard.handlers import Dashboard, build_state
from ns_dashboard.supervisor_link import SupervisorLink
from ns_dashboard.uploads import UploadManager, adopt_upload, find_source
from ns_studio.clipper import source
from ns_studio.clipper import stages_clip as sc
from ns_studio.clipper.models import ClipParams
from ns_studio.stages import run_stage
from tests.helpers import make_ctx
from tests.test_clipper_stages import make_job
from tests.test_clipper_stages import run_through as run_to
from tests.test_job_disk_room import free_space, make

needs_ffmpeg = pytest.mark.skipif(not ffmpeg.available(), reason="ffmpeg not available")
WEEK = source.KEEP_SOURCE_S


# ---------- 02-09: the estimate ----------
def test_the_estimate_follows_the_length_of_the_video() -> None:
    hour, four = (diskneed.clip_need(6, video_s=h * 3600.0).total for h in (1, 4))
    assert four - hour >= 3 * 3600 * 32_000  # the 16 kHz audio alone
    link = diskneed.clip_need(6, url_source=True, video_s=7200.0)
    part = next(p for p in link.parts if p.key == "source")
    assert part.bytes >= 7200 * 4_000_000 / 8  # 1080p at 4 Mbit/s
    assert diskneed.clip_need(6, rerun=True, video_s=14400.0).total > diskneed.clip_need(6, rerun=True).total


def test_a_resumed_job_counts_its_own_video(tmp_home: Path) -> None:
    from ns_studio import diskroom

    ctx = make_ctx(tmp_home, fmt="clip")
    ClipParams(source="x", channel=ctx.channel.slug, max_clips=2).save(ctx.job_dir)
    ctx.write_json("source.json", {"duration_s": 14400.0})
    need = diskroom.story_need(ctx.paths, ctx.channel, "clip", resume_dir=ctx.job_dir)
    assert need is not None and need.total >= 14400 * 32_000


@needs_ffmpeg
def test_a_link_is_measured_again_once_its_video_is_here(
    tmp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_job(tmp_path)
    video = Path(ClipParams.load(ctx.job_dir).source)
    link = ClipParams(source="https://example.com/v", channel=ctx.channel.slug, rights_confirmed=True)
    link.save(ctx.job_dir)

    def download(url: str, dest: Path, progress: Any) -> Path:
        dest.mkdir(parents=True)
        return Path(os.path.realpath(ffmpeg_copy(video, dest / "source.mp4")))

    monkeypatch.setattr(source, "import_url", download)
    free_space(monkeypatch, 200 * diskneed.MIB)
    with pytest.raises(NsError) as e:
        sc.ImportStage().run(ctx)
    assert e.value.code == "NS-E104"
    assert not list((ctx.paths.home / "imports").rglob("source.mp4"))  # the room goes back to the owner


def ffmpeg_copy(src: Path, dst: Path) -> Path:
    dst.write_bytes(src.read_bytes())
    return dst


# ---------- 02-09: what stays on the drive ----------
@needs_ffmpeg
def test_the_home_holds_no_second_copy_of_a_video_on_the_same_drive(tmp_home: Path, tmp_path: Path) -> None:
    ctx = make_job(tmp_path)
    run_stage(ctx, sc.CLIP_STAGES[0])
    mine, copy = Path(ClipParams.load(ctx.job_dir).source), Path(ctx.read_json("source.json")["path"])
    assert mine != copy and os.path.samefile(mine, copy)


def test_half_a_copy_is_never_taken_for_the_video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_link(a: Any, b: Any) -> None:
        raise OSError("another drive")

    monkeypatch.setattr(source.os, "link", no_link)
    video, dest = tmp_path / "v.mp4", tmp_path / "home" / "source.mp4"
    video.write_bytes(b"x" * 100)
    dest.parent.mkdir()
    source.bring(video, dest)
    assert dest.read_bytes() == video.read_bytes() and not os.path.samefile(video, dest)
    dest.unlink()
    monkeypatch.setattr("ns_common.atomic.shutil.copyfileobj", lambda *a, **k: no_link(a, k), raising=False)
    monkeypatch.setattr("ns_common.atomic.os.replace", no_link)
    with pytest.raises(OSError):
        source.bring(video, dest)
    assert not dest.exists()


@needs_ffmpeg
def test_the_audio_goes_when_the_clips_are_out_and_a_rerun_repeats_nothing(
    tmp_home: Path, tmp_path: Path
) -> None:
    ctx = make_job(tmp_path)
    run_to(ctx, "clip_outbox")
    assert ctx.read_json("outbox/manifest.json") and not ctx.file("audio.wav").exists()
    ran = {st.name for st in sc.CLIP_STAGES if run_stage(ctx, st)}
    assert ran == {"clip_audio"}
    assert not ctx.file("audio.wav").exists()


@needs_ffmpeg
def test_an_old_copy_is_let_go_and_comes_back_for_another_layout(
    tmp_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_job(tmp_path)
    run_to(ctx, "clip_outbox")
    info = ctx.read_json("source.json")
    mine, copy = Path(ClipParams.load(ctx.job_dir).source), Path(info["path"])
    assert source.release_old_sources(ctx.paths) == [] and copy.exists()  # used just now
    old = time.time() - WEEK - 60
    os.utime(copy.parent / "source.json", (old, old))
    assert source.release_old_sources(ctx.paths) == [info["source_id"]]
    assert not copy.exists() and mine.exists()
    before = ctx.file("source.json").read_bytes()
    ClipParams(**{**vars(ClipParams.load(ctx.job_dir)), "template": "whole_frame"}).save(ctx.job_dir)
    ran = {st.name for st in sc.CLIP_STAGES if run_stage(ctx, st)}
    assert copy.exists() and ctx.file("source.json").read_bytes() == before
    assert "clip_transcribe" not in ran and "clip_render" in ran
    copy.unlink()
    mine.unlink()
    ClipParams(**{**vars(ClipParams.load(ctx.job_dir)), "template": "center_crop"}).save(ctx.job_dir)
    with pytest.raises(NsError) as e:
        run_stage(ctx, sc.CLIP_STAGES[0])
    assert e.value.code == "NS-E405" and "add the video again" in e.value.detail


def registered(tmp_home: Path, status: str, name: str = "src-0123456789") -> tuple[Paths, Path]:
    paths = Paths.from_env()
    paths.ensure()
    db = Db(paths.db_path)
    db.migrate()
    video = source.clipper_dir(paths, name) / "source.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"x")
    origin = tmp_home / f"{name}.mp4"
    origin.write_bytes(b"x")
    facts = {"origin": str(origin), "sha256": source.sha256_file(video)}
    (video.parent / "source.json").write_text(json.dumps(facts), encoding="utf-8")
    old = time.time() - WEEK - 60
    os.utime(video.parent / "source.json", (old, old))
    db.execute("INSERT INTO sources(source_id, path, imported_at, status) VALUES (?,?,'2026-01-01',?)",
               (name, str(video), status))  # fmt: skip
    db.close()
    return paths, video


def test_the_video_of_a_failed_job_and_a_file_elsewhere_are_never_deleted(
    tmp_home: Path, tmp_path: Path
) -> None:
    paths, failed = registered(tmp_home, "transcribed")
    paths, elsewhere = registered(tmp_home, "done", "src-elsewhere0")
    mine = tmp_path / "mine.mp4"
    mine.write_bytes(b"x")
    db = Db(paths.db_path)
    db.execute("UPDATE sources SET path = ? WHERE source_id = 'src-elsewhere0'", (str(mine),))
    db.close()
    assert source.release_old_sources(paths) == []
    assert failed.exists() and mine.exists() and elsewhere.exists()


@pytest.mark.parametrize("origin", ["gone.mp4", "https://example.com/v", "changed", "itself", None])
def test_the_only_copy_of_a_video_is_never_deleted(tmp_home: Path, origin: str | None) -> None:
    """An upload, a link, and a file that was moved or changed since: no other copy of the video exists."""
    paths, video = registered(tmp_home, "done")
    other = tmp_home / "other.mp4"
    other.write_bytes(b"y")
    named = {"changed": str(other), "itself": str(video)}.get(str(origin), origin)
    facts = video.parent / "source.json"
    was = facts.stat().st_mtime
    facts.write_text(json.dumps({"origin": named, "sha256": source.sha256_file(video)}), encoding="utf-8")
    os.utime(facts, (was, was))
    assert source.release_old_sources(paths) == [] and video.exists()


def test_a_job_that_starts_on_the_video_during_the_clean_up_keeps_it(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steps that interleave: the clean-up lists the old videos -> a new job marks one as used -> the clean-up
    comes to it. The list is slowed here so that the job is in the middle for sure."""
    paths, video = registered(tmp_home, "done")
    real = Db.close

    def job_starts(self: Db) -> None:
        real(self)
        source.mark_used(paths, "src-0123456789")

    monkeypatch.setattr(Db, "close", job_starts)
    assert source.release_old_sources(paths) == [] and video.exists()


def test_a_tight_drive_lets_go_of_old_copies_before_it_refuses(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_studio import diskroom

    paths, video = registered(tmp_home, "done")
    roomy = 10 * diskneed.GIB
    monkeypatch.setattr(diskneed, "free_bytes", lambda path, log=None: 0 if video.exists() else roomy)
    assert diskroom.require_clip_room(paths, None).ok


# ---------- 07-09: uploads ----------
def dashboard(tmp_home: Path) -> Dashboard:
    make(tmp_home)  # the channel
    return Dashboard(build_state(
        Paths.from_env(), fake_services=True, link=SupervisorLink("http://127.0.0.1:9", timeout_s=0.2)
    ))  # fmt: skip


def videos(paths: Paths) -> list[Path]:
    return [p for p in (paths.home / "imports" / "clipper").rglob("*") if p.is_file()]


@pytest.mark.parametrize("wrong", [{"template": "no-such"}, {"min_s": 60, "max_s": 20}, {"max_clips": 99}])
def test_a_refused_request_stores_nothing(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, wrong: dict[str, Any]
) -> None:
    dash = dashboard(tmp_home)
    stored: list[str] = []
    monkeypatch.setattr(dash.jobs, "import_stream", lambda name, fh: stored.append(name))
    body = {"channel": "after-dark", "rights_confirmed": True, **wrong}
    with pytest.raises(ApiError):
        dash.jobs.create_clip_from_stream(body, "v.mp4", io.BytesIO(b"x" * 100))
    assert stored == [] and videos(dash.state.paths) == []


def test_a_job_refused_after_the_video_arrived_takes_it_away_again(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dash = dashboard(tmp_home)

    def full(*a: Any, **k: Any) -> None:
        raise NsError("NS-E104", "filled up meanwhile", short="full")

    monkeypatch.setattr("ns_studio.diskroom.require_clip_room", full)
    body = {"channel": "after-dark", "rights_confirmed": True}
    with pytest.raises(ApiError) as e:
        dash.jobs.create_clip_from_stream(body, "v.mp4", io.BytesIO(b"x" * 100))
    assert e.value.status == 507 and videos(dash.state.paths) == []


def test_the_upload_route_gives_the_refused_video_back(tmp_home: Path) -> None:
    pytest.importorskip("multipart")
    from fastapi.testclient import TestClient

    from ns_dashboard.server import create_app

    make(tmp_home)
    paths = Paths.from_env()
    state = build_state(paths, fake_services=True, link=SupervisorLink("http://127.0.0.1:9", timeout_s=0.2))
    client = TestClient(create_app(paths, state=state), base_url="http://127.0.0.1:8100")
    client.headers["origin"] = "http://127.0.0.1:8100"
    sent = {"file": ("v.mp4", b"x" * 500, "video/mp4")}
    data = {"channel": "after-dark", "rights_confirmed": "true"}
    r = client.post("/api/jobs/clip", data={**data, "template": "no-such"}, files=sent)
    assert r.status_code in (400, 404, 422) and videos(paths) == []
    assert client.post("/api/jobs/clip", data=data, files=sent).status_code == 201
    assert len(videos(paths)) == 2  # the video and its note


def test_an_upload_is_good_for_a_second_try_after_its_job_failed(tmp_home: Path) -> None:
    dash = dashboard(tmp_home)
    paths = dash.state.paths
    up = UploadManager(paths)
    info = up.start("My talk.mp4", 5)
    up.append(info.upload_id, 0, b"video")
    up.complete(info.upload_id)
    body = {"channel": "after-dark", "rights_confirmed": True, "upload_id": info.upload_id}
    first = dash.jobs.create_clip(body)
    moved = adopt_upload(paths, Path(first["params"]["source_path"]))  # the job does this first, then fails
    assert moved.parent.name != info.upload_id
    again = dash.jobs.create_clip(body)
    assert Path(again["params"]["source_path"]) == moved
    assert up.status(info.upload_id).path == str(moved)
    assert adopt_upload(paths, moved) == moved  # the second job finds it in place


def test_a_note_cannot_point_outside_the_imports_folder(tmp_home: Path, tmp_path: Path) -> None:
    paths = Paths.from_env()
    up = UploadManager(paths)
    info = up.start("v.mp4", 1)
    (tmp_path / "source.mp4").write_bytes(b"secret")
    folder = paths.home / "imports" / "clipper" / info.upload_id
    (folder / "source.mp4.part").unlink()
    for away in (str(tmp_path / "source.mp4"), "../../../source.mp4", "..\\..\\x\\source.mp4"):
        (folder / "upload.json").write_text(json.dumps({"moved_to": away}), encoding="utf-8")
        assert find_source(paths, info.upload_id) is None
