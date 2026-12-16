from __future__ import annotations

import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np

from ns_common.errors import NsError
from ns_common.pacing import pause_plan
from ns_common.textstats import word_count
from ns_common.tts_timeout import VOICE_MAKE_TIMEOUT_S, batch_timeout_s


@dataclass(frozen=True)
class TtsItem:
    id: str
    text: str
    voice: str
    speed: float = 1.0
    cliff_lines: tuple[str, ...] = ()   # lines that get a 1,200 ms pause before them (spec 7.5)
    language: str | None = None         # the channel's ISO code; the service maps it to --lang names


def _item_body(i: TtsItem) -> dict[str, Any]:
    body: dict[str, Any] = {"id": i.id, "input": i.text, "voice": i.voice, "speed": i.speed}
    if i.cliff_lines:
        body["cliff_lines"] = list(i.cliff_lines)
    if i.language:
        body["language"] = i.language
    return body


@dataclass(frozen=True)
class TtsFile:
    id: str
    path: Path
    seconds: float


@dataclass(frozen=True)
class TtsStamp:
    """One utterance of a batch: when it was complete (seconds since the service began the request) and how
    many seconds of audio it is. The service stamps them while it reads the voice program's output."""

    at_s: float
    audio_s: float


@dataclass(frozen=True)
class TtsBatch:
    """A batch answer: the files, and the stamps of its utterances in order (None when the service's engine
    gives none: fake, Windows speech, the reference engine, or a service older than the stamps)."""

    files: list[TtsFile]
    stamps: tuple[TtsStamp, ...] | None = None


