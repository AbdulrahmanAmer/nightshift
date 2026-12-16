"""Voice design and cloning for the Library (component C9, CR-C3-UI-7).

`POST /api/voices/design` and `POST /api/voices/clone` validate the request, check a clone sample with the
`ns_tts.sample` utilities (`NS-E312` when it is too short or noisy) and hand the work to the
`VoiceMakerAdapter`: the real one calls the TTS service through the supervisor, the fake uses `FakeEngine`.
A clone without `consent: true` answers `NS-E313` (422).

Everything that needs the graphics card is one kind of job, `voice` (`do`: preview, design, clone), so no
request waits for the card and each has progress and Cancel (T11, 09-07). `design` and `clone` answer
`{job_id}`; the job's result is `{voice_id, preview_wav_path}` once the voice is stored under
`models/tts/voices/<name>/` and its `preview.wav` (the test line) exists. `preview` answers the sound when it
is kept, else `{job_id}`: ask again when the job is done.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from ns_common.atomic import write_bytes_atomic
from ns_common.errors import NsError, describe
from ns_common.models import VOICE_NAME_PATTERN, VoiceMakeResponse
from ns_common.paths import Paths
from ns_common.voice_files import CHECK_PREFIX, voice_identity
from ns_dashboard.adapters import Adapters
from ns_dashboard.errors import ApiError
from ns_dashboard.jobs import JobControl, JobRecord, JobStore
from ns_dashboard.state import AppState
from ns_studio import removal

NAME_RE = re.compile(VOICE_NAME_PATTERN)
MAX_DESCRIPTION = 500
MAX_TEST_LINE = 300
KIND = "voice"
PREVIEW_TEXT = "This is how I will sound when I read your story."


def _text(body: dict[str, Any], key: str, label: str, limit: int | None = None) -> str:
    value = str(body.get(key) or "").strip()
    if not value:
        raise ApiError(422, "invalid_voice", f"{label} cannot be empty.")
    if limit is not None and len(value) > limit:
        raise ApiError(422, "invalid_voice", f"{label} can be at most {limit} characters.")
    return value


def sample_error(e: NsError) -> ApiError:
    """`NS-E312` as a 422 in the dashboard envelope, keeping the code, the reason and the hint."""
    return ApiError(422, e.code, str(e), hint=e.definition.hint)


def preview_file(paths: Paths, voice: str, speed: float, text: str) -> Path:
    """Where this sample is kept. The voice's files are part of its name: a voice made again under the name
    of a removed one is another voice (09-25)."""
    who = f"{voice}|{voice_identity(paths.models_tts_voices, voice)}"
    key = hashlib.sha1(f"{who}|{speed}|{text}".encode()).hexdigest()[:16]
    return paths.home / "cache" / "dashboard" / "voice" / f"{key}.wav"


def run_voice_job(adapters: Adapters, paths: Paths, ctl: JobControl) -> dict[str, Any]:
    """The worker's side of a `voice` job. What the page knows as a coded answer ends the job with the NS
    code of the same thing, so its card words it."""
    p = ctl.params
    try:
        if p["do"] == "preview":
            out = preview_file(paths, str(p["voice"]), float(p["speed"]), str(p["text"]))
            data = adapters.tts.preview(str(p["voice"]), str(p["text"]), float(p["speed"]), ctl)
            write_bytes_atomic(out, data)  # a second request must not be served half a wav
            return {"voice_id": str(p["voice"])}
        name, line = str(p["name"]), str(p["test_line"])
        if p["do"] == "design":
            made = adapters.voice_maker.design(name, str(p["description"]), line, ctl)
        else:
            from ns_tts.sample import prepare_sample

            with tempfile.TemporaryDirectory(prefix="ns-voice-") as td:
                wav, _report = prepare_sample(Path(str(p["sample_path"])), Path(td))
                made = adapters.voice_maker.clone(name, wav, line, ctl)
    except ApiError as e:
        code = {"model_missing": "NS-E314", "base_model_missing": "NS-E202"}.get(e.code, "NS-E310")
        raise NsError(code, e.message) from e
    return VoiceMakeResponse(
        voice_id=made.voice_id, preview_wav_path=made.preview_wav_path
    ).model_dump(mode="json")


def tidy_voice_job(store: JobStore, rec: JobRecord) -> None:
    """A sample that was heard or cancelled leaves no card in the Queue; one that failed stays."""
    now = store.get(rec.job_id)
    if rec.params.get("do") == "preview" and now is not None and now.status in ("done", "cancelled"):
        store.dismiss(rec.job_id)


class VoicesService:
    """Creates voices in the Library bank."""

    def __init__(self, state: AppState) -> None:
        self.s = state
        self._asking = threading.Lock()  # two requests at once must not both find that no job is there yet

    def _open_jobs(self) -> list[JobRecord]:
        running = self.s.store.running()
        every = [*([running] if running else []), *self.s.store.queued_jobs()]
        return [r for r in every if r.kind == KIND]

    def _job(self, params: dict[str, Any]) -> dict[str, Any]:
        """`{job_id}` of a new `voice` job, or of the one that already does exactly this."""
        with self._asking:
            for r in self._open_jobs():
                if r.params == params and not r.cancel_requested:
                    return {"job_id": r.job_id}
                if params.get("name") and str(r.params.get("name") or "").lower() == params["name"].lower():
                    raise ApiError(
                        409, "voice_exists", f"A voice called '{params['name']}' is being made right now.",
                        hint="Wait for it, or pick another name.",
                    )
            busy = self.s.store.running()
            rec = self.s.store.create(KIND, None, params)
            if busy is not None:  # the page says what it waits for; "Starting" replaces it
                what = {"run": "the video that is being made", "clip": "the clip that is being made"}.get(
                    busy.kind.replace("series_part", "run"), "the job that runs now"
                )
                self.s.store.set_queued_message(rec.job_id, f"Waiting for {what}")
        self.s.worker.enqueue(rec.job_id)
        self.s.hub.publish("dashboard_job", rec.to_dict())
        return {"job_id": rec.job_id}

    def preview(self, body: dict[str, Any]) -> bytes | dict[str, Any]:
        """The WAV of a short sample when it is kept, else `{job_id}` of the job that speaks it."""
        voice = str(body.get("voice") or "").strip()
        if not voice:
            raise ApiError(400, "no_voice", "Pick a voice first.")
        text = str(body.get("text") or PREVIEW_TEXT).strip()[:300]
        try:
            speed = float(body.get("speed") or 1.0)
        except (TypeError, ValueError) as e:
            raise ApiError(422, "invalid_options", "'speed' must be a number.") from e
        if not 0.7 <= speed <= 1.3:
            raise ApiError(422, "invalid_options", "'speed' must be between 0.7 and 1.3.")
        kept = preview_file(self.s.paths, voice, speed, text)
        if kept.exists():
            return kept.read_bytes()
        self._accepting()
        title = f"A sample of the voice {voice}"
        return self._job({"do": "preview", "voice": voice, "text": text, "speed": speed, "title": title})

    def _accepting(self) -> None:
        if self.s.draining:
            raise ApiError(503, "shutting_down", "Nightshift is shutting down.")

    def _new_name(self, body: dict[str, Any]) -> str:
        from ns_tts.voices import PRESETS

        name = str(body.get("name") or "").strip()
        if not NAME_RE.fullmatch(name):
            raise ApiError(
                422,
                "invalid_voice",
                "Voice names are 1 to 40 letters, digits, - or _, starting with a letter or digit.",
            )
        taken = {p.lower() for p in PRESETS}
        root = self.s.paths.models_tts_voices
        if root.is_dir():
            taken |= {f.name.lower() for f in root.iterdir()}
        if name.lower() in taken or name.lower().startswith(CHECK_PREFIX):
            raise ApiError(
                409, "voice_exists", f"A voice called '{name}' already exists.", hint="Pick another name."
            )
        return name

    def remove(self, name: str) -> dict[str, Any]:
        """Remove a voice the owner made (G-38): moved to `removed\\voices` with a record. A built-in voice is
        refused (422) and so is a voice a channel still speaks with (409, the channels are named)."""
        from ns_dashboard.svc_library import removal_error

        self._accepting()
        try:
            out = removal.remove_voice(self.s.paths, name)
        except removal.RemovalError as e:
            raise removal_error(e) from e
        self.s.log.info("voice_removed", voice=out["id"], record=out["record"])
        return {"ok": True, "voice": out["id"], "record": out["record"]}

    def pending(self) -> dict[str, Any]:
        """`{pending}`: the voice that setup asked for and that does not exist yet, or null."""
        return {"pending": self.s.adapters.voice_maker.pending()}

    def apply_pending(self) -> dict[str, Any]:
        """Queue the job that creates the voice setup asked for (kind `apply_voice`) and wake the worker.

        The job shows progress and can be cancelled from the Queue. Asking again while one is queued or
        running answers with that job. `{created: null, pending, job_id}`; `job_id` is null when nothing was
        queued by setup. A missing VoiceDesign model ends the job with `NS-E314` and the request stays queued.
        """
        self._accepting()
        pending = self.s.adapters.voice_maker.pending()
        if pending is None:
            return {"created": None, "pending": None, "job_id": None}
        busy = self.s.db.one(
            "SELECT job_id FROM dashboard_jobs WHERE kind = 'apply_voice' AND status IN ('queued', 'running')"
        )
        if busy is not None:
            return {"created": None, "pending": pending, "job_id": str(busy["job_id"])}
        rec = self.s.store.create("apply_voice", pending.get("channel"), {"name": pending["name"]})
        self.s.worker.enqueue(rec.job_id)
        self.s.hub.publish("dashboard_job", rec.to_dict())
        self.s.log.info("voice_setup_queued", voice=pending["name"], job_id=rec.job_id)
        return {"created": None, "pending": pending, "job_id": rec.job_id}

    def check_design(self, body: dict[str, Any]) -> None:
        """Refuse `design` for what is wrong with the request, making no voice (the Assistant's card gate)."""
        self._design_fields(body)

    def _design_fields(self, body: dict[str, Any]) -> tuple[str, str, str]:
        self._accepting()
        name = self._new_name(body)
        description = _text(body, "description", "The description", MAX_DESCRIPTION)
        test_line = _text(body, "test_line", "The test line", MAX_TEST_LINE)
        return name, description, test_line

    def design(self, body: dict[str, Any]) -> dict[str, Any]:
        """New voice from a plain-English description (VoiceDesign) that speaks `test_line`: `{job_id}`."""
        name, description, test_line = self._design_fields(body)
        return self._job({"do": "design", "name": name, "description": description, "test_line": test_line,
                          "title": f"Making the voice {name}"})  # fmt: skip

    def check_clone(self, body: dict[str, Any]) -> None:
        """Refuse `clone` for what is wrong with the request, making no voice (the Assistant's card gate).

        The recording is only looked for, not analysed: its length and noise are judged when it is used.
        """
        self._clone_fields(body)

    def _clone_fields(self, body: dict[str, Any]) -> tuple[str, str, Path]:
        self._accepting()
        if body.get("consent") is not True:
            d = describe("NS-E313")
            raise ApiError(422, "NS-E313", d.message, hint=d.hint)
        name = self._new_name(body)
        test_line = _text(body, "test_line", "The test line", MAX_TEST_LINE)
        raw = str(body.get("sample_path") or "").strip()
        sample = Path(raw).expanduser() if raw else None
        if sample is None:
            raise ApiError(400, "no_sample", "Choose a recording of the voice.")
        if not sample.is_file():
            raise ApiError(400, "bad_path", f"'{raw}' is not a recording on this PC.")
        return name, test_line, sample

    def clone(self, body: dict[str, Any]) -> dict[str, Any]:
        """New voice cloned from a recording on this PC; needs `consent: true`: `{job_id}`. The recording is
        judged here, so a bad one is said at once (the job prepares it again: it may wait for hours)."""
        name, test_line, sample = self._clone_fields(body)
        from ns_tts.sample import prepare_sample

        with tempfile.TemporaryDirectory(prefix="ns-voice-") as td:
            try:
                _wav, report = prepare_sample(sample, Path(td))
            except NsError as e:
                raise sample_error(e) from e
        self.s.log.info("voice_sample_ok", seconds=round(report.seconds, 1), snr_db=report.snr_db)
        return self._job({"do": "clone", "name": name, "sample_path": str(sample), "test_line": test_line,
                          "title": f"Making the voice {name}"})  # fmt: skip
