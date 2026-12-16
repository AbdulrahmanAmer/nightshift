# ruff: noqa: E501
"""The server half of the page faults 09-02, 09-03, 09-08, 09-12 and 09-21 (the pages read these fields)."""

import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")

from ns_common.errors import NsError, describe  # noqa: E402
from ns_common.logging import NsLogger  # noqa: E402
from ns_common.paths import Paths  # noqa: E402
from ns_dashboard.errors import ApiError  # noqa: E402
from ns_dashboard.events import EventHub  # noqa: E402
from ns_dashboard.fakes import seed_channel, seed_output  # noqa: E402
from ns_dashboard.jobs import JobControl, JobStore, JobWorker, make_gpu_gate  # noqa: E402
from ns_dashboard.state import open_db  # noqa: E402
from tests.test_dashboard_api import make_env  # noqa: E402
from tests.test_dashboard_url_clips import URL, body, code_of, make  # noqa: E402

STAGES = ["import", "transcribe", "select", "render"]


def build(handlers: dict[str, Any], **kw: Any):
    paths = Paths.from_env()
    store = JobStore(open_db(paths))
    worker = JobWorker(store, handlers, EventHub(), NsLogger("dashboard", paths.logs), **kw)
    return store, worker, paths


# ------------------------------------------------------------------ 09-02 Cancel keeps the stage


def test_after_cancel_the_job_keeps_its_stage_step_and_steps_and_the_message_stays_readable(tmp_home: Path):
    seen: list[dict[str, Any]] = []

    def handler(ctl: JobControl) -> None:
        for name in ctl.stages(STAGES):
            if name == "transcribe":
                assert worker.cancel(ctl.job_id) == "cancelling"
                rec = store.get(ctl.job_id)
                assert rec is not None
                seen.append(rec.to_dict())

    store, worker, _ = build({"clip": handler})
    store.create("clip", "c", {})
    worker.run_next()
    (row,) = seen
    assert row["message"] == "Cancelling after the current stage..."
    assert row["cancel_requested"] is True
    assert (row["stage"], row["step"], row["steps"]) == ("transcribe", 2, 4)


def test_a_cancelled_job_that_never_reported_a_stage_has_none_and_the_flag_clears_with_the_job(tmp_home: Path):
    seen: list[dict[str, Any]] = []

    def handler(ctl: JobControl) -> None:
        assert worker.cancel(ctl.job_id) == "cancelling"
        rec = store.get(ctl.job_id)
        assert rec is not None
        seen.append(rec.to_dict())
        ctl.check_cancel()

    store, worker, _ = build({"clip": handler})
    job = store.create("clip", "c", {})
    worker.run_next()
    assert (seen[0]["stage"], seen[0]["step"], seen[0]["steps"]) == (None, None, None)
    done = store.get(job.job_id)
    assert done is not None and done.status == "cancelled"
    assert done.to_dict()["stage"] is None


# ------------------------------------------------------------------ 09-03 what holds a waiting job, and since when


def test_a_job_waiting_for_the_card_says_what_holds_it_and_since_when_and_goes_on_clear(tmp_home: Path):
    owners = ["studio:ab12", "studio:ab12", None]
    waits: list[dict[str, Any]] = []

    def sleeper(_s: float) -> None:
        rec = store.running()
        assert rec is not None
        waits.append(rec.to_dict())

    after: list[dict[str, Any]] = []

    def handler(ctl: JobControl) -> dict[str, Any]:
        rec = store.get(ctl.job_id)
        assert rec is not None
        after.append(rec.to_dict())
        return {}

    gate = make_gpu_gate(lambda: {"gpu_owner": owners.pop(0) if owners else None}, sleeper=sleeper, poll_s=2.0)
    store, worker, _ = build({"run": handler}, gpu_gate=gate)
    job = store.create("run", "c", {})
    queued = store.get(job.job_id)
    assert queued is not None and queued.to_dict()["waiting_for"] is None
    worker.run_next()
    assert [w["waiting_for"] for w in waits] == ["studio:ab12", "studio:ab12"]
    since = {w["waiting_since"] for w in waits}
    assert len(since) == 1 and next(iter(since)), "the time it began to wait is kept while it keeps waiting"
    assert after[0]["waiting_for"] is None and after[0]["waiting_since"] is None, "cleared as soon as the job goes on"
    done = store.get(job.job_id)
    assert done is not None and done.to_dict()["waiting_for"] is None