def read_stamps(raw: Any) -> tuple[TtsStamp, ...] | None:
    """The `stamps` of a batch answer; None when absent or not well formed (never a partial list)."""
    if not isinstance(raw, list) or not raw:
        return None
    out: list[TtsStamp] = []
    for s in raw:
        if not isinstance(s, dict):
            return None
        try:
            at, audio = float(s["at_s"]), float(s["audio_s"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (at >= 0 and audio >= 0):  # also refuses NaN
            return None
        out.append(TtsStamp(at, audio))
    return tuple(out)


class Tts(Protocol):
    def speak(
        self, text: str, voice: str, speed: float, out_path: Path, *, seed: int | None = None,
        language: str | None = None,
    ) -> float: ...

    def speak_batch(
        self, items: list[TtsItem], out_dir: Path, *, seed: int | None = None,
        timeout_s: float | None = None,
    ) -> list[TtsFile]: ...

    def voices(self) -> list[dict]: ...

    def health(self) -> bool: ...


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


_SERVICE_CODES = ("NS-E202", "NS-E310", "NS-E311", "NS-E314", "NS-E315")


def _raise_voice_mismatch(r: httpx.Response) -> None:
    """Keep the TTS code the service answered with.

    `NS-E310` synthesis failed, `NS-E311` a voice of another engine or missing files, `NS-E315` a voice could
    not be built, `NS-E314` the voice design model is not installed, `NS-E202` another model file is missing
    (the 409 answers carry `error` beside `missing_model`). Anything else is raised by the caller.
    """
    if r.status_code < 400:
        return
    try:
        body = r.json()
    except ValueError:
        return
    if r.status_code == 404 and isinstance(body, dict) and "unknown voice" in str(body.get("detail", "")):
        raise NsError(
            "NS-E311", f"{body['detail']}: create the voice first (Library > Voices or 'studio voice design')"
        )
    if isinstance(body, dict) and body.get("error") in _SERVICE_CODES:
        raise NsError(str(body["error"]), str(body.get("detail", "")))


class TtsClient:
    def __init__(self, base_url: str, *, timeout_s: float = 1800, client: httpx.Client | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=timeout_s)

    def speak(
        self, text: str, voice: str, speed: float, out_path: Path, *, seed: int | None = None,
        cliff_lines: tuple[str, ...] = (), language: str | None = None,
    ) -> float:
        body: dict[str, Any] = {
            "model": "qwen3-tts", "input": text, "voice": voice, "speed": speed, "response_format": "wav",
        }
        if cliff_lines:
            body["cliff_lines"] = list(cliff_lines)
        if language:
            body["language"] = language
        if seed is not None:
            body["seed"] = seed
        try:
            r = self.client.post(f"{self.base_url}/v1/audio/speech", json=body)
            _raise_voice_mismatch(r)
            r.raise_for_status()
        except httpx.TimeoutException as e:
            raise self._late("tts: no answer in time", e) from e
        except httpx.HTTPError as e:
            raise NsError("NS-E310", f"tts: {e}") from e
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(r.content)
        return wav_seconds(out_path)

    def speak_batch(
        self, items: list[TtsItem], out_dir: Path, *, seed: int | None = None,
        timeout_s: float | None = None,
    ) -> list[TtsFile]:
        """Speak the whole batch in one request that may take `timeout_s` (default: the shared formula).

        The limit grows with the batch (`ns_common.tts_timeout`) and travels to the service, which never
        stops a process before it. When it passes without an answer the service is asked to cancel the batch
        (that frees the GPU before a retry) and NS-E310 is raised; a retry resumes from the items the service
        had already written to `out_dir` (`resume`).
        """
        return self.speak_batch_stamped(items, out_dir, seed=seed, timeout_s=timeout_s).files

    def speak_batch_stamped(
        self, items: list[TtsItem], out_dir: Path, *, seed: int | None = None,
        timeout_s: float | None = None,
    ) -> TtsBatch:
        """`speak_batch`, with the arrival stamps of the utterances the service sent with its answer."""
        limit = timeout_s if timeout_s is not None else batch_timeout_s(i.text for i in items)
        body: dict[str, Any] = {
            "items": [_item_body(i) for i in items],
            "out_dir": str(out_dir),
            "timeout_s": limit,
            "resume": True,
        }
        if seed is not None:
            body["seed"] = seed
        try:
            r = self.client.post(f"{self.base_url}/v1/audio/speech/batch", json=body, timeout=limit)
            _raise_voice_mismatch(r)
            r.raise_for_status()
        except httpx.TimeoutException as e:
            raise self._late(f"tts batch: no answer after {limit:.0f}s", e) from e
        except httpx.HTTPError as e:
            raise NsError("NS-E310", f"tts batch: {e}") from e
        body = r.json()
        files = [TtsFile(f["id"], Path(f["path"]), float(f["seconds"])) for f in body["files"]]
        return TtsBatch(files, read_stamps(body.get("stamps")))

    def _make(self, kind: str, body: dict[str, Any]) -> None:
        """A new voice in the service's library; every refusal is coded, an absent model named
        (`data["missing_model"]`)."""
        try:
            r = self.client.post(f"{self.base_url}/v1/voices/{kind}", json=body, timeout=VOICE_MAKE_TIMEOUT_S)
        except httpx.TimeoutException as e:
            raise self._late(f"{kind}: no voice after {VOICE_MAKE_TIMEOUT_S:.0f}s", e) from e
        except httpx.HTTPError as e:
            raise NsError("NS-E310", f"voice service: {e}") from e
        if r.status_code < 400:
            return
        try:
            answer = r.json()
        except ValueError:
            answer = {}
        code = str(answer.get("error")) if answer.get("error") in _SERVICE_CODES else "NS-E310"
        missing = answer.get("missing_model")
        detail = str(answer.get("detail") or r.text)[:300]
        raise NsError(code, detail, **({"missing_model": missing} if missing else {}))

    def design(self, name: str, description: str) -> None:
        """Make the voice `name` from a description."""
        self._make("design", {"name": name, "description": description})

    def clone(self, name: str, wav: Path, words: str) -> None:
        """Make the voice `name` from a recording of `words` the caller has the right to use."""
        self._make("clone", {"name": name, "ref_audio_path": str(wav), "ref_text": words,
                             "rights_confirmed": True})

    def _late(self, what: str, e: httpx.TimeoutException) -> NsError:
        """No answer in time: the service is asked to stop, so nothing waits behind work nobody wants."""
        stopped = self.cancel_batch()
        note = "asked the service to cancel it" if stopped else "could not ask the service to cancel it"
        return NsError("NS-E310", f"{what} ({note}): {e}", timed_out=True)

    def cancel_batch(self) -> bool:
        """Ask the service to stop what it is running (kills its program); True if it did."""
        try:
            r = self.client.post(f"{self.base_url}/v1/audio/speech/cancel", timeout=10)
            return r.status_code == 200 and bool(r.json().get("cancelled"))
        except (httpx.HTTPError, ValueError):
            return False

    def voices(self) -> list[dict]:
        try:
            r = self.client.get(f"{self.base_url}/v1/voices")
            r.raise_for_status()
            return list(r.json())
        except httpx.HTTPError as e:
            raise NsError("NS-E310", f"tts voices: {e}") from e

    def health(self) -> bool:
        try:
            r = self.client.get(f"{self.base_url}/health", timeout=5)
            return r.status_code == 200 and bool(r.json().get("ok"))
        except (httpx.HTTPError, ValueError):
            return False


class FakeTts:
    """Tone-burst narration. `items` records every item it was asked to speak (voice, speed, language)."""

    def __init__(self, *, wpm: float = 155, sr: int = 24000) -> None:
        self.wpm = wpm
        self.sr = sr
        self.items: list[TtsItem] = []

    def speak(
        self, text: str, voice: str, speed: float, out_path: Path, *, seed: int | None = None,
        language: str | None = None, cliff_lines: tuple[str, ...] = (),
    ) -> float:
        samples = self._samples(text, speed, cliff_lines)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out_path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(self.sr)
            w.writeframes(samples.tobytes())
        return round(len(samples) / self.sr, 3)

    def _tone(self, words: int, speed: float, *, floor_s: float = 0.0) -> np.ndarray:
        """One tone burst per word, `words / (wpm * speed)` minutes long (at least `floor_s`)."""
        seconds = max(floor_s, words / (self.wpm * speed) * 60.0)
        n = int(seconds * self.sr)
        burst = int(0.08 * self.sr)
        idx = np.arange(n)
        tone = 0.3 * np.sin(2 * np.pi * 440.0 * idx / self.sr)
        gate = np.mod(idx, n / max(1, words)) < burst
        return (np.where(gate, tone, 0.0) * 32767).astype("<i2")

    def _samples(self, text: str, speed: float, cliff_lines: tuple[str, ...]) -> np.ndarray:
        """Speech with the silences the real service inserts (`ns_common.pacing.pause_plan`): 350 ms after a
        sentence, 700 ms before a paragraph, 1,200 ms before a cliff line. A fake without them made every
        word budget look 8 % shorter than the audio it produces."""
        plan = pause_plan(text, cliff_lines)
        if len(plan) <= 1:
            return self._tone(max(1, word_count(text)), speed, floor_s=0.4)
        parts: list[np.ndarray] = []
        for chunk, pause in plan:
            parts.append(self._tone(max(1, word_count(chunk)), speed))
            if pause > 0:
                parts.append(np.zeros(int(pause * self.sr), dtype="<i2"))
        return np.concatenate(parts)

    def speak_batch(
        self, items: list[TtsItem], out_dir: Path, *, seed: int | None = None,
        timeout_s: float | None = None,
    ) -> list[TtsFile]:
        out: list[TtsFile] = []
        for it in items:
            p = out_dir / f"{it.id}.wav"
            self.items.append(it)
            out.append(
                TtsFile(
                    it.id, p,
                    self.speak(it.text, it.voice, it.speed, p, seed=seed, language=it.language,
                               cliff_lines=it.cliff_lines),
                )
            )
        return out

    def voices(self) -> list[dict]:
        return [
            {"name": "Ryan", "mode": "preset", "source": "fake"},
            {"name": "Aiden", "mode": "preset", "source": "fake"},
        ]

    def health(self) -> bool:
        return True
