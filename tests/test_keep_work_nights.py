"""T04 at the level of a night and of `studio run`: one failed job never stops the others, and a job a passing
problem stopped is continued by the next night from the item it reached. The network is a fake footage site
whose line can be cut, the story model a fake that can be killed."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ns_common.db import Db
from ns_common.errors import NsError
from ns_common.paths import Paths
from ns_studio import daily, jobs, ownership
from ns_studio import orchestrator as orch
from ns_studio.channels import cadence, crud
from ns_studio.errors import StudioError
from ns_studio.media.clips import ClipsStage
from ns_studio.stages import REGISTRY, StageState
from tests.helpers import make_channel
from tests.test_keep_work import Line, _two_part_job


def _home(**kw: Any) -> tuple[Paths, Db]:
    paths = Paths.from_env()
    paths.ensure()
    db = Db(paths.db_path)
    db.migrate()
    created = (datetime.now(UTC) - timedelta(weeks=11)).isoformat(timespec="seconds")
    crud.add_channel(paths, db, make_channel(**{"format": "shorts_only", "created_at": created, **kw}))
    return paths, db


def _card(db: Db, job_id: str) -> dict[str, Any]:
    (row,) = [r for r in db.query("select * from dashboard_jobs") if job_id in r["params_json"]]
    return {"message": row["message"], "status": row["status"], **json.loads(row["params_json"])["result"]}


class Night:
    """A shorts_only plan of three stages: scenes (story model, saved one by one), the real `clips` stage and
    a last one that records the video. `on_scene(ctx, n)` may raise before scene `n` is written."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.line = Line()
        self.written: list[tuple[str, int]] = []
        self.on_scene: Any = lambda _ctx, _n: None
        self.on_clips: Any = lambda _ctx: None
        night = self

        class Scenes:
            name, tenant, inputs, outputs = "t04_scenes", "llama", (), ("visual_plan.json",)

            def run(self, ctx: Any) -> None:
                for n in (1, 2, 3):
                    if not ctx.file(f"scene{n}.txt").exists():
                        night.on_scene(ctx, n)
                        ctx.file(f"scene{n}.txt").write_text("x", encoding="utf-8")
                        night.written.append((ctx.job_id, n))
                _two_part_job(ctx)

        class Clips(ClipsStage):
            def run(self, ctx: Any) -> None:
                night.on_clips(ctx)
                super().run(ctx)

        class Last:
            name, tenant, inputs, outputs = "t04_last", None, ("clips/shots.json",), ("last.json",)

            def run(self, ctx: Any) -> None:
                ctx.write_json("last.json", {})
                ctx.db.execute(
                    "insert or ignore into outputs(output_id, job_id, channel, kind, title, path, created_at)"
                    " values (?,?,?,?,?,?,?)",
                    (f"{ctx.job_id}/s1", ctx.job_id, ctx.channel.slug, "short", "t",
                     str(ctx.file("last.json")), datetime.now(UTC).isoformat(timespec="seconds")),
                )

        for stage in (Scenes(), Clips(), Last()):
            monkeypatch.setitem(REGISTRY, stage.name, stage)
        monkeypatch.setitem(orch.FORMAT_STAGES, "shorts_only", ["t04_scenes", "clips", "t04_last"])
        monkeypatch.setattr(jobs, "STAGE_MODULES", ())
        from ns_common import ffmpeg as ff

        monkeypatch.setattr(ff, "available", lambda: False)  # the clips are a few bytes, not videos

    def run(self, **kw: Any) -> dict[str, Any]:
        env = jobs.open_env(light=True)
        env.services.clip_sources = [self.line]  # type: ignore[list-item]
        return daily.run_daily(env, rng=random.Random(3), **kw)