@pytest.mark.parametrize("how", ["gives_up", "cancelled"])
def test_the_wait_is_cleared_when_the_job_ends_by_failing_or_being_cancelled(tmp_home: Path, how: str):
    def sleeper(_s: float) -> None:
        if how == "cancelled":
            worker.cancel_running()

    gate = make_gpu_gate(lambda: {"gpu_owner": "code"}, sleeper=sleeper, poll_s=10, max_wait_s=30)
    store, worker, _ = build({"run": lambda ctl: {}}, gpu_gate=gate)
    job = store.create("run", "c", {})
    worker.run_next()
    rec = store.get(job.job_id)
    assert rec is not None and rec.status == ("failed" if how == "gives_up" else "cancelled")
    d = rec.to_dict()
    assert d["waiting_for"] is None and d["waiting_since"] is None


# ------------------------------------------------------------------ 09-08 an unexpected exception reads as a sentence


def test_an_unexpected_exception_ends_as_a_sentence_with_a_code_and_a_hint_and_keeps_the_raw_text(tmp_home: Path):
    def boom(ctl: JobControl) -> None:
        for name in ctl.stages(STAGES):
            if name == "select":
                raise KeyError("voice_id")

    store, worker, paths = build({"clip": boom})
    job = store.create("clip", None, {})
    worker.run_next()
    rec = store.get(job.job_id)
    assert rec is not None and rec.status == "failed"
    known = describe("NS-E327")
    assert rec.message == known.message
    for raw in ("KeyError", "voice_id"):
        assert raw not in rec.message
    error = (rec.result or {})["error"]
    assert error["code"] == "NS-E327" and error["hint"] == known.hint and error["stage"] == "select"
    assert error["detail"] == "KeyError: 'voice_id'", "the raw type and text stay in the job's details"
    logged = "".join(p.read_text(encoding="utf-8", errors="replace") for p in paths.logs.glob("*") if p.is_file())
    assert "KeyError" in logged and "voice_id" in logged and "NS-E327" in logged, "and in the log"


def test_a_coded_error_and_a_missing_handler_keep_their_own_words(tmp_home: Path):
    def coded(ctl: JobControl) -> None:
        raise NsError("NS-E201", "held by opencode")

    store, worker, _ = build({"run": coded})
    a, b = store.create("run", None, {}), store.create("verify", None, {})  # no handler for verify
    worker.run_next()
    worker.run_next()
    ra, rb = store.get(a.job_id), store.get(b.job_id)
    assert ra is not None and rb is not None
    assert "NS-E201" in ra.message and (ra.result or {})["error"]["code"] == "NS-E201"
    assert rb.status == "failed" and (rb.result or {})["error"]["code"] == "NS-E327"
    assert "no handler for job kind 'verify'" in (rb.result or {})["error"]["detail"]


def _fail_clip(dash: Any, state: Any, job_id: str) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("kaput")

    state.adapters.clip.clip = boom
    state.worker.run_next()
    assert dash.jobs.get(job_id)["status"] == "failed"


def test_a_failed_clip_job_from_a_file_can_try_again_while_the_file_is_there(tmp_home: Path):
    dash, state = make(tmp_home)
    src = tmp_home / "talk.mp4"
    src.write_bytes(b"\0" * 64)
    job = dash.jobs.create_clip(body(path=str(src), max_clips=3, template="auto"))
    _fail_clip(dash, state, job["job_id"])
    again = dash.jobs.create_resume(job["job_id"])
    p = again["params"]
    assert again["kind"] == "clip" and again["status"] == "queued" and again["channel"] == "after-dark"
    assert p["source_path"] == str(src) and p["max_clips"] == 3 and p["resume_of"] == job["job_id"] and p["rights_confirmed"] is True
    assert code_of(dash.jobs.create_resume, job["job_id"]) == "already_queued"


def test_a_failed_clip_job_from_a_link_tries_the_link_again_with_its_own_download_folder(tmp_home: Path):
    dash, state = make(tmp_home)
    job = dash.jobs.create_clip(body(url=URL))
    _fail_clip(dash, state, job["job_id"])
    again = dash.jobs.create_resume(job["job_id"])
    assert again["params"]["url"] == URL and again["params"]["resume_of"] == job["job_id"]
    assert again["params"]["source_id"] != job["params"]["source_id"] and again["params"]["source_id"].startswith("src-")


def test_a_failed_clip_job_whose_file_is_gone_says_so(tmp_home: Path):
    dash, state = make(tmp_home)
    src = tmp_home / "gone.mp4"
    src.write_bytes(b"\0" * 64)
    job = dash.jobs.create_clip(body(path=str(src)))
    _fail_clip(dash, state, job["job_id"])
    src.unlink()
    with pytest.raises(ApiError) as ei:
        dash.jobs.create_resume(job["job_id"])
    assert ei.value.code == "cannot_resume" and "gone" in ei.value.message and ei.value.hint
    assert code_of(dash.jobs.create_resume, "clip-20260101-aaaa") == "not_found"


