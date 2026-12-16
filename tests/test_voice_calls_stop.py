"""T11, 06-11 and 06-06: every call to the voice service can be stopped, and its limit is real speed."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common.errors import NsError
from ns_common.tts_client import TtsClient
from ns_tts.engine import QWEN_CODEC, QWEN_TTS, TOKENIZER_FILE, QwenttsEngine
from ns_tts.voices import VoiceLibrary
from tests.test_tts_qwentts import BASE, CUSTOM, DESIGN, RYAN, SHIM

#: The stand-in, but it stalls before its work, as a hung driver does: `argv[1]` is the file it writes first.
STALL = """
import pathlib, sys, time
pathlib.Path(sys.argv[1]).write_text("started")
time.sleep(120)
"""


def engine(tmp_path: Path, slow: str) -> tuple[QwenttsEngine, Path]:
    """The real engine on the stand-in tools; `slow` is the tool that hangs, and the file it writes then."""
    models = tmp_path / "models"
    models.mkdir()
    for name in (CUSTOM, BASE, DESIGN, TOKENIZER_FILE):
        (models / name).write_bytes(b"gguf")
    stall, started = tmp_path / "stall.py", tmp_path / "started"
    stall.write_text(STALL, encoding="utf-8")
    tools = {t: [sys.executable, str(SHIM), t] for t in (QWEN_TTS, QWEN_CODEC)}
    tools[slow] = [sys.executable, str(stall), str(started)]
    return QwenttsEngine(tmp_path / "bin", models, launcher=tools), started


def wait_for(path: Path) -> None:
    end = time.monotonic() + 60
    while not path.exists():
        assert time.monotonic() < end, "the stand-in did not start"
        time.sleep(0.05)


def test_one_sentence_that_hangs_is_killed_by_cancel(tmp_path: Path) -> None:
    eng, started = engine(tmp_path, QWEN_TTS)
    got: list[BaseException] = []

    def speak() -> None:
        try:
            eng.synth("Hello there.", RYAN)
        except BaseException as e:  # noqa: BLE001 - asserted below
            got.append(e)

    t = threading.Thread(target=speak, daemon=True)
    t.start()
    wait_for(started)
    assert eng.cancel() is True
    t.join(20)
    assert not t.is_alive() and isinstance(got[0], NsError) and "cancelled" in got[0].detail


def test_cancel_stops_a_design_in_its_second_program_and_frees_the_service(tmp_path: Path) -> None:
    """The design runs qwen-tts, then qwen-codec; the cancel comes while the second one hangs."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from ns_tts.server import create_app

    eng, started = engine(tmp_path, QWEN_CODEC)
    root = tmp_path / "voices"
    client = TestClient(create_app(eng, VoiceLibrary(root)), base_url="http://127.0.0.1")
    got: list[Any] = []
    body = {"name": "Dee", "description": "calm"}
    t = threading.Thread(target=lambda: got.append(client.post("/v1/voices/design", json=body)), daemon=True)
    t.start()
    wait_for(started)
    assert client.post("/v1/audio/speech/cancel").json() == {"cancelled": True}
    t.join(20)
    assert got and got[0].status_code == 500 and "cancelled" in got[0].json()["detail"]
    assert not list(root.glob("*")) if root.is_dir() else True  # no half voice
    spoken = client.post("/v1/audio/speech", json={"input": "Next one.", "voice": "Ryan"})
    assert spoken.status_code == 200  # the one lock is free again


def test_a_cancel_between_two_programs_of_a_request_stops_the_next_one(tmp_path: Path) -> None:
    """Interleaving: render | (cancel: no program runs) | codec. The gap is held open on purpose."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from ns_tts.server import create_app

    eng, started = engine(tmp_path, QWEN_CODEC)
    gap, go = threading.Event(), threading.Event()
    encode = eng._encode

    def slowly(wav: Path) -> dict[str, bytes]:
        gap.set()
        go.wait(30)
        return encode(wav)

    eng._encode = slowly  # type: ignore[method-assign]
    client = TestClient(create_app(eng, VoiceLibrary(tmp_path / "voices")), base_url="http://127.0.0.1")
    got: list[Any] = []
    said: list[Any] = []
    body = {"name": "Dee", "description": "calm"}
    t = threading.Thread(target=lambda: got.append(client.post("/v1/voices/design", json=body)), daemon=True)
    t.start()
    assert gap.wait(60)
    c = threading.Thread(
        target=lambda: said.append(client.post("/v1/audio/speech/cancel").json()), daemon=True
    )
    c.start()
    time.sleep(0.5)  # the cancel has found no program by now
    go.set()
    c.join(30)
    t.join(30)
    assert said == [{"cancelled": True}] and got and got[0].status_code == 500


def test_a_sentence_without_an_answer_in_time_is_cancelled_on_the_service(tmp_path: Path) -> None:
    asked: list[str] = []

    def service(req: httpx.Request) -> httpx.Response:
        asked.append(req.url.path)
        if req.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"cancelled": True})
        raise httpx.ReadTimeout("late", request=req)

    tts = TtsClient("http://tts.test", client=httpx.Client(transport=httpx.MockTransport(service)))
    with pytest.raises(NsError) as e:
        tts.speak("Hello.", "Ryan", 1.0, tmp_path / "a.wav")
    assert e.value.code == "NS-E310" and e.value.data.get("timed_out")
    assert asked == ["/v1/audio/speech", "/v1/audio/speech/cancel"]


def test_making_a_voice_from_the_studio_is_cancelled_when_it_is_late(monkeypatch: pytest.MonkeyPatch) -> None:
    from ns_studio import voice_setup

    asked: list[tuple[str, float]] = []

    def post(url: str, **kw: Any) -> httpx.Response:
        asked.append((url.rsplit("/v1", 1)[1], kw["timeout"]))
        raise httpx.ReadTimeout("late")

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(TtsClient, "cancel_batch", lambda self: asked.append(("cancel", 0)) or True)
    with pytest.raises(NsError) as e:
        voice_setup.http_post("http://tts.test", "/v1/voices/design", {"name": "x"})
    assert e.value.code == "NS-E310" and [a[0] for a in asked] == ["/voices/design", "cancel"]
    assert asked[0][1] <= 600  # two program starts on the slowest disk, not half an hour


# ------------------------------------------------------------------ 06-06: the limit


def test_a_speed_measured_from_a_cold_start_is_not_used(tmp_home: Path) -> None:
    """What 0.1.x stored: one sentence with the model's load in it (2.18 on a card that speaks at 0.19)."""
    from ns_common.paths import Paths
    from ns_common.tts_timeout import batch_timeout_s, load_rtf, speed_path

    paths = Paths.from_env()
    paths.ensure()
    speed_path(paths).write_text(json.dumps({"rtf": 2.18, "quick": True}), encoding="utf-8")
    assert load_rtf(paths) is None
    assert batch_timeout_s(["One. Two. Three."] * 14, load_rtf(paths)) < 300  # it was 120 + 42 * 19.6 = 944
