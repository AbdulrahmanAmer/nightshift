"""Creating and managing dashboard jobs: run, clip, learn, verify; plus upload plumbing (component C9)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import ValidationError

from ns_common import diskneed
from ns_common.config import load_runtime
from ns_common.db import claim_dir, claim_job_id, new_job_id
from ns_common.devmode import fake_footage
from ns_common.errors import NsError
from ns_common.models import CLIP_MAX_S, CLIP_MIN_S, CLIPS_MAX, JobRunRequest
from ns_common.paths import Paths
from ns_common.secrets_names import SHORT_NAMES
from ns_dashboard import studio_bridge
from ns_dashboard.adapters import Adapters
from ns_dashboard.common import KNOWN_FORMATS, now_iso, offered_formats
from ns_dashboard.errors import AdapterUnavailable, ApiError, room_refusal
from ns_dashboard.jobs import Handler, JobControl, JobRecord, owed_after_stop, scheduled_text
from ns_dashboard.state import AppState
from ns_dashboard.svc_channels import ChannelsService
from ns_dashboard.svc_voices import run_voice_job
from ns_dashboard.templates import clipper_can_run, load_templates
from ns_dashboard.uploads import ALLOWED_EXT, CHUNK, UploadInfo, UploadManager, find_source
from ns_studio import diskroom
from ns_studio.clipper.source import require_heard
from ns_studio.footage_keys import NO_FOOTAGE_KEY, refused_sentence
from ns_studio.series.plain import script_problem

CLIP_PARAM_KEYS = ("channel", "template", "max_clips", "min_s", "max_s", "caption_style", "rights_confirmed")
MAX_CSV_BYTES = 20 * 1024 * 1024
RETRY_LOOKBACK = 200  # how many of the newest story jobs Retry reads to find a continuation of the same card


URL_RE = re.compile(r"^https?://[^\s/@:]+(?::\d+)?(?:[/?#]\S*)?$", re.IGNORECASE)
MAX_URL_CHARS = 2000


def clean_url(value: Any) -> str | None:
    """A validated http(s) link (no credentials, no spaces), or None when no link was given."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if len(text) > MAX_URL_CHARS or not URL_RE.match(text):
        raise ApiError(
            400, "bad_url", "Paste a full web link that starts with http:// or https://",
            hint="Links with a user name or password in them are not accepted.",
        )
    return text