def test_a_clip_job_that_did_not_fail_cannot_be_tried_again(tmp_home: Path):
    dash, state = make(tmp_home)
    job = dash.jobs.create_clip(body(url=URL))
    assert code_of(dash.jobs.create_resume, job["job_id"]) == "not_failed"
    state.worker.run_next()
    assert code_of(dash.jobs.create_resume, job["job_id"]) == "not_failed"


# ------------------------------------------------------------------ 09-12 the true total beside the limited list


def test_every_list_names_its_true_total_in_a_header_and_keeps_its_shape(tmp_home: Path):
    client, state = make_env(tmp_home)
    seed_channel(state.db, state.paths, "after-dark")
    seed_channel(state.db, state.paths, "night-owl")
    for i in range(3):
        state.store.create("verify", None, {})
        seed_output(state.db, state.paths, channel="after-dark", k=i + 1, job_id=f"after-dark-20261101-a{i:03d}")
    seed_output(state.db, state.paths, channel="night-owl", job_id="night-owl-20261101-b000")
    for i in range(3):
        state.db.execute(
            "INSERT INTO stories(job_id, channel, format, working_title, text, word_count, opening_line, critic_avg, created_at)"
            " VALUES (?, ?, 'shorts_only', ?, 'text', 5, 'open', 8.5, ?)",
            (f"after-dark-20261101-a{i:03d}", "after-dark", f"Story {i}", f"2026-11-0{i + 1}"),
        )
    state.db.execute(
        "INSERT INTO stories(job_id, channel, format, working_title, text, word_count, opening_line, critic_avg, created_at)"
        " VALUES ('night-owl-20261101-b000', 'night-owl', 'shorts_only', 'Other', 'text', 5, 'open', 8.5, '2026-11-09')"
    )
    for cid in ("1", "2", "3"):
        state.db.execute(
            "INSERT INTO clips(source, clip_id, url, license, width, height, duration, local_path, fetched_at, keywords)"
            " VALUES ('pexels', ?, 'https://x/y', 'Pexels', 1080, 1920, 6.5, 'c.mp4', '2026-11-01', ?)",
            (cid, json.dumps(["porch"])),
        )

    def listed(path: str) -> tuple[list[Any], int]:
        r = client.get(path)
        assert r.status_code == 200
        assert isinstance(r.json(), list), "the answer stays a bare list"
        return r.json(), int(r.headers["X-Total-Count"])

    jobs, total = listed("/api/jobs?limit=2")
    assert (len(jobs), total) == (2, 3)
    assert listed("/api/jobs?kind=run")[1] == 0
    outs, total = listed("/api/outputs?limit=2")
    assert (len(outs), total) == (2, 4)
    assert listed("/api/outputs?limit=1&channel=after-dark")[1] == 3, "with a channel, that channel's total"
    assert listed("/api/outputs?channel=night-owl&limit=5")[1] == 1
    assert listed("/api/outputs?status=approved")[1] == 0
    stories, total = listed("/api/library/stories?limit=2")
    assert (len(stories), total) == (2, 4)
    assert listed("/api/library/stories?channel=after-dark&limit=1")[1] == 3
    assert listed("/api/library/stories?q=Other")[1] == 1
    clips, total = listed("/api/library/footage?limit=2")
    assert (len(clips), total) == (2, 3)
    assert listed("/api/library/footage?q=nothing-like-it")[1] == 0


# ------------------------------------------------------------------ 09-21 publish_after for each video


def test_the_outputs_list_gives_publish_after_for_each_video(tmp_home: Path):
    client, state = make_env(tmp_home)
    seed_channel(state.db, state.paths, "after-dark")
    ok_id = seed_output(state.db, state.paths, channel="after-dark", job_id="after-dark-20261101-a001")
    bare = seed_output(state.db, state.paths, channel="after-dark", k=2, job_id="after-dark-20261101-a002", with_files=False)
    items = {o["output_id"]: o for o in client.get("/api/outputs").json()}
    detail = client.get(f"/api/outputs/{ok_id}").json()
    assert detail["publish_after"], "the seeded sheet carries a time"
    assert items[ok_id]["publish_after"] == detail["publish_after"]
    assert "publish_after" not in items[bare], "a video whose sheet cannot be read is unknown, not 'any time'"