@pytest.fixture
def night(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> Night:
    return Night(monkeypatch)


# ---------------------------------------------------------------- the proof of the brief
def test_the_model_dies_and_the_network_is_cut_in_the_first_job_and_every_job_is_made(night: Night) -> None:
    _home()
    hits: list[str] = []

    def kill(_ctx: Any, n: int) -> None:
        if n == 2 and "killed" not in hits:
            hits.append("killed")
            raise NsError("NS-E301", "connection refused") from httpx.ConnectError("refused")

    def cut(_ctx: Any) -> None:
        if "cut" not in hits:  # the line goes after the first part's search and files
            hits.append("cut")
            night.line.cut = range(night.line.asked + 5, night.line.asked + 6)

    night.on_scene, night.on_clips = kill, cut
    report = night.run()
    assert hits == ["killed", "cut"] and report["failures"] == []
    made = [j["job_id"] for j in report["jobs"]]
    assert len(made) >= 2, "the night planned more than one job"
    assert sorted(night.written) == sorted((j, n) for j in made for n in (1, 2, 3)), "no scene written twice"
    assert len(night.line.files) == len(set(night.line.files)), "no clip downloaded twice"


def test_an_outage_longer_than_the_tries_leaves_the_job_to_the_next_night_and_the_others_are_made(
    night: Night,
) -> None:
    paths, db = _home()
    first: list[str] = []

    def down(ctx: Any) -> None:
        first[:] = first or [ctx.job_id]
        # one search and some files of the first part arrive, then nothing for the rest of this job
        night.line.cut = range(night.line.asked + 3, 10**6) if ctx.job_id == first[0] else range(0)

    night.on_clips = down
    report = night.run()
    (failure,) = report["failures"]
    assert failure["job_id"] == first[0] and failure["code"] == "NS-E503", "the report says it failed"
    others = [j["job_id"] for j in report["jobs"]]
    assert others and first[0] not in others, "the next job still ran"
    rec = ownership.read_record(paths, first[0]) or {}
    assert (rec["state"], rec["interrupted_at_stage"], rec["passing_stops"]) == ("interrupted", "clips", 1)
    card = _card(db, first[0])
    assert card["status"] == "failed" and "The next nightly run continues it" in card["message"]
    assert "Network request failed" in card["message"], card["message"]

    written = list(night.written)
    order: list[str] = []
    night.on_clips = lambda ctx: (order.append(ctx.job_id), setattr(night.line, "cut", range(0)))
    again = night.run(now=datetime.now(UTC) + timedelta(hours=1))
    assert order[0] == first[0], "it goes first"
    assert again["jobs"][0]["job_id"] == first[0] and again["jobs"][0]["resumed"] is True
    assert [w for w in night.written if w[0] == first[0]] == [w for w in written if w[0] == first[0]]
    assert _card(db, first[0])["status"] == "done"


def test_a_job_a_passing_problem_stops_every_night_is_left_to_retry_after_three(night: Night) -> None:
    paths, db = _home()
    tried: list[str] = []

    def never(ctx: Any) -> list[str]:
        tried.append(ctx.job_id)
        if ctx.job_id == tried[0]:
            raise NsError("NS-E503", "no network")
        return orch.run_job(ctx)

    start = datetime.now(UTC)
    for n in range(ownership.PASSING_STOPS_MAX + 1):
        night.run(run_fn=never, now=start + timedelta(minutes=n))
    assert tried.count(tried[0]) == ownership.PASSING_STOPS_MAX
    card = _card(db, tried[0])
    assert ownership.PASSING_SPENT in card["message"] and "Press Retry" in card["message"]
    assert not [r for r in ownership.pending_resumes(paths, db) if r["id"] == tried[0]]
    with pytest.raises(NsError), ownership.hold_job(paths, tried[0]):  # the owner's Retry: counted anew
        raise NsError("NS-E503", "no network")
    assert (ownership.read_record(paths, tried[0]) or {})["passing_stops"] == 0


def test_a_lasting_error_is_not_continued_by_the_next_night(night: Night) -> None:
    paths, db = _home()

    def refused(_ctx: Any) -> list[str]:
        raise NsError("NS-E502", "wrong key")

    report = night.run(run_fn=refused)
    assert {f["code"] for f in report["failures"]} == {"NS-E502"} and len(report["failures"]) >= 2
    assert ownership.pending_resumes(paths, db) == []


def test_a_paused_channel_keeps_its_stopped_job_waiting(night: Night) -> None:
    """The next night never goes round a pause to continue a job the network stopped."""
    paths, db = _home()
    first: list[str] = []

    def down(ctx: Any) -> list[str]:
        first[:] = first or [ctx.job_id]
        raise NsError("NS-E503", "no network")

    night.run(run_fn=down)
    crud.edit_channel(paths, db, "after-dark", {"status": "paused"})
    ran: list[str] = []
    night.run(run_fn=lambda ctx: ran.append(ctx.job_id) or [])
    assert ran == [] and "channel" in _card(db, first[0])["message"]


# ---------------------------------------------------------------- 04-08, 04-09
def test_a_night_whose_publish_times_cannot_be_set_still_ends_well_with_its_backup(
    night: Night, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_k: Any) -> int:
        raise OSError("the sheet is held by another program")

    _home()
    monkeypatch.setattr(daily, "apply_publish_times", broken)
    report = night.run()
    assert report["jobs"] and report.get("failed") is None and report["backup"]
    assert "held by another program" in report["publish_times_failed"]


def test_a_second_night_on_one_date_keeps_the_report_of_the_first(night: Night) -> None:
    paths, _db = _home()
    now = datetime.now(UTC).replace(hour=3)
    one, two = night.run(now=now), night.run(now=now + timedelta(minutes=5))
    newest = json.loads((paths.logs / f"nightly-{now:%Y%m%d}.json").read_text(encoding="utf-8"))
    kept = json.loads((paths.logs / f"nightly-{now:%Y%m%d}-{one['run_id']}.json").read_text(encoding="utf-8"))
    assert (newest["run_id"], kept["run_id"]) == (two["run_id"], one["run_id"])


@pytest.mark.parametrize("text", ['{"ideas": {"sta', "[]", '{"ideas": 1}'])
def test_a_stage_record_that_is_not_whole_is_an_empty_one(tmp_path: Path, text: str) -> None:
    (tmp_path / "stage_state.json").write_text(text, encoding="utf-8")
    state = StageState.load(tmp_path)
    assert state.entries == {} and state.damaged
    assert not StageState.load(tmp_path / "none").damaged


def test_removing_a_story_takes_its_retry_card_with_it(night: Night) -> None:
    from ns_studio import removal

    paths, db = _home()
    first: list[str] = []

    def down(ctx: Any) -> list[str]:
        first[:] = first or [ctx.job_id]
        raise NsError("NS-E503", "no network")

    night.run(run_fn=down)
    db.execute(
        "insert into stories(job_id, channel, format, text, word_count, opening_line, embedding, created_at)"
        " values (?,?,?,'x',1,'x',x'00',?)",
        (first[0], "after-dark", "shorts_only", datetime.now(UTC).isoformat()),
    )
    assert _card(db, first[0])
    removal.remove_story(paths, db, first[0])
    assert not [r for r in db.query("select * from dashboard_jobs") if first[0] in r["params_json"]]


# ---------------------------------------------------------------- 04-05, 08b-09
def test_no_channel_takes_a_video_type_nothing_can_be_made_of(tmp_home: Path) -> None:
    paths, db = _home()
    with pytest.raises(StudioError, match="NS-E320"):
        crud.edit_channel(paths, db, "after-dark", {"format": "series_compilation"})
    with pytest.raises(StudioError, match="NS-E320"):
        crud.add_channel(paths, db, make_channel(slug="second", niche="other", format="series_compilation"))


def test_a_hand_written_profile_of_that_type_begins_no_job_and_says_why(tmp_home: Path) -> None:
    paths, db = _home()
    f = paths.channel_file("after-dark")
    text = f.read_text(encoding="utf-8").replace("shorts_only", "series_compilation")
    f.write_text(text, encoding="utf-8")
    why: dict[str, str] = {}
    assert cadence.plan_daily(paths, db, why=why) == [] and "series_compilation" in why["after-dark"]
    ch = crud.edit_channel(paths, db, "after-dark", {"status": "active"})  # still editable
    with pytest.raises(NsError, match="NS-E306"):
        jobs.make_job(jobs.open_env(light=True), ch, "series_compilation")
    assert not list(paths.jobs_dir.iterdir()) and not db.query("select * from combos")


# ---------------------------------------------------------------- 04-04: `studio run`
def _studio_run(monkeypatch: pytest.MonkeyPatch, error: Exception, *args: str) -> tuple[Any, list[str]]:
    from ns_studio import cli

    ran: list[str] = []

    def guarded(ctx: Any, **_k: Any) -> list[str]:
        ran.append(ctx.job_id)
        if len(ran) == 1:
            raise error
        return ["x"]

    monkeypatch.setattr(cli, "run_job_guarded", guarded)
    return CliRunner().invoke(cli.app, ["run", "--fake-services", "--format", "shorts_only", *args]), ran


@pytest.mark.parametrize("error", [NsError("NS-E402", "no clip"), RuntimeError("a bug")])
def test_one_failed_job_does_not_stop_the_others_of_a_run_and_the_run_still_fails(
    night: Night, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    _home()
    res, ran = _studio_run(monkeypatch, error, "--count", "3")
    assert len(ran) == 3 and res.exit_code == 1
    assert res.output.count(" done: ") == 2 and "1 of 3 jobs failed" in res.output
    assert "error NS-" in res.output


def test_a_run_stops_when_the_card_is_not_free(night: Night, monkeypatch: pytest.MonkeyPatch) -> None:
    _home()
    res, ran = _studio_run(monkeypatch, NsError("NS-E201", "busy"), "--count", "3")
    assert len(ran) == 1 and res.exit_code == 1 and "NS-E201" in res.output
