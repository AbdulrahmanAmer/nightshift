"""T11: a designed or cloned voice is the voice that narrates, or the job says why before it writes a story."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ns_common.acquire import Endpoint
from ns_common.errors import NsError
from ns_common.models import Voice
from ns_studio.media import voice as voice_stage
from ns_studio.media.master import voice_items
from ns_studio.policy import regen
from tests.helpers import make_channel, make_ctx
from tests.test_series_context import CONTEXT, DESIGN

DEE = Voice(mode="design", name="Dee")


def store_voice(root: Path, name: str = "Dee", *, speaker: bytes = b"one", engine: str = "qwentts") -> Path:
    """A designed voice as the library keeps it (the qwentts files)."""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    files = {"speaker.spk": speaker, "speaker.rvq": b"rvq", "ref.txt": b"the words\n"}
    for fname, blob in files.items():
        (folder / fname).write_bytes(blob)
    meta = {"name": name, "mode": "design", "description": "calm", "language": "English", "engine": engine,
            "files": sorted(files)}
    (folder / "voice.json").write_text(json.dumps(meta), encoding="utf-8")
    return folder


class RealTts:
    """Not the in-process fake: the job believes it speaks through the voice service."""


class NoCard:
    def acquire(self, service: str, owner: str, **kw: Any) -> Endpoint:
        raise AssertionError("nothing may take the card")

    def release(self, service: str, owner: str) -> None:
        pass


def job(tmp_home: Path, voice: Voice, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> tuple[Any, list[str]]:
    """A job of a channel with `voice`, and the list the stages would be run into."""
    ctx = make_ctx(tmp_home, channel=make_channel(voice=voice), **kw)
    ctx.runtime.tts.engine = "qwentts"
    ctx.services.tts = RealTts()  # type: ignore[assignment]
    ctx.services.acquirer = NoCard()  # type: ignore[assignment]
    ran: list[str] = []
    monkeypatch.setattr(regen, "run_job", lambda c, resume=True: ran.append(c.job_id) or ["ideas"])
    return ctx, ran


# ------------------------------------------------------------------ before the story is written


def _no_ref(folder: Path) -> None:
    (folder / "ref.txt").unlink()


def _empty_speaker(folder: Path) -> None:
    (folder / "speaker.spk").write_bytes(b"")


def _bad_json(folder: Path) -> None:
    (folder / "voice.json").write_text("{", encoding="utf-8")


@pytest.mark.parametrize("breaks", [_no_ref, _empty_speaker, _bad_json])
def test_a_broken_own_voice_stops_the_job_before_the_first_stage(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, breaks: Any
) -> None:
    ctx, ran = job(tmp_home, DEE, monkeypatch)
    breaks(store_voice(ctx.paths.models_tts_voices))
    with pytest.raises(NsError) as e:
        regen.run_job_guarded(ctx)
    assert e.value.code == "NS-E311" and "'Dee'" in e.value.detail and ran == []


@pytest.mark.parametrize("voice", [DEE, Voice(mode="clone", name=None), Voice(speaker="Rian")])
def test_a_voice_that_is_not_there_stops_the_job_before_the_first_stage(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch, voice: Voice
) -> None:
    ctx, ran = job(tmp_home, voice, monkeypatch)
    with pytest.raises(NsError) as e:
        regen.run_job_guarded(ctx)
    assert e.value.code == "NS-E311" and "Edit channel" in e.value.detail and ran == []


def test_a_voice_of_the_other_engine_stops_the_job(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx, ran = job(tmp_home, DEE, monkeypatch)
    store_voice(ctx.paths.models_tts_voices)
    ctx.runtime.tts.engine = "reference"
    with pytest.raises(NsError) as e:
        regen.run_job_guarded(ctx)
    assert e.value.code == "NS-E311" and "other voice engine" in e.value.detail and ran == []


def test_a_whole_voice_and_a_finished_narration_let_the_job_run(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ran = job(tmp_home, DEE, monkeypatch)
    folder = store_voice(ctx.paths.models_tts_voices)
    assert regen.run_job_guarded(ctx) == ["ideas"]
    (folder / "voice.json").unlink()  # removed after the narration was made: only the render is left
    ctx.write_json("stage_state.json", {"voice": {"status": "done", "inputs_hash": "x"}})
    assert regen.run_job_guarded(ctx) == ["ideas"] and len(ran) == 2


# ------------------------------------------------------------------ the chosen voice, never another


def test_a_built_in_narrator_is_not_replaced_by_a_name_left_in_the_profile(tmp_home: Path) -> None:
    """`studio channel edit --set voice.mode=preset` leaves the own voice's name behind."""
    ctx = make_ctx(tmp_home, channel=make_channel(voice=Voice(mode="preset", speaker="Aiden", name="Dee")))
    assert voice_stage.job_voice_name(ctx) == "Aiden"


def test_an_own_voice_without_a_name_is_never_spoken_by_ryan(tmp_home: Path) -> None:
    ctx = make_ctx(tmp_home, fmt="master_first", channel=make_channel(voice=Voice(mode="design", name=None)))
    ctx.write_json("story.json", {"chapters": []})
    with pytest.raises(NsError) as e:
        voice_items(ctx)
    assert e.value.code == "NS-E311"


def test_a_damaged_voice_of_a_series_is_said_not_replaced(tmp_home: Path) -> None:
    ctx = make_ctx(tmp_home, fmt="master_first")
    ctx.write_json("series_context.json", {**CONTEXT, "design": {**DESIGN, "voice": {"mode": "robot"}}})
    with pytest.raises(NsError) as e:
        voice_stage.job_voice(ctx)
    assert e.value.code == "NS-E311" and "The Night Bus" in e.value.detail


# ------------------------------------------------------------------ the same name, another voice


def test_a_voice_made_again_under_its_name_is_spoken_again_by_the_job(tmp_home: Path) -> None:
    ctx = make_ctx(tmp_home, channel=make_channel(voice=DEE))
    items = voice_stage.narration_items([{"n": 1, "text": "One line."}], "Dee", 1.0)
    root = ctx.paths.models_tts_voices
    store_voice(root)
    _m, first = voice_stage.synthesize(ctx, items)
    ctx.write_json("audio/manifest.json", _m)
    assert first == 1 and voice_stage.synthesize(ctx, items)[1] == 0
    store_voice(root, speaker=b"two")
    assert voice_stage.synthesize(ctx, items)[1] == 1


def test_an_interrupted_batch_is_not_resumed_in_another_voice_of_that_name(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from ns_tts.engine import FakeEngine
    from ns_tts.server import create_app
    from ns_tts.voices import VoiceLibrary
    from tests.test_verify_quick_talkers import make_voice

    root = tmp_path / "voices"
    make_voice(root, "Dee", "design")
    client = TestClient(create_app(FakeEngine(), VoiceLibrary(root)), base_url="http://127.0.0.1")
    out = tmp_path / "out"
    body = {"items": [{"id": "a", "input": "One line here.", "voice": "Dee"}], "out_dir": str(out),
            "resume": True}
    sigs: list[str] = []
    real = Path.write_text

    def keep(self: Path, data: str, *a: Any, **kw: Any) -> int:
        if self.suffix == ".sig":
            sigs.append(data)
        return real(self, data, *a, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "write_text", keep)
        assert client.post("/v1/audio/speech/batch", json=body).status_code == 200
        (root / "Dee" / "speaker.bin").write_bytes(b"another voice")
        assert client.post("/v1/audio/speech/batch", json=body).status_code == 200
    assert len(sigs) == 2 and sigs[0] != sigs[1]
