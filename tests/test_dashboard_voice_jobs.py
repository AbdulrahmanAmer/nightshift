"""T11, 09-07, 09-25 and 07-10: a voice request never blocks the Dashboard, and Cancel stops the voice."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common.acquire import Endpoint
from ns_common.config import save_runtime
from ns_common.errors import NsError
from ns_common.models import Runtime
from ns_common.paths import Paths
from ns_dashboard import media, voice_calls
from ns_dashboard.adapters import RealVoiceMaker
from ns_dashboard.jobs import JobCancelled
from ns_dashboard.supervisor_link import SupervisorLink
from ns_tts.audio import wav_bytes
from tests.test_dashboard_api import make_env
from tests.test_dashboard_voices import BODY_DESIGN, SR, speechlike
from tests.test_tts_fake_delay import wait_until


def voice_folder(paths: Paths, name: str, words: str) -> Path:
    folder = paths.models_tts_voices / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "voice.json").write_text(json.dumps({"name": name, "mode": "design"}), encoding="utf-8")
    (folder / "speaker.bin").write_bytes(words.encode())
    return folder


# ---------------------------------------------------------------------------------- the sample (09-25)
def test_a_voice_made_again_under_an_old_name_is_not_the_old_sample(tmp_home: Path):
    client, state = make_env(tmp_home)
    ask = {"voice": "Mine", "text": "Hello."}
    voice_folder(state.paths, "Mine", "first")
    client.post("/api/voices/preview", json=ask)
    state.worker.run_next()
    assert client.post("/api/voices/preview", json=ask).status_code == 200  # kept
    voice_folder(state.paths, "Mine", "second")
    assert client.post("/api/voices/preview", json=ask).status_code == 202  # spoken again
    state.worker.run_next()
    assert len(state.adapters.tts.previews) == 2  # type: ignore[attr-defined]


def test_a_heard_sample_leaves_no_card_and_a_failed_one_does(tmp_home: Path, monkeypatch: Any):
    client, state = make_env(tmp_home)
    good = client.post("/api/voices/preview", json={"voice": "Ryan"}).json()["job_id"]
    state.worker.run_next()
    assert state.store.get(good).dismissed_at  # type: ignore[union-attr]

    def dead(*a: Any) -> bytes:
        raise NsError("NS-E311", "the voice 'Mine' is damaged")

    monkeypatch.setattr(state.adapters.tts, "preview", dead)
    bad = client.post("/api/voices/preview", json={"voice": "Mine"}).json()["job_id"]
    state.worker.run_next()
    job = client.get(f"/api/jobs/{bad}").json()
    assert job["status"] == "failed" and not job["dismissed_at"]
    assert job["result"]["error"]["code"] == "NS-E311"


# ---------------------------------------------------------------------------------- the line
def test_a_voice_goes_before_waiting_videos_and_says_what_it_waits_for(tmp_home: Path):
    client, state = make_env(tmp_home)
    first = state.store.create("run", "after-dark", {"channel": "after-dark", "format": "master_first"})
    waiting = state.store.create("run", "after-dark", {"channel": "after-dark", "format": "master_first"})
    assert state.store.mark_running(first.job_id)
    asked = client.post("/api/voices/design", json=BODY_DESIGN).json()["job_id"]
    assert client.post("/api/voices/design", json=BODY_DESIGN).json()["job_id"] == asked  # pressed twice
    other = client.post("/api/voices/design", json={**BODY_DESIGN, "description": "another"})
    assert other.status_code == 409 and "being made right now" in other.json()["error"]["message"]
    job = client.get(f"/api/jobs/{asked}").json()
    assert job["status"] == "queued" and job["message"] == "Waiting for the video that is being made"
    state.store.finish(first.job_id, "done", "Done")
    assert state.store.next_queued().job_id == asked  # type: ignore[union-attr]
    assert client.post(f"/api/jobs/{asked}/cancel").status_code == 200
    assert state.store.next_queued().job_id == waiting.job_id  # type: ignore[union-attr]


def test_a_missing_design_model_ends_the_job_with_the_code_the_page_knows(tmp_home: Path):
    from ns_dashboard.errors import ApiError

    client, state = make_env(tmp_home)
    state.adapters.voice_maker.fail_with = ApiError(409, "model_missing", "x")  # type: ignore[attr-defined]
    jid = client.post("/api/voices/design", json=BODY_DESIGN).json()["job_id"]
    state.worker.run_next()
    assert client.get(f"/api/jobs/{jid}").json()["result"]["error"]["code"] == "NS-E314"


# ---------------------------------------------------------------------------------- Cancel, step by step
class SlowService:
    """The voice service and the card, with one step that does not end until it is cancelled or let go."""

    def __init__(self, paths: Paths, slow: str, *, deaf: bool = False) -> None:
        self.paths, self.slow, self.deaf = paths, slow, deaf
        self.at = threading.Event()  # the slow step has begun
        self.go = threading.Event()  # it may end
        self.log: list[str] = []
        self.held = False

    def _step(self, name: str) -> bool:
        """True when the step was cancelled."""
        self.log.append(name)
        if name != self.slow:
            return False
        self.at.set()
        assert self.go.wait(30)
        return "cancel" in self.log

    def acquire(self, service: str, owner: str, **_kw: Any) -> Endpoint:
        self._step("acquire")
        self.held = True
        return Endpoint("http://tts.test")

    def release(self, service: str, owner: str) -> None:
        self.held = False
        self.log.append("release")

    def http(self) -> httpx.Client:
        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path.endswith("/cancel"):
                assert self.held, "a cancel may only be sent while this call has the card"
                self.log.append("cancel")
                if not self.deaf:
                    self.go.set()
                return httpx.Response(200, json={"cancelled": True})
            if path.startswith("/v1/voices/"):
                if self._step("make"):
                    return httpx.Response(500, json={"error": "NS-E310", "detail": "was cancelled"})
                voice_folder(self.paths, json.loads(req.content)["name"], "x")
                return httpx.Response(200, json={})
            if self._step("speak"):
                return httpx.Response(500, json={"error": "NS-E310", "detail": "was cancelled"})
            return httpx.Response(200, content=wav_bytes(speechlike(1.0), SR))

        return httpx.Client(transport=httpx.MockTransport(handler))


def cancelled_at(tmp_home: Path, slow: str, *, deaf: bool = False) -> tuple[Any, SlowService, Any, float]:
    """A design whose step `slow` hangs, cancelled there: (state, service, job, seconds until it ended)."""
    _client, state = make_env(tmp_home)
    svc = SlowService(state.paths, slow, deaf=deaf)
    state.adapters.voice_maker = RealVoiceMaker(
        state.paths, SupervisorLink("http://127.0.0.1:9", timeout_s=0.2), acquirer=svc,  # type: ignore[arg-type]
        http=svc.http(),
    )
    rec = state.store.create("voice", None, {
        "do": "design", "name": "Deep", "description": "deep", "test_line": "Good evening."})  # fmt: skip
    t = threading.Thread(target=state.worker.run_next, daemon=True)
    t.start()
    assert svc.at.wait(30)
    t0 = time.monotonic()
    state.worker.cancel(rec.job_id)
    if slow == "acquire":  # nothing to cancel yet: the card comes later
        time.sleep(0.5)
        svc.go.set()
    t.join(30)
    assert not t.is_alive()
    return state, svc, state.store.get(rec.job_id), time.monotonic() - t0


@pytest.mark.parametrize("slow", ["acquire", "make", "speak"])
def test_cancel_stops_each_step_frees_the_card_and_leaves_no_voice(tmp_home: Path, slow: str):
    state, svc, job, took = cancelled_at(tmp_home, slow)
    assert job.status == "cancelled" and took < 10
    assert svc.log[-1] == "release" and not svc.held
    assert not (state.paths.models_tts_voices / "Deep").exists()  # the name is free again
    assert ("make" in svc.log) == (slow != "acquire")  # a cancelled wait never asks for the voice


def test_a_service_that_ignores_the_cancel_does_not_hold_the_queue(tmp_home: Path, monkeypatch: Any):
    monkeypatch.setattr(voice_calls, "GIVE_UP_S", 1.0)
    state, svc, job, took = cancelled_at(tmp_home, "speak", deaf=True)
    assert job.status == "cancelled" and 0.9 < took < 10 and svc.held
    svc.go.set()  # it ends at last: the thread cleans up alone
    assert wait_until(lambda: not svc.held, 10)
    assert not (state.paths.models_tts_voices / "Deep").exists()


def test_a_voice_that_cannot_speak_its_test_line_is_not_kept(tmp_home: Path):
    paths = Paths.from_env()
    svc = SlowService(paths, "speak")
    svc.log.append("cancel")  # (its answer to the test line is an error)
    svc.go.set()
    maker = RealVoiceMaker(
        paths, SupervisorLink("http://127.0.0.1:9", timeout_s=0.2), acquirer=svc,  # type: ignore[arg-type]
        http=svc.http(),
    )
    with pytest.raises(NsError):
        maker.design("Deep", "deep", "Good evening.")
    assert not (paths.models_tts_voices / "Deep").exists() and not svc.held


def test_a_cancel_after_the_end_keeps_the_finished_voice():
    class Late:
        """Cancel is pressed while the last step ends."""

        asked = False

        def cancelled(self) -> bool:
            return self.asked

    ctl = Late()
    call = voice_calls.VoiceCall(None, ctl)  # type: ignore[arg-type]

    def work() -> str:
        ctl.asked = True
        time.sleep(0.5)
        return "made"

    assert call.run(work) == "made"
    with pytest.raises(JobCancelled):
        call.check()


# ------------------------------------------------------------------------------ the pages meanwhile (07-10)
def test_forty_slow_thumbnails_leave_threads_for_the_rest(tmp_home: Path, monkeypatch: Any):
    import anyio
    from httpx import ASGITransport, AsyncClient

    client, _state = make_env(tmp_home)
    app: Any = client.app
    go = threading.Event()
    begun: list[str] = []

    def slow(output_id: str) -> Path:
        begun.append(output_id)
        go.wait(20)
        return tmp_home / "static" / "index.html"

    monkeypatch.setattr(app.state.dashboard.outputs, "thumb_path", slow)

    async def page() -> float:
        async with AsyncClient(transport=ASGITransport(app=app), base_url=str(client.base_url)) as c:
            async with anyio.create_task_group() as tg:
                for k in range(60):
                    tg.start_soon(c.get, f"/api/media/o{k}/thumb.jpg")
                while not begun:
                    await anyio.sleep(0.02)
                await anyio.sleep(0.3)
                t0 = time.monotonic()
                try:
                    with anyio.move_on_after(5):
                        assert (await c.get("/api/voices")).status_code == 200
                    return time.monotonic() - t0
                finally:
                    go.set()

    assert anyio.run(page) < 4
    assert len(begun) == 60


def test_a_kept_thumbnail_does_not_wait_for_one_being_made(tmp_path: Path):
    paths = Paths(tmp_path / "ns")
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    import hashlib

    out = media.thumbs_dir(paths) / f"{hashlib.sha1(b'o1').hexdigest()[:16]}.jpg"
    out.parent.mkdir(parents=True)
    out.write_bytes(b"jpg")
    got: list[Path] = []
    with media._thumb_lock:
        t = threading.Thread(target=lambda: got.append(media.thumbnail(paths, "o1", video)), daemon=True)
        t.start()
        t.join(5)
        assert got == [out]


@pytest.mark.parametrize(("holder", "stopped"), [("studio:voice-Hollow", True), ("studio:a-job", False)])
def test_cancelling_the_setup_voice_stops_the_service_only_while_it_has_the_card(
    tmp_home: Path, holder: str, stopped: bool
):
    """The studio process is ended by the Cancel; the service it had asked went on making the voice."""
    paths = Paths.from_env()
    pending = paths.config / "pending_voice.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    want = {"channel": "c", "mode": "design", "name": "Hollow", "description": "low"}
    pending.write_text(json.dumps(want), encoding="utf-8")
    save_runtime(paths, Runtime.default("gpu"))
    asked: list[str] = []

    def service(req: httpx.Request) -> httpx.Response:
        asked.append(req.url.path)
        return httpx.Response(200, json={"cancelled": True})

    class Link:
        base_url = "http://127.0.0.1:9"

        def status(self) -> dict[str, Any]:
            return {"gpu_owner": holder}

        def release_owner(self, owner: str) -> None:
            asked.append(f"release {owner}")

    class Runner:
        def run(self, kind: str, args: Any, **_kw: Any) -> dict[str, Any]:
            raise JobCancelled("x")

    class Ctl:
        def progress(self, *_a: Any) -> None: ...

        def check_cancel(self) -> None: ...

    http = httpx.Client(transport=httpx.MockTransport(service))
    maker = RealVoiceMaker(paths, Link(), runner=Runner(), http=http)  # type: ignore[arg-type]
    with pytest.raises(JobCancelled):
        maker.apply_pending(Ctl())  # type: ignore[arg-type]
    cancel = ["/v1/audio/speech/cancel"] if stopped else []
    assert asked == [*cancel, "release studio:voice-Hollow"]