def read_clip_layout(paths: Paths | None, studio_job_id: Any) -> dict[str, Any] | None:
    """What the Clipper chose for a clip job (`clip_layout.json`): the layout, per clip, and any face cam."""
    if paths is None or not isinstance(studio_job_id, str) or not studio_job_id:
        return None
    try:
        raw = json.loads((paths.job_dir(studio_job_id) / "clip_layout.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("template"), str):
        return None
    return {
        "template": raw["template"],
        "per_clip": raw.get("per_clip") or {},
        "notes": raw.get("notes") or {},
        "no_facecam": raw.get("facecam") in (None, {}),
    }


def read_clip_report(paths: Paths | None, studio_job_id: Any) -> dict[str, Any] | None:
    """Which clips a clip job made, which it left out and why (`clip_report.json`); None without one."""
    if paths is None or not isinstance(studio_job_id, str) or not studio_job_id:
        return None
    try:
        raw = json.loads((paths.job_dir(studio_job_id) / "clip_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def build_handlers(adapters: Adapters, paths: Paths | None = None) -> dict[str, Handler]:
    """Job handlers that call the adapters; each returns the job's `result`.

    With `paths`, a clip result also says which layout the Clipper chose (`layout`).
    """

    def run_handler(ctl: JobControl) -> dict[str, Any]:
        p = ctl.params
        if p.get("resume_job_id"):  # "Retry from where it stopped": the same studio job, not a new story
            again = str(p["resume_job_id"])
            ids = adapters.run.run(
                ctl, str(p["channel"]), str(p["format"]), p.get("count"), resume_job_id=again
            )
            return {"output_ids": ids, "resumed": p.get("resume_job_id"), **ctl.extras}
        if p.get("script"):  # the owner's own story text: one video made from it, the model writes nothing
            ids = adapters.run.run(
                ctl, str(p["channel"]), str(p["format"]), 1,
                script=str(p["script"]), script_title=p.get("script_title"),
            )
            return {"output_ids": ids, **ctl.extras}
        ids = adapters.run.run(ctl, str(p["channel"]), str(p["format"]), p.get("count"))
        return {"output_ids": ids, **ctl.extras}

    def clip_handler(ctl: JobControl) -> dict[str, Any]:
        p = ctl.params
        opts = {k: p.get(k) for k in CLIP_PARAM_KEYS}
        opts["rerun"] = bool(p.get("rerun"))
        if p.get("studio_job_id"):  # "Re-run with another template": the later stages of an earlier clip job
            ids = adapters.clip.rerun(ctl, str(p["studio_job_id"]), opts)
            done = {"output_ids": ids, "source_id": p.get("source_id"), "rerun_of": p.get("rerun_of"),
                    "layout": read_clip_layout(paths, p["studio_job_id"]),
                    "report": read_clip_report(paths, p["studio_job_id"])}
            return {**done, **ctl.extras}
        if p.get("url"):  # download first (stage "download"), then run the usual pipeline on the file
            source = adapters.clip.fetch_url(ctl, str(p["url"]), str(p["source_id"]))
        else:
            source = Path(str(p["source_path"]))
        ids = adapters.clip.clip(ctl, source, str(p["source_id"]), opts)
        layout = read_clip_layout(paths, ctl.extras.get("studio_job_id"))
        report = read_clip_report(paths, ctl.extras.get("studio_job_id"))
        return {"output_ids": ids, "source_id": p["source_id"], "layout": layout, "report": report,
                **ctl.extras}

    def learn_handler(ctl: JobControl) -> dict[str, Any]:
        return adapters.learn.import_csv(ctl, Path(str(ctl.params["csv_path"])))

    def verify_handler(ctl: JobControl) -> dict[str, Any]:
        return adapters.verify.verify(ctl, bool(ctl.params.get("quick", True)))

    def series_part_handler(ctl: JobControl) -> dict[str, Any]:
        p = ctl.params
        ids = adapters.series.produce(ctl, p)
        return {"output_ids": ids, "story_slug": p.get("story_slug"), "part_n": p.get("part_n")}

    def apply_voice_handler(ctl: JobControl) -> dict[str, Any]:
        """Library > Voices > Create it now: the setup voice, with progress and Cancel."""
        name = adapters.voice_maker.apply_pending(ctl)
        return {"created": name, "name": ctl.params.get("name")}

    def voice_handler(ctl: JobControl) -> dict[str, Any]:
        """A sample, a designed or a cloned voice (Library > Voices, Channels > Hear a sample)."""
        if paths is None:
            raise RuntimeError("a voice job needs the home's paths")
        return run_voice_job(adapters, paths, ctl)

    return {
        "run": run_handler,
        "clip": clip_handler,
        "learn": learn_handler,
        "verify": verify_handler,
        "series_part": series_part_handler,
        "apply_voice": apply_voice_handler,
        "voice": voice_handler,
    }


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int | float):
        return int(value)
    if isinstance(value, list | tuple | dict | set):
        return len(value)
    return 0


def learn_response(result: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
    """Shape an import result as `{matched, unmatched, summary: [str], changes: [{pool, option, delta}]}`."""
    matched = _count(result.get("matched"))
    unmatched_raw = result.get("unmatched", [])
    unmatched = _count(unmatched_raw)
    changes: list[dict[str, Any]] = []
    for c in result.get("changes") or result.get("weight_changes") or []:
        if isinstance(c, dict):
            delta = c.get("delta", c.get("change", 0))
            changes.append(
                {"pool": c.get("pool", ""), "option": c.get("option", ""), "delta": float(delta or 0)}
            )
    summary = result.get("summary")
    if not (isinstance(summary, list) and all(isinstance(s, str) for s in summary)):
        summary = [
            f"{matched} row(s) matched videos you uploaded.",
            f"{unmatched} row(s) had no matching upload yet.",
        ]
        for c in sorted(changes, key=lambda x: -abs(x["delta"]))[:3]:
            word = "up" if c["delta"] > 0 else "down"
            summary.append(f"'{c['option']}' ({c['pool']}) moved {word} by {abs(c['delta']):.2f}.")
    out: dict[str, Any] = {"matched": matched, "unmatched": unmatched, "summary": summary, "changes": changes}
    if isinstance(unmatched_raw, list):
        out["unmatched_rows"] = unmatched_raw
    if job_id:
        out["job_id"] = job_id
    return out


MAX_SCHEDULE_AHEAD = timedelta(days=31)


def parse_schedule_at(value: Any, now: datetime) -> datetime | None:
    """The start time of a job request as an aware local datetime, or None to start now.

    `null`, an empty value and a time that has already passed all mean "now". A time without a zone is the
    PC's local time (CR-C3-UI-5). Raises 422 for text that is not a date and time, or one over 31 days away.
    """
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        at = value
    elif isinstance(value, str):
        try:
            at = datetime.fromisoformat(value.strip())
        except ValueError as e:
            raise ApiError(
                422, "invalid_options", "'schedule_at' must be a date and time such as 2026-11-03T02:00."
            ) from e
    else:
        raise ApiError(422, "invalid_options", "'schedule_at' must be a date and time or null.")
    at = at.astimezone()
    if at - now > MAX_SCHEDULE_AHEAD:
        raise ApiError(422, "invalid_options", "'schedule_at' can be at most 31 days from now.")
    return at if at > now else None


def _max_clips(body: dict[str, Any], default: int | None = None) -> int | None:
    """The owner's limit on the number of clips; None: the length of the video decides."""
    if body.get("max_clips") in (None, ""):
        return default
    return _int(body, "max_clips", 1, 1, CLIPS_MAX)


def _int(body: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    raw = body.get(key)
    if raw in (None, ""):
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError) as e:
        raise ApiError(422, "invalid_options", f"'{key}' must be a whole number.") from e
    if not lo <= val <= hi:
        raise ApiError(422, "invalid_options", f"'{key}' must be between {lo} and {hi}.")
    return val


class JobsService:
    """Validates requests, creates `dashboard_jobs` rows and wakes the worker."""

    def __init__(self, state: AppState, channels: ChannelsService) -> None:
        self.s = state
        self.channels = channels
        self.uploads = UploadManager(state.paths)

    def _accepting(self) -> None:
        if self.s.draining:
            raise ApiError(503, "shutting_down", "Nightshift is shutting down and not accepting new jobs.")

    def _schedule(self, body: dict[str, Any]) -> datetime | None:
        return parse_schedule_at(body.get("schedule_at"), self.s.store.clock())

    def _enqueue(
        self, kind: str, channel: str | None, params: dict[str, Any], schedule_at: datetime | None = None
    ) -> dict[str, Any]:
        """Insert the job; with `schedule_at` it stays `queued` (message "Scheduled for ...") until then."""
        if schedule_at is not None:
            params = {**params, "schedule_at": schedule_at.isoformat(timespec="seconds")}
        rec = self.s.store.create(kind, channel, params)
        if schedule_at is not None:
            self.s.store.update_progress(rec.job_id, 0.0, scheduled_text(schedule_at))
            rec = self.s.store.get(rec.job_id) or rec
        self.s.worker.enqueue(rec.job_id)
        self.s.hub.publish("dashboard_job", rec.to_dict())
        return rec.to_dict()

    def _room(self, check: Callable[[], object]) -> None:
        """Run a free-space check (``ns_studio.diskroom``): NS-E104 is the API's 507, nothing is queued."""
        try:
            check()
        except NsError as e:
            if e.code != "NS-E104":
                raise
            raise room_refusal(e) from e

    def _fake(self) -> tuple[str, ...]:
        """The services faked for the room estimate: the clip source, when the dashboard runs on fakes."""
        return ("clips",) if self.s.fake_services else ()

    def _story_room(self, slug: str, fmt: str, resume_dir: Path | None = None) -> None:
        """Refuse a story job (D-33) when the home's volume has less room than ``fmt`` needs (a resume: the
        rest)."""
        channel = self.channels.load(slug)
        self._room(lambda: diskroom.require_story_room(
            self.s.paths, self.s.log, channel, fmt, fake=self._fake(), resume_dir=resume_dir))

    def _require_footage_key(self) -> None:
        """Refuse a story video when no stock-footage key is stored (gap L3): `clips` would fail an hour in.

        Not checked with fake services, in dev mode or in the `fake_footage` engine test (docs/DEV_MODE.md):
        they bring their own footage. Nor when the keyring cannot be read at all (then nothing is known, and
        the run itself reports what it finds).
        """
        if self.s.fake_services or fake_footage(self.s.paths):
            return              # fakes, dev mode and the fake_footage engine test bring their own footage
        for name in SHORT_NAMES:
            try:
                if self.s.adapters.keyring.get(name):
                    return
            except AdapterUnavailable:
                return
        raise ApiError(
            409, "NS-E502", NO_FOOTAGE_KEY,
            hint="Pixabay gives a free key in a minute. Keys are entered by the owner in Settings.",
        )

    # --- creation ---
    def create_run(self, body: dict[str, Any]) -> dict[str, Any]:
        """Queue `studio run` for one channel; `schedule_at` (null = now) holds it until that time."""
        self._accepting()
        slug, params = self._run_params(body)
        self._require_footage_key()
        self._story_room(slug, params["format"])
        when = self._schedule(body)
        out = self._enqueue("run", slug, params, when)
        said = None if when is not None else self._refused_key_sentence()
        if said:  # card stock-truth: what the kept key check already knows, on the card from the start
            self.s.store.update_progress(out["job_id"], 0.0, said)
            rec = self.s.store.get(out["job_id"])
            if rec is not None:
                out = rec.to_dict()
        return out

    def _refused_key_sentence(self) -> str | None:
        """The sentence of a stored key the kept check (`footage_keys`) found refused, without asking the site
        (the run's own check asks when the answer is old); None when nothing is known or with fakes."""
        if self.s.fake_services or fake_footage(self.s.paths):
            return None
        keys: dict[str, str] = {}
        for full, short in SHORT_NAMES.items():
            try:
                value = self.s.adapters.keyring.get(full)
            except AdapterUnavailable:
                return None
            if value:
                keys[short] = value
        return refused_sentence(self.s.paths, keys)

    def check_run(self, body: dict[str, Any]) -> None:
        """Refuse a run request for what is wrong with it (channel, type, script) without queuing anything.

        The Assistant calls this before it shows a confirm card, so the owner is never asked to say Yes to a
        request that `create_run` would turn down: it makes the same checks, in the same order.
        """
        self._accepting()
        slug, params = self._run_params(body)
        self._require_footage_key()
        self._story_room(slug, params["format"])
        self._schedule(body)

    def _run_params(self, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """The channel slug and stored params of a run request; ApiError for anything that cannot run."""
        slug = str(body.get("channel") or "")
        ch = self.channels.load(slug)
        self._require_not_paused(ch.display_name, ch.status)
        fmt = str(body.get("format") or ch.format)
        if fmt not in offered_formats():
            if fmt in KNOWN_FORMATS:
                raise ApiError(422, "invalid_options", f"'{fmt}' is not available yet.")
            raise ApiError(422, "invalid_options", f"Unknown video type '{fmt}'.")
        count = body.get("count")
        n = _int(body, "count", 1, 1, 20) if count else None
        params: dict[str, Any] = {"channel": slug, "format": fmt, "count": n}
        if body.get("script") is not None:
            params.update(self._script_params(body, fmt, n, list(ch.pools.pacings), ch.voice.speed))
        return slug, params

    @staticmethod
    def _require_not_paused(display_name: str, status: str) -> None:
        """Refuse story work for a paused channel: the one answer for a new run and for Retry (P47)."""
        if status == "paused":
            raise ApiError(409, "channel_paused", f"'{display_name}' is paused. Resume it first.")

    @staticmethod
    def _script_params(
        body: dict[str, Any], fmt: str, count: int | None, pacings: list[str], voice_speed: float = 1.0
    ) -> dict[str, Any]:
        """The story text of `JobRunRequest` (`script`, `script_title`), checked for a Short or a long video.

        `JobRunRequest` is the one place that knows the length limits and the one-video rule; `plan_script`
        refuses what the pipeline would reject after the voice or the render (length at the channel's pace,
        banned phrases, long sentences, chapter headings).
        """
        if fmt not in ("shorts_only", "master_first"):
            raise ApiError(422, "invalid_options", "A script becomes a Short or a long video, not that type.")
        try:
            req = JobRunRequest(
                channel=str(body.get("channel") or ""), format=fmt, count=count,
                script=body.get("script"), script_title=body.get("script_title"),
            )
        except ValidationError as e:
            first = e.errors()[0]
            msg = str(first.get("msg", "")).removeprefix("Value error, ") or "That script cannot be used."
            raise ApiError(422, "invalid_options", msg) from e
        problem = script_problem(str(req.script), fmt, pacings, req.script_title, voice_speed)
        if problem:
            raise ApiError(422, "invalid_options", problem)
        return {"script": req.script, "script_title": req.script_title, "count": 1}

    def create_resume(self, job_id: str) -> dict[str, Any]:
        """Queue the failed story job `job_id` again from the stage where it stopped (same studio job).

        A new `run` row continues the studio job the failed one announced (`result.studio_job_ids`; the last
        one is the one that failed): its finished stages are kept, so a failure at voice, clips or render does
        not repeat the language-model pass or write a different story. A request for several videos also
        gets the videos it had not started yet (`jobs.owed_after_stop`), so Retry never covers less than was
        asked for. A failed clip job is queued again as a new clip job from the same upload or link
        (`_retry_clip`).
        """
        self._accepting()
        rec = self.s.store.get(job_id)
        if rec is not None and rec.kind == "clip":
            return self._retry_clip(rec)
        channel, params = self._resume_params(job_id)
        return self._enqueue("run", channel, params)

    def check_resume(self, job_id: str) -> None:
        """Refuse `create_resume` for what is wrong with it, queuing nothing (the Assistant's card gate)."""
        self._accepting()
        rec = self.s.store.get(job_id)
        if rec is not None and rec.kind == "clip":
            self._clip_retry_params(rec)
            return
        self._resume_params(job_id)

    def _retry_clip(self, rec: JobRecord) -> dict[str, Any]:
        """Queue the failed clip job again: a new clip job from the same upload or link, same options."""
        slug, params = self._clip_retry_params(rec)
        if params.get("url"):  # downloaded again, into a folder of its own (as `create_clip`)
            folder = partial(studio_bridge.download_dir, self.s.paths)
            params["source_id"] = claim_job_id("src", claim_dir(folder))
        self.s.db.execute(
            "UPDATE sources SET rights_confirmed = 1 WHERE source_id = ?", (params["source_id"],)
        )
        return self._enqueue("clip", slug, params)

    def _clip_retry_params(self, rec: JobRecord) -> tuple[str, dict[str, Any]]:
        """The channel and params of a clip job's retry; ApiError when it cannot be tried again: it did not
        fail, it is being tried again, or the upload it was made from is gone (a link is simply asked
        again)."""
        if rec.status != "failed":
            raise ApiError(409, "not_failed", "Only a job that stopped with an error can be tried again.")
        slug = rec.channel or str(rec.params.get("channel") or "")
        self._require_channel_not_paused(slug)
        for other in self.s.store.list_jobs(None, "clip", RETRY_LOOKBACK):
            if other.status in ("queued", "running") and other.params.get("resume_of") == rec.job_id:
                raise ApiError(409, "already_queued", "That job is already being tried again.")
        params: dict[str, Any] = {k: rec.params.get(k) for k in CLIP_PARAM_KEYS}
        source_id = str(rec.params.get("source_id") or "")
        url = rec.params.get("url")
        found: Path | None = None
        if url:
            params.update(url=url, source_path=None)
        else:
            kept = Path(str(rec.params["source_path"])) if rec.params.get("source_path") else None
            found = kept if kept is not None and kept.is_file() else None
            if found is None and source_id:
                found = find_source(self.s.paths, source_id) or self._registered_source(source_id)
            if found is None:
                raise ApiError(
                    409, "cannot_resume",
                    "The video that job was made from is gone, so it cannot be tried again.",
                    hint="Add the video again from the Create page.",
                )
            params["source_path"] = str(found)
        params.update(source_id=source_id, rerun=bool(rec.params.get("rerun")), resume_of=rec.job_id)
        self._room(lambda: diskroom.require_clip_room(
            self.s.paths, self.s.log, max_clips=int(params.get("max_clips") or 6), url_source=bool(url),
            source=found, fake=self._fake()))
        return slug, params

    def _resume_params(self, job_id: str) -> tuple[str, dict[str, Any]]:
        """The channel and stored params of a resume request; ApiError for a job that cannot be continued."""
        rec = self.s.store.get(job_id)
        if rec is None or rec.kind != "run":
            raise ApiError(404, "not_found", "That story job was not found.")
        if rec.status != "failed":
            raise ApiError(409, "not_failed", "Only a job that stopped with an error can be continued.")
        self._require_channel_not_paused(rec.channel or str(rec.params.get("channel") or ""))
        result = rec.result or {}
        # What the request still owes, decided where the worker decides it (`owed_after_stop`): the video it
        # was making (the last studio job of the pass that stopped) and the videos it had not started. The
        # videos of earlier passes (`made_job_ids`, a request a pause had put back in line) are finished.
        made = {str(i) for i in rec.params.get("made_job_ids") or []}
        seen = [str(i) for i in result.get("studio_job_ids") or [] if i and str(i) not in made]
        stop = result.get("stop") if isinstance(result.get("stop"), dict) else None
        owed = owed_after_stop(rec.params, seen, stop)
        studio_job: str | None = owed["resume_job_id"]
        if owed["count"] < 1 or (studio_job is None and not stop and not made):
            raise ApiError(
                409, "cannot_resume", "That job stopped before it made anything to continue from.",
                hint="Start a new video from the Create page.",
            )
        if studio_job is not None and not self.s.paths.job_dir(studio_job).joinpath("job.json").exists():
            raise ApiError(
                409, "cannot_resume", "The files of that job are gone, so it cannot be continued.",
                hint="Start a new video from the Create page.",
            )
        new_videos = owed["count"] - (1 if studio_job else 0)
        for other in self.s.store.list_jobs(None, "run", RETRY_LOOKBACK):
            mine = other.params.get("resume_of") == rec.job_id
            same = studio_job is not None and other.params.get("resume_job_id") == studio_job
            if other.status in ("queued", "running") and (mine or same):
                raise ApiError(409, "already_queued", "That job is already being continued.")
            # A second Retry of the same card is harmless while it only continues one studio job (its finished
            # stages are skipped). One that also makes the videos the request still owed would make them
            # twice, so it is refused once a continuation of this card has started work (P47).
            began = other.status in ("done", "failed") or bool((other.result or {}).get("studio_job_ids"))
            if new_videos > 0 and mine and began:
                raise ApiError(
                    409, "already_continued", f"That job was already continued (job {other.job_id}).",
                    hint="The newer job's card says what it made; press Retry there if it stopped.",
                )
        channel = rec.channel or str(rec.params.get("channel") or "")
        self._require_footage_key()
        # a resume writes only what the unfinished stages write (the finished ones are kept)
        folder = self.s.paths.job_dir(studio_job) if studio_job is not None else None
        self._story_room(channel, str(rec.params.get("format") or ""), folder)
        params: dict[str, Any] = {
            "channel": channel, "format": str(rec.params.get("format") or ""), "count": owed["count"],
        }
        if studio_job is not None:
            params["resume_job_id"] = studio_job
        elif rec.params.get("script"):  # the owner's own text, stopped before its video began: made from it
            params.update(script=rec.params["script"], script_title=rec.params.get("script_title"))
        params["resume_of"] = rec.job_id
        return channel, params

    def _require_channel_not_paused(self, slug: str) -> None:
        """Retry of a job of a paused channel is refused like a new run. A channel that is gone or whose
        profile cannot be read is not a pause: that case keeps its old answer (the run reports it)."""
        if not slug:
            return
        try:
            ch = self.channels.load(slug)
        except ApiError:
            return
        self._require_not_paused(ch.display_name, ch.status)

    def _clip_layout(self, template: str) -> str:
        """The layout id of a clip request, refused before anything is queued when the clipper cannot cut it.

        The list offered on the Create page also holds layouts the owner added in Library > Formats; the
        clipper cannot run those yet, and finding out in the Layout stage would waste the whole analysis.
        """
        known = {t["id"]: t for t in load_templates(self.s.paths)}
        if template not in known:
            raise ApiError(422, "invalid_options", f"Unknown layout '{template}'.")
        if not clipper_can_run(template):
            raise ApiError(
                422, "invalid_options",
                f"Nightshift cannot make clips with your own layout '{known[template]['label']}' yet. "
                "Pick one of the shipped layouts.",
            )
        return template

    def create_clip_rerun(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run the later stages of a finished clip job again with another template (no new transcription)."""
        self._accepting()
        rec, params = self._rerun_params(body)
        return self._enqueue("clip", rec.channel, params)

    def check_clip_rerun(self, body: dict[str, Any]) -> None:
        """Refuse `create_clip_rerun` for what is wrong with it, queuing nothing (the Assistant card gate)."""
        self._accepting()
        self._rerun_params(body)

    def _rerun_params(self, body: dict[str, Any]) -> tuple[JobRecord, dict[str, Any]]:
        """The finished clip job and the params of its re-run; ApiError for anything that cannot run."""
        rec = self.s.store.get(str(body.get("job_id") or ""))
        if rec is None or rec.kind != "clip":
            raise ApiError(404, "not_found", "That clip job was not found.")
        if rec.status in ("failed", "cancelled"):
            how = "stopped with an error" if rec.status == "failed" else "was cancelled"
            raise ApiError(
                409, "not_finished", f"Only a finished clip job can be cut again, and that one {how}.",
                hint="Start the clips again from the Create page"
                + (", or fix the cause shown on its card first." if rec.status == "failed" else "."),
            )
        if rec.status != "done":
            raise ApiError(409, "not_finished", "Wait until that clip job has finished.")
        template = self._clip_layout(str(body.get("template") or ""))
        studio_job_id = self._studio_job_id(rec.result or {})
        if studio_job_id is None:
            raise ApiError(
                409, "cannot_rerun", "That clip job cannot be re-run.",
                hint="Start a new clip job from the Create page.",
            )
        params = {k: rec.params.get(k) for k in CLIP_PARAM_KEYS}
        max_clips = _max_clips(body, params.get("max_clips"))
        params.update(
            {
                "template": template,
                "max_clips": max_clips,
                "studio_job_id": studio_job_id,
                "rerun_of": rec.job_id,
                "source_id": rec.params.get("source_id"),
                "rights_confirmed": True,
            }
        )
        # the later stages only (selection, layout, captions, render, QC, outbox): the renders
        self._room(lambda: diskroom.require_clip_room(
            self.s.paths, self.s.log, max_clips=max_clips, rerun=True, fake=self._fake(),
            job_dir=self.s.paths.job_dir(studio_job_id)))
        return rec, params

    def _studio_job_id(self, result: dict[str, Any]) -> str | None:
        """The studio job directory of a finished clip job: noted in its result, else from its outputs."""
        noted = result.get("studio_job_id")
        if isinstance(noted, str) and noted:
            return noted
        ids = [str(i) for i in result.get("output_ids") or []]
        if not ids:
            return None
        marks = ",".join("?" for _ in ids)
        row = self.s.db.one(f"SELECT job_id FROM outputs WHERE output_id IN ({marks}) LIMIT 1", ids)
        return str(row["job_id"]) if row else None

    def create_verify(self, body: dict[str, Any]) -> dict[str, Any]:
        """Queue `ns verify`."""
        self.check_verify()
        return self._enqueue("verify", None, {"quick": bool(body.get("quick", True))})

    def check_verify(self) -> None:
        """Refuse `create_verify` while Nightshift is shutting down (the Assistant's card gate)."""
        self._accepting()

    @staticmethod
    def _csv_name(filename: str) -> str:
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename or "analytics.csv").name) or "analytics.csv"
        if not name.lower().endswith(".csv"):
            raise ApiError(400, "bad_file_type", "Please choose the .csv file exported from YouTube Studio.")
        return name

    @staticmethod
    def _csv_size(size: int) -> None:
        if size <= 0:
            raise ApiError(400, "empty_file", "That file is empty.")
        if size > MAX_CSV_BYTES:
            raise ApiError(413, "file_too_large", "That CSV is larger than 20 MB.")

    def check_csv_file(self, path: Path) -> None:
        """Refuse `import_learn` for a file it would turn down, saving nothing (the Assistant's card gate)."""
        self._accepting()
        if not path.is_file():
            raise ApiError(400, "bad_path", f"'{path}' is not a file on this PC.")
        self._csv_name(path.name)
        self._csv_size(path.stat().st_size)

    def _save_csv(self, filename: str, fh: BinaryIO) -> dict[str, Any]:
        """Save an analytics CSV under `imports/analytics` and create its (inline) learn job."""
        self._accepting()
        name = self._csv_name(filename)
        data = fh.read(MAX_CSV_BYTES + 1)
        self._csv_size(len(data))
        dest_dir = self.s.paths.imports_analytics
        dest_dir.mkdir(parents=True, exist_ok=True)
        stamp = now_iso().replace(":", "").replace("-", "")[:15]
        dest = dest_dir / f"{stamp}-{name}"
        dest.write_bytes(data)
        rec = self.s.store.create("learn", None, {"csv_path": str(dest), "filename": name})
        return rec.to_dict()

    def import_learn(self, filename: str, fh: BinaryIO) -> dict[str, Any]:
        """Import an analytics CSV now (no GPU needed) and answer with the plain-English result.

        The import still runs as a `learn` job so it shows up in the job history.
        """
        job = self._save_csv(filename, fh)
        done = self.s.worker.run_inline(job["job_id"])
        if done.status != "done":
            raise ApiError(500, "learn_failed", done.message or "The import failed.")
        return learn_response(done.result or {}, done.job_id)

    def import_stream(self, filename: str, fh: BinaryIO) -> UploadInfo:
        """Store a streamed multipart upload through the chunked-upload manager."""
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(0)
        info = self.uploads.start(filename, size)
        try:
            offset = 0
            while offset < size:
                block = fh.read(CHUNK)
                if not block:
                    break
                info = self.uploads.append(info.upload_id, offset, block)
                offset += len(block)
            return self.uploads.complete(info.upload_id)
        except BaseException:  # a full drive: half a video helps nobody
            self.uploads.discard(info.upload_id)
            raise

    def require_rights(self, body: dict[str, Any]) -> None:
        """Refuse to start without the owner's rights confirmation (spec 19.1); also blocks while draining."""
        self._accepting()
        if body.get("rights_confirmed") is not True:
            raise ApiError(
                400, "rights_required", "Please confirm that you own this video or are licensed to use it.",
                hint="Tick 'I own or have rights to this video' before starting.",
            )

    def create_clip_from_stream(self, body: dict[str, Any], filename: str, fh: BinaryIO) -> dict[str, Any]:
        """Queue a Clipper job for a video sent with the request. Everything that can refuse the job is asked
        before the video is stored (up to 64 GB), and it is deleted when the job is refused all the same."""
        self._clip_options(body)
        if Path(filename).suffix.lower() not in ALLOWED_EXT:
            raise ApiError(400, "bad_file_type", f"'{filename}' is not a supported video file.")
        size = fh.seek(0, 2)
        need = diskneed.clip_need(_max_clips(body) or 1, source_bytes=size, video_s=0.0)  # what is known now
        self._room(lambda: diskneed.require_room(need, self.s.paths.home, log=self.s.log))
        uploaded = self.import_stream(filename, fh)
        try:
            return self.create_clip(body, uploaded)
        except BaseException:
            self.uploads.discard(uploaded.upload_id)
            raise

    def create_clip(self, body: dict[str, Any], uploaded: UploadInfo | None = None) -> dict[str, Any]:
        """Queue a Clipper job. `uploaded` is a multipart file already stored via `import_stream`."""
        slug, params, schedule_at, source_id = self._clip_params(body, uploaded)
        if params.get("url"):
            # A linked video is downloaded into a folder named by its source id, and that folder is deleted
            # when the job ends. The id is taken by making the folder, so two links never share one (D-ids).
            folder = partial(studio_bridge.download_dir, self.s.paths)
            source_id = params["source_id"] = claim_job_id("src", claim_dir(folder))
        # the Clipper import creates the `sources` row; for a re-run it exists, so record the rights now
        self.s.db.execute("UPDATE sources SET rights_confirmed = 1 WHERE source_id = ?", (source_id,))
        return self._enqueue("clip", slug, params, schedule_at)

    def check_clip(self, body: dict[str, Any]) -> None:
        """Refuse `create_clip` for what is wrong with it, queuing nothing (the Assistant's card gate)."""
        self._clip_params(body, None)

    def _require_heard(self, language: str) -> None:
        """Refuse clips for a channel whose language the installed speech model does not know (NS-E405)."""
        if self.s.fake_services:
            return
        try:
            model = load_runtime(self.s.paths).whisper.model
        except (NsError, ValueError, OSError):
            return  # a missing or damaged runtime.json is the job's own error, with its own words
        try:
            require_heard(model, language, "this channel is set to")
        except NsError as e:
            raise ApiError(422, e.code, f"{e.definition.message} {e.detail}", hint=e.definition.hint) from e

    def _clip_options(self, body: dict[str, Any]) -> tuple[str, dict[str, Any], datetime | None]:
        """Channel, options and start time of a clip request, before its video is looked at; ApiError if one
        of them is wrong."""
        self.require_rights(body)
        schedule_at = self._schedule(body)
        slug = str(body.get("channel") or "")
        self._require_heard(self.channels.load(slug).language)
        template = self._clip_layout(str(body.get("template") or "auto"))
        min_s = _int(body, "min_s", 20, CLIP_MIN_S, CLIP_MAX_S - 1)
        max_s = _int(body, "max_s", 60, CLIP_MIN_S + 1, CLIP_MAX_S)
        if max_s <= min_s:
            raise ApiError(422, "invalid_options", "'max_s' must be larger than 'min_s'.")
        params: dict[str, Any] = {
            "channel": slug,
            "template": template,
            "max_clips": _max_clips(body),
            "min_s": min_s,
            "max_s": max_s,
            "caption_style": body.get("caption_style") or None,
            "rights_confirmed": True,
        }
        return slug, params, schedule_at

    def _clip_params(
        self, body: dict[str, Any], uploaded: UploadInfo | None
    ) -> tuple[str, dict[str, Any], datetime | None, str]:
        """Channel, stored params, start time and source id of a clip request; ApiError if it cannot run."""
        slug, params, schedule_at = self._clip_options(body)
        url = clean_url(body.get("url"))
        if url:
            if uploaded is not None or any(body.get(k) for k in ("path", "upload_id", "source_id")):
                raise ApiError(422, "invalid_options", "Give either a link, a file, or a path, not several.")
            # a candidate only: `check_clip` (the Assistant's dry run) and a refusal below must leave nothing
            # behind, so `create_clip` takes the real id once nothing can refuse the job any more
            source_id, source_path, rerun = new_job_id("src"), None, False
            params["url"] = url
        else:
            source_id, source_path, rerun = self._resolve_source(body, uploaded)
        params.update({"source_id": source_id, "source_path": str(source_path) if source_path else None,
                       "rerun": rerun})
        self._room(lambda: diskroom.require_clip_room(
            self.s.paths, self.s.log, max_clips=params["max_clips"], url_source=bool(url),
            source=source_path, fake=self._fake()))
        return slug, params, schedule_at, source_id

    def _registered_source(self, source_id: str) -> Path | None:
        """Path stored in the `sources` table (set by the Clipper import), if the file still exists."""
        row = self.s.db.one("SELECT path FROM sources WHERE source_id = ?", (source_id,))
        if row is None:
            return None
        p = Path(row["path"])
        return p if p.is_file() else None

    def _resolve_source(self, body: dict[str, Any], uploaded: UploadInfo | None) -> tuple[str, Path, bool]:
        if uploaded is not None and uploaded.path:
            return uploaded.source_id, Path(uploaded.path), False
        for key, rerun in (("upload_id", False), ("source_id", True)):
            sid = body.get(key)
            if sid:
                found = find_source(self.s.paths, str(sid)) or self._registered_source(str(sid))
                if found is None:
                    code = "upload_incomplete" if key == "upload_id" else "not_found"
                    status = 409 if key == "upload_id" else 404
                    raise ApiError(status, code, "That video has not finished uploading, or it was removed "
                                   "a week after its clips were made. Add it again.")
                if key == "upload_id" and found.suffix.lower() not in ALLOWED_EXT:
                    raise ApiError(400, "bad_file_type", f"'{found.suffix}' is a voice recording.")
                return str(sid), found, rerun
        raw = body.get("path")
        if raw:
            p = Path(str(raw)).expanduser()
            if not p.is_file() or p.suffix.lower() not in ALLOWED_EXT:
                raise ApiError(400, "bad_path", f"'{raw}' is not a video file on this PC.")
            # a label only: a file on this PC is imported under an id made from its content, and no folder is
            # named by this one
            return new_job_id("src"), p, False
        raise ApiError(400, "no_source", "Choose a video: upload it, give a local path, or paste a link.")

    # --- queries / cancel ---
    def list_jobs(self, status: str | None, kind: str | None, limit: int) -> list[dict[str, Any]]:
        """Newest first."""
        return [j.to_dict() for j in self.s.store.list_jobs(status or None, kind or None, limit)]

    def count_jobs(self, status: str | None, kind: str | None) -> int:
        """How many jobs `list_jobs` finds without its limit (the answer's `X-Total-Count`)."""
        return self.s.store.count_jobs(status or None, kind or None)

    def get(self, job_id: str) -> dict[str, Any]:
        """One job or 404."""
        rec = self.s.store.get(job_id)
        if rec is None:
            raise ApiError(404, "not_found", "That job was not found.")
        return rec.to_dict()

    def dismiss(self, job_id: str) -> dict[str, Any]:
        """Hide a finished job's card on the Create page; 409 while it is queued or running."""
        rec = self.s.store.get(job_id)
        if rec is None:
            raise ApiError(404, "not_found", "That job was not found.")
        if rec.status in ("queued", "running"):
            raise ApiError(409, "still_running",
                           "That job is still running. Cancel it first if you want it gone.")
        out = self.s.store.dismiss(job_id)
        return out.to_dict() if out is not None else self.get(job_id)

    def cancel(self, job_id: str) -> dict[str, Any]:
        """Cancel a queued or running job; 409 when it already ended."""
        self.check_cancel(job_id)
        self.s.worker.cancel(job_id)
        return self.get(job_id)

    def check_cancel(self, job_id: str) -> None:
        """Refuse `cancel` for a job that is unknown or already ended (also the Assistant's card gate)."""
        rec = self.s.store.get(job_id)
        if rec is None:
            raise ApiError(404, "not_found", "That job was not found.")
        if rec.status not in ("queued", "running"):
            raise ApiError(409, "already_finished", f"That job already ended ({rec.status}).")
