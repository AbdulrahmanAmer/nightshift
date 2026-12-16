"""C8 Clipper: the clip job stages, registered as `FORMAT_STAGES["clip"]` (spec 19.2).

import -> audio -> analyze -> transcribe (whisper) -> select + judge (llama) -> seo (llama) -> layout ->
captions -> render -> qc -> outbox. Job parameters live in `<job_dir>/clip_params.json` (`ClipParams`).
Every stage is idempotent through the C7 stage runner (inputs hash + outputs exist).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Collection
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ns_common import diskneed, ffmpeg, homeguard
from ns_common.atomic import write_text_atomic
from ns_common.config import load_runtime
from ns_common.db import claim_dir, claim_job_id, open_studio_db
from ns_common.embed_client import approx_tokens
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import (
    CANVAS_H,
    Channel,
    ClipLayout,
    Combo,
    Crop,
    FaceFrame,
    PolicyAdvice,
    PolicyCheck,
    PolicyResult,
    Runtime,
    Seo,
    Transcript,
    Word,
)
from ns_common.paths import Paths
from ns_studio.channels.crud import sync_channel_row
from ns_studio.clipper import (
    analyze,
    detect,
    framing,
    layout,
    render,
    report,
    select,
    seo,
    source,
    transcribe_stage,
)
from ns_studio.clipper.models import Analysis, ClipItem, ClipMetadata, ClipParams
from ns_studio.clipper.patience import Patience, question_key
from ns_studio.context import FAKEABLE, JobContext, build_services
from ns_studio.errors import StudioError
from ns_studio.media import captions as media_captions
from ns_studio.media import outbox as media_outbox
from ns_studio.media import qc as media_qc
from ns_studio.media import render as media_render
from ns_studio.media import transcribe as media_transcribe
from ns_studio.media import youtube_rules
from ns_studio.media.caption_plan import (
    AssOptions,
    emphasis_from_list,
    mask_profanity_setting,
    safe_zones_for,
    speaker_plan,
)
from ns_studio.media.dropped import QC_DROPPED, RENDER_DROPPED, dropped_items, write_dropped
from ns_studio.media.formats import ensure_allowed, formats_allowed
from ns_studio.media.job_formats import warn_broken_overrides
from ns_studio.media.progress import ItemProgress, key_of
from ns_studio.media.youtube_rules import Notes
from ns_studio.notifications import db_note
from ns_studio.orchestrator import FORMAT_STAGES
from ns_studio.retry import passes
from ns_studio.stages import Stage, Tenant, register
from ns_studio.text.prompts import MAX_WINDOW_CLIPS, call_json, load_prompt

CAPTION_STYLE_FALLBACK = "clean_white"


# ---------- job directory helpers ----------
def _params(ctx: JobContext) -> ClipParams:
    return ClipParams.load(ctx.job_dir)


def _source(ctx: JobContext) -> dict[str, Any]:
    info: dict[str, Any] = ctx.read_json("source.json")
    return info


def sidecar_for(info: dict[str, Any]) -> Path | None:
    """The transcript sidecar of a source: the one recorded at import, else `source.transcript.json` next
    to the stored file (an upload is registered before a sidecar can be dropped beside it;
    docs/DEV_MODE.md)."""
    if info.get("sidecar"):
        return Path(str(info["sidecar"]))
    stored = Path(str(info.get("path") or ""))
    beside = stored.with_name(f"{stored.stem}{source.SIDECAR_SUFFIX}") if stored.name else None
    return beside if beside is not None and beside.is_file() else None


def _cut_order(ctx: JobContext) -> list[ClipItem]:
    """The kept clips, then the spares, best first: the order in which clips are cut until enough are good."""
    items = [ClipItem.model_validate(d) for d in ctx.read_json("clip_plan.json")]
    return [i for i in items if i.status != "dropped"]


def _transcript(ctx: JobContext) -> Transcript:
    return Transcript.model_validate(ctx.read_json("transcript.json"))


def _layout(ctx: JobContext) -> ClipLayout:
    return ClipLayout.model_validate(ctx.read_json("clip_layout.json"))


def default_combo(channel: Channel) -> Combo:
    """A combo for clip jobs (no variation engine): first option of each of the channel's pools."""
    p = channel.pools
    return Combo(
        combo_id="clip",
        hook=p.hooks[0],
        structure=p.structures[0],
        pov_tone=p.pov_tones[0],
        pacing=p.pacings[0],
        caption_style=p.caption_styles[0] if p.caption_styles else CAPTION_STYLE_FALLBACK,
        visual_treatment=p.visual_treatments[0],
        title_formula=p.title_formulas[0],
    )


def create_clip_job(
    paths: Paths,
    channel: Channel,
    params: ClipParams,
    *,
    fake: Collection[str] = (),
    runtime: Runtime | None = None,
    llm_fixtures: Path | None = None,
    job_id: str | None = None,
    keys: dict[str, str] | None = None,
) -> JobContext:
    """Create the job directory, write `clip_params.json` and return a ready `JobContext` (format "clip").

    Card version-mismatch-writes: asked first, as `jobs.open_env` asks (`homeguard.may_write`): NS-E128 before
    a folder is made when the window's NIGHTSHIFT_HOME names an install of another version (`studio clip` was
    refused at its root before; `python -m ns_studio.clipper.cli` has no root of its own)."""
    if homeguard.may_write(paths.home):
        paths.ensure()
    rt = runtime or (Runtime.default("cpu-dev") if set(fake) >= FAKEABLE else load_runtime(paths))
    services = build_services(rt, fake=set(fake), paths=paths, keys=keys, llm_fixtures=llm_fixtures)
    db = open_studio_db(paths, NsLogger("studio", paths.logs), note=db_note(paths))  # checked once a process
    db.migrate()
    sync_channel_row(db, channel)
    # A given id is the caller's own job (a rerun, a test): its folder may exist. A new job takes its id by
    # making the folder, so it never lands in another job's folder (D-ids).
    jid = job_id or claim_job_id(channel.slug, claim_dir(paths.job_dir))
    job_dir = paths.job_dir(jid)
    job_dir.mkdir(parents=True, exist_ok=True)
    params.save(job_dir)
    return JobContext(
        job_id=jid,
        channel=channel,
        combo=default_combo(channel),
        fmt="clip",
        paths=paths,
        job_dir=job_dir,
        db=db,
        runtime=rt,
        services=services,
        log=NsLogger("studio", paths.logs, echo=False),
        prompt_versions={},
    )


# ---------- C1 import ----------
def _same_origin(prev: Any, source_ref: str) -> bool:
    """True when `source.json` was written for `source_ref` (same URL, or same local path)."""
    origin = prev.get("origin")
    if not origin:
        return False
    if source.is_url(source_ref):
        return bool(origin == source_ref)
    return Path(str(origin)) == Path(source_ref)


class ImportStage:
    """Copy the video (or download it from a URL), probe, hash, record the `sources` row.

    A URL source runs the pinned yt-dlp into `imports/clipper/_downloads/<id>/`, then goes through the same
    import; the video title becomes `sources.title` and the display name of the source.
    """

    name: str = "clip_import"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("clip_params.json",)
    outputs: tuple[str, ...] = ("source.json",)

    def run(self, ctx: JobContext) -> None:
        """Import the source (NS-E405 bad file, NS-E410 rights not confirmed, NS-E409 download failed)."""
        p = _params(ctx)
        if not p.rights_confirmed:
            raise NsError("NS-E410", "the rights box was not ticked for this video")
        existing = ctx.file("source.json")
        if existing.exists():
            prev = json.loads(existing.read_text(encoding="utf-8"))
            if _same_origin(prev, p.source):
                # a re-run with new options: source.json stays as it is, so nothing is transcribed again
                if not Path(prev["path"]).exists() and not source.is_url(p.source):
                    source.restore_source(prev)
                if Path(prev["path"]).exists():
                    source.mark_used(ctx.paths, prev["source_id"])
                    return
        ears = ctx.runtime.whisper.model if getattr(ctx.services.transcriber, "name", "") == "whisper" else ""
        source.require_heard(ears, ctx.channel.language, "this channel is set to")
        title: str | None = None
        dl_dir: Path | None = None
        if source.is_url(p.source):
            dl_dir = ctx.paths.home / "imports" / "clipper" / "_downloads" / f"dl-{_short_hash(p.source)}"
            last = {"bucket": -1}

            def progress(pct: float) -> None:
                bucket = int(pct // 10)
                if bucket != last["bucket"]:
                    last["bucket"] = bucket
                    ctx.log.info("download_progress", job_id=ctx.job_id, percent=round(pct, 1))

            video = source.import_url(p.source, dl_dir, progress)
            title = source.read_download_title(dl_dir)
            try:
                self._heard(ears, video, source.read_download_language(dl_dir))
                self._room_for(ctx, p, video)
            except NsError:  # the download is given back
                shutil.rmtree(dl_dir, ignore_errors=True)
                raise
        else:
            video = Path(p.source)
            self._heard(ears, video, None)
        info = source.import_source(
            ctx.paths,
            ctx.db,
            video,
            channel=ctx.channel.slug,
            rights_confirmed=True,
            template=p.template,
            title=title,
            original_name=f"{title}{video.suffix}" if title else None,
            origin=p.source,
        )
        if dl_dir is not None:
            shutil.rmtree(dl_dir, ignore_errors=True)
        ctx.write_json("source.json", asdict(info))

    @staticmethod
    def _heard(ears: str, video: Path, said: str | None) -> None:
        """NS-E405 when the site, or the mark on the video's sound, names a language `ears` does not know."""
        source.require_heard(ears, said or source.probe_source(video)["language"], "the video is marked as")

    @staticmethod
    def _room_for(ctx: JobContext, p: ClipParams, video: Path) -> None:
        """A link was accepted on a guess of its length: now that the video is here, ask again whether the
        clips fit, before an hour of work ends on a full drive."""
        seconds = float(source.probe_source(video)["duration_s"])
        need = diskneed.clip_need(p.target(seconds), video_s=seconds)
        diskneed.require_room(need, ctx.paths.home, log=ctx.log)


def _short_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:10]


# ---------- C2 audio ----------
class AudioStage:
    """Extract `audio.wav` (16 kHz mono)."""

    name: str = "clip_audio"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("source.json",)
    outputs: tuple[str, ...] = ("audio.wav",)

    def run(self, ctx: JobContext) -> None:
        """Run FFmpeg on the imported source; its copy is brought back first when it was let go."""
        info = _source(ctx)
        source.mark_used(ctx.paths, info["source_id"])
        if not Path(info["path"]).exists():
            source.restore_source(info)
        source.extract_audio(Path(info["path"]), ctx.file("audio.wav"))


# ---------- C3 transcribe ----------
class TranscribeStage:
    """Transcribe `audio.wav` into `transcript.json` (sidecar in fake mode)."""

    name: str = "clip_transcribe"
    tenant: Tenant = "whisper"
    inputs: tuple[str, ...] = ("source.json", "audio.wav")
    outputs: tuple[str, ...] = ("transcript.json",)

    def run(self, ctx: JobContext) -> None:
        """Write the transcript; NS-E406 when it has fewer than 30 words."""
        info = _source(ctx)
        sidecar = sidecar_for(info)
        tr = transcribe_stage.run_transcription(
            ctx.services.transcriber,
            ctx.file("audio.wav"),
            sidecar=sidecar,
            source_name=info["original_name"],
            duration_s=float(info["duration_s"]),
            language=ctx.channel.language,
        )
        ctx.write_json("transcript.json", tr.model_dump(mode="json"))
        source.set_source_status(ctx.db, info["source_id"], "transcribed")


# ---------- analyze (spec 23.5 step 1) ----------
def _analysis(ctx: JobContext) -> Analysis:
    return Analysis.model_validate(ctx.read_json("analysis.json"))


class AnalyzeStage:
    """FFmpeg and face analysis of the whole video: `analysis.json` (cuts, silences, loudness, faces)."""

    name: str = "clip_analyze"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("source.json", "audio.wav")
    outputs: tuple[str, ...] = ("analysis.json",)

    def run(self, ctx: JobContext) -> None:
        """Scene cuts, silences, loudness peaks, facecam scan and faces at 1 fps over the whole video."""
        info = _source(ctx)
        video, wav = Path(info["path"]), ctx.file("audio.wav")
        dur, w, h = float(info["duration_s"]), int(info["width"]), int(info["height"])
        cuts = analyze.scene_cuts(video)
        silences, lufs, lra = analyze.audio_events(wav, dur)
        model = ctx.paths.home / "models" / "cv" / "yunet.onnx"
        detector = detect.load_detector(model)
        if detector is None:
            ctx.log.warn("faces_skipped", "OpenCV or the YuNet model is missing", model=str(model))
        tmp = ctx.subdir("tmp_detect")
        try:
            res = detect.detect_video(video, dur, (w, h), tmp, detector=detector)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        result = Analysis(
            width=w,
            height=h,
            aspect=round(w / h, 3),
            duration_s=dur,
            fps=round(float(info["fps"]), 2),
            scene_cuts=cuts,
            scene_cuts_per_min=round(len(cuts) / max(dur / 60.0, 1e-6), 2),
            silences=silences,
            loudness=analyze.media_loudness(wav, lufs, lra),
            facecam=res.facecam,
            faces=res.faces,
            n_stable_faces=res.n_stable_faces,
            faces_detected=res.faces_detected,
            seen=res.seen,
        )
        ctx.write_json("analysis.json", result.model_dump(mode="json"))
        source.set_source_status(ctx.db, info["source_id"], "analyzed")


# ---------- C4 select + judge ----------
def edge_sentences(words: list[Word]) -> tuple[str, str]:
    """First and last sentence text of a clip's words (sentences end at terminal punctuation or a pause)."""
    spans = select.sentence_spans(words)
    if not spans:
        return "", ""
    first_end, last_start = spans[0][1], spans[-1][0]
    first = " ".join(w.w for w in words if w.end <= first_end + 1e-6)
    last = " ".join(w.w for w in words if w.start >= last_start - 1e-6)
    return first, last


def prompt_video_kind(p: ClipParams, an: Analysis) -> str:
    """The kind of video the selection prompt is told: the owner's pick, else a template they chose, else the
    kind read from the analysis ("unknown" only when the analysis cannot tell)."""
    if p.video_kind and p.video_kind != "unknown":
        return p.video_kind
    if p.template != "auto":
        return p.template
    return analyze.kind_of_video(an)


CAPTION_WORDS_FILE = "clip_caption_words.json"  # per clip: the model's cleaned spelling of each ASR word
# The answer itself is short (at most ten moments, about 1,200 tokens), but a model that thinks first needs
# the room: 4096 tokens, what `complete_json` allows by default, were cut off. The prompt of a 720 s window
# at 4 words a second is about 5,500 tokens, so one request needs about 13,700 of context:
# `ns_supervisor.tune.CONTEXT_USES` declares it ("clip selection") and the tune's floor, 16384 on both
# profiles, holds it (`tests/test_llm_context_budget.py` renders the prompt and checks both).
CLIP_SELECT_MAX_TOKENS = 8192
# A window whose answer is cut all the same (NS-E302 after `complete_json`'s own repair) is asked once more as
# two halves that overlap by `select.OVERLAP_S` (`split_window`): half the text to think about. A half that is
# cut again is lost, the rest of the video is not.
SPLIT_MIN_S = 2 * select.OVERLAP_S
PROMPT_ROOM = 1500  # tokens of a window's request beside the transcript and the answer


def window_seconds(tr: Transcript, ctx_tokens: int) -> float:
    """The longest window whose transcript fits the context the story model runs with, beside the answer:
    `select.WINDOW_S`, less for a small context or a script that takes many tokens."""
    said = " ".join(f"[{s.i}] {s.start:.1f} - {s.end:.1f}: {s.text}" for s in tr.segments)
    per_s = 1.1 * approx_tokens(said) / max(tr.duration_s, 1.0)
    room = ctx_tokens - CLIP_SELECT_MAX_TOKENS - PROMPT_ROOM
    return max(SPLIT_MIN_S, min(select.WINDOW_S, room / max(per_s, 1e-6)))


def split_window(ws: float, we: float) -> list[tuple[float, float]]:
    """The two halves of window [ws, we] that `SelectStage` asks when its answer was cut: they overlap by
    `select.OVERLAP_S` around the middle, as neighbouring windows do, so a moment there is in one of them."""
    mid = (ws + we) / 2
    half = select.OVERLAP_S / 2
    return [(ws, min(we, mid + half)), (max(ws, mid - half), we)]


def load_caption_words(ctx: JobContext) -> dict[str, list[str]]:
    """`CAPTION_WORDS_FILE` as {k: display strings}; an absent, unreadable or odd file or entry is skipped.

    The sidecar only improves spelling, so one bad file or value must not stop the job (the captions then
    show the recogniser's words).
    """
    if not ctx.file(CAPTION_WORDS_FILE).exists():
        return {}
    try:
        raw = ctx.read_json(CAPTION_WORDS_FILE)
    except (OSError, ValueError) as e:
        ctx.log.warn("caption_words_skipped", str(e)[:200], file=CAPTION_WORDS_FILE)
        return {}
    if not isinstance(raw, dict):
        ctx.log.warn("caption_words_skipped", "not an object", file=CAPTION_WORDS_FILE)
        return {}
    return {
        str(k): v for k, v in raw.items() if isinstance(v, list) and all(isinstance(x, str) for x in v)
    }


class SelectStage:
    """Pick and judge the clips: `clip_plan.json` lists kept clips (k in score order) and dropped ones.

    The model sees transcript windows and the analysis and proposes candidates with a layout each. Candidates
    are processed in score order; `clip_judge` checks each one before it can enter the plan, failures stay in
    the file with their reasons, until enough clips pass (`ClipParams.target`, and a few spares that replace a
    clip that fails later); NS-E407 when none do. Answers are cached in `clip_candidates.json`, so re-running
    with new options does not repeat the window calls and a stage that stopped goes on where it was. One bad
    answer costs its window or its moment (`Patience`).
    """

    name: str = "clip_select"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("transcript.json", "analysis.json", "clip_params.json")
    outputs: tuple[str, ...] = ("clip_plan.json",)

    def run(self, ctx: JobContext) -> None:
        """Window, ask, merge, snap, filter, then judge in score order."""
        tr, p, an = _transcript(ctx), _params(ctx), _analysis(ctx)
        cache: dict[str, Any] = (
            json.loads(ctx.file("clip_candidates.json").read_text(encoding="utf-8"))
            if ctx.file("clip_candidates.json").exists()
            else {}
        )
        patience = Patience(cache)
        lost: list[dict[str, Any]] = []

        def save() -> None:
            ctx.write_json("clip_candidates.json", cache)

        def about_window(ws: float, we: float) -> dict[str, Any]:
            return {
                "segments": select.window_segments(tr, ws, we),
                "window_start_s": round(ws, 1),
                "window_end_s": round(we, 1),
                "clip_min_s": p.min_s,
                "clip_max_s": p.max_s,
                "max_candidates": MAX_WINDOW_CLIPS,
                "video_kind": prompt_video_kind(p, an),
                "analysis": analyze.prompt_view(an, ws, we),
            }

        def window_key(ws: float, we: float) -> str:
            return question_key(ctx, "clip_select", **about_window(ws, we))

        def ask(ws: float, we: float, *, split: bool = True) -> dict[str, Any]:
            try:
                raw = call_json(
                    ctx, "clip_select", max_tokens=CLIP_SELECT_MAX_TOKENS, **about_window(ws, we)
                )
            except NsError as e:
                window = [round(ws, 1), round(we, 1)]
                if e.code == "NS-E302" and split and we - ws > SPLIT_MIN_S:
                    halves = split_window(ws, we)
                    ctx.log.warn(
                        "clip_window_split", "the answer for a window was cut: asking its two halves",
                        job_id=ctx.job_id, window=window, halves=halves, detail=e.detail[:200],
                    )  # fmt: skip
                    answers = [ask(*h, split=False) for h in halves]
                    return {"clips": [c for a in answers for c in select.extract_items(a)],
                            select.LOST: any(a.get(select.LOST) for a in answers)}
                why = patience.lose(f"window {ws:.1f}-{we:.1f}", e)
                lost.append({"start_s": window[0], "end_s": window[1], "why": why})
                ctx.log.warn("clip_window_lost", why, job_id=ctx.job_id, window=window)
                return {"clips": [], select.LOST: True}
            patience.answered()
            return raw

        def judge(c: select.Cand) -> tuple[bool, list[str], float | None]:
            words = select.words_in(tr.words, c.start, c.end)
            first, last = edge_sentences(words)
            about: dict[str, Any] = {
                "clip": {
                    "k": 1,  # the shipped prompt names no number; an owner's own copy may
                    "title": c.title,
                    "start_s": round(c.start, 1),
                    "end_s": round(c.end, 1),
                    "duration_s": round(c.duration, 1),
                },
                "clip_min_s": p.min_s,
                "clip_max_s": p.max_s,
                "words_per_s": round(len(words) / max(c.duration, 1e-6), 2),
                "snapped": c.snapped,
                "first_sentence": first,
                "last_sentence": last,
                "clip_text": " ".join(w.w for w in words),  # a clip is at most 179 s: never cut
            }
            key = question_key(ctx, "clip_judge", **about)
            if key not in cache:
                try:
                    cache[key] = call_json(ctx, "clip_judge", **about)
                except NsError as e:
                    return False, [patience.lose(key, e)], None
                patience.answered()
                save()
            raw = cache[key]
            score = raw.get("score")
            return (bool(raw.get("ok")), [str(r) for r in raw.get("reasons", [])],
                    float(score) if isinstance(score, int | float) else None)

        spares = select.spares_for(p.target(tr.duration_s))
        try:
            items = select.select_plan(
                tr, p, ask, cache, judge, spares=spares, key=window_key,
                window_s=window_seconds(tr, ctx.runtime.llama.flags.ctx),
            )
        finally:
            save()
        ctx.write_json("clip_plan.json", [c.model_dump(mode="json") for c in items])
        ctx.write_json(report.SELECTION, {"lost_windows": lost})
        report.write_report(ctx, cut=False)
        if patience.last is not None and not any(i.status == "kept" for i in items):
            raise patience.last  # nothing was kept, and the model failed: that is the cause, not the video
        select.ensure_some_kept(items)


# ---------- C5 layout per clip ----------
def template_of(lay: ClipLayout, k: int) -> str:
    """Template used for clip `k` (falls back to the job-level template)."""
    return lay.per_clip.get(str(k), lay.template)


def _warn_broken_formats(ctx: JobContext, plan: Collection[ClipItem], lay: ClipLayout) -> None:
    """Log when the owner's copy of a clip layout in use does not load (the shipped one is used)."""
    names = {template_of(lay, c.k) for c in plan} | {c.template for c in lay.crops if c.template}
    used = {layout.format_id_for(name) for name in names}
    warn_broken_overrides(used, paths=ctx.paths, log=ctx.log)


_FALLBACK_ORDER = (
    "talking_head", "podcast_single", "whole_frame", "podcast_stacked", "gaming_facecam", "screen_plus_cam",
)


def apply_formats_allowed(
    template: str, allowed: list[str] | None, facecam: Any, n_faces: int, *, explicit: bool, channel: str
) -> tuple[str, str | None]:
    """`template`, or a layout the channel's `formats_allowed` permits, plus a note when it was replaced.

    The replacement is the section 19.4 auto choice when allowed, else the first applicable layout of
    `_FALLBACK_ORDER`. A layout the owner asked for explicitly is never swapped: NS-E320 says which formats
    are allowed. NS-E320 also when no allowed layout fits the video.
    """
    if allowed is None or layout.format_id_for(template) in allowed:
        return template, None
    if explicit:
        ensure_allowed(layout.format_id_for(template), allowed, channel=channel)
    auto = detect.decide_template("auto", facecam, n_faces)[0]
    for cand in (auto, *_FALLBACK_ORDER):
        applies = detect.decide_template(cand, facecam, n_faces)[1] is None
        if applies and layout.format_id_for(cand) in allowed:
            fmt_id = layout.format_id_for(template)
            return cand, f"NS-W402: {fmt_id} is not in formats_allowed of {channel}, used {cand}"
    raise StudioError(
        "NS-E320",
        f"no clip layout in formats_allowed of {channel} fits this video (allowed: {sorted(allowed)}); "
        "add clip_center_crop to formats_allowed, it works for any picture.",
    )


class LayoutStage:
    """Frame each clip shot by shot (`framing`): the owner's layout where it applies, else the section 19.4
    rule, always inside the channel's `formats_allowed`."""

    name: str = "clip_layout"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("analysis.json", "clip_plan.json", "clip_params.json")
    outputs: tuple[str, ...] = ("clip_layout.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `clip_layout.json`; `notes` says per clip where a layout did not apply (NS-W402)."""
        an, plan, p = _analysis(ctx), _cut_order(ctx), _params(ctx)
        allowed = formats_allowed(ctx.channel)
        slug = ctx.channel.slug
        if p.template != "auto":
            detect.decide_template(p.template, None, 0)  # an unknown name is refused here (NS-E320)
            ensure_allowed(layout.format_id_for(p.template), allowed, channel=slug)

        def allow(wanted: str, people: int) -> tuple[str, str | None] | None:
            try:
                return apply_formats_allowed(
                    wanted, allowed, an.facecam, people, explicit=False, channel=slug
                )
            except StudioError:
                return None

        per_clip: dict[str, str] = {}
        notes: dict[str, str] = {}
        crops: list[Crop] = []
        faces: list[FaceFrame] = []
        for clip in plan:
            got = framing.frame_clip(an, clip.start_s, clip.end_s, p.template, allow)
            if got is None:  # say which formats are allowed, as for a layout the owner asked for
                apply_formats_allowed("whole_frame", allowed, None, 0, explicit=False, channel=slug)
                raise StudioError("NS-E320", f"no allowed clip layout of {slug} fits clip {clip.k}")
            crops += got.crops
            faces += got.faces
            per_clip[str(clip.k)] = got.template
            if got.notes:
                notes[str(clip.k)] = note = "; ".join(got.notes)
                if "NS-W402" in note:
                    ctx.log.warn("template_fallback", note, code="NS-W402", job_id=ctx.job_id, k=clip.k)
        used = list(per_clip.values())
        main = max(set(used), key=used.count)
        out = ClipLayout(
            template=main,
            facecam=an.facecam,
            faces=sorted(faces, key=lambda f: f.t),
            crops=crops,
            note="; ".join(notes.values()) or None,
            per_clip=per_clip,
            notes=notes,
        )
        ctx.write_json("clip_layout.json", out.model_dump(mode="json"))
        info = _source(ctx)
        source.set_source_status(ctx.db, info["source_id"], "laid_out", main)


# ---------- C6 captions ----------
def place_captions(ass: str, y_pct: float, canvas_h: int = CANVAS_H) -> str:
    """Move the bottom-centre caption so its text is centred on `y_pct` of the canvas height."""
    lines = ass.split("\n")
    for i, ln in enumerate(lines):
        if ln.startswith("Style: Default,"):
            fields = ln.split(",")
            try:
                size = float(fields[2])
            except (ValueError, IndexError):
                return ass
            fields[-2] = str(max(20, round(canvas_h * (1 - y_pct / 100.0) - 0.6 * size)))
            lines[i] = ",".join(fields)
            break
    return "\n".join(lines)


def _crop_at(crops: list[Crop], t: float) -> Crop:
    for c in crops:
        if c.t_start - 1e-6 <= t < c.t_end:
            return c
    return crops[0]


def _clip_crops(lay: ClipLayout, clip: ClipItem) -> list[Crop]:
    """The crops of one clip, each with the layout of its shot filled in."""
    main = template_of(lay, clip.k)
    own = [c for c in lay.crops if c.t_end > clip.start_s and c.t_start < clip.end_s] or lay.crops[:1]
    return [c if c.template else c.model_copy(update={"template": main}) for c in own]


def _avoid(lay: ClipLayout, crops: list[Crop]) -> list[media_captions.Box]:
    """What the captions keep off: the face cam and the faces of every shot of the clip, since the caption
    stays in one place for the whole clip."""
    templates = layout.load_templates()
    out: list[media_captions.Box] = []
    for shot in render.shots_of(crops):
        a, b = shot[0].t_start, shot[-1].t_end
        here = lay.model_copy(update={"faces": [f for f in lay.faces if a <= f.t < b]})
        boxes = layout.avoid_boxes(templates[str(shot[0].template)], shot[0], here, a, b)
        out += [box for box in boxes if box not in out]
    return out


def sentence_indices(words: list[Word]) -> list[int]:
    """Sentence number of every word (sentences as `select.sentence_spans` cuts them)."""
    return select.sentence_indices(words)


def _backdrop_luma(
    ctx: JobContext, crops: list[Crop], clip: ClipItem, band: media_captions.Box, info: dict[str, Any]
) -> list[float]:
    """Luma behind the caption band at three moments of the clip, read from the source video (best effort)."""
    templates = layout.load_templates()
    size = int(info["width"]), int(info["height"])
    where: dict[media_captions.Box, list[float]] = {}
    for t in media_render.sample_times(clip.end_s - clip.start_s):
        crop = _crop_at(crops, clip.start_s + t)
        for box in layout.band_in_source(templates[str(crop.template)], crop, band, *size):
            where.setdefault(box, []).append(clip.start_s + t)
    out: list[float] = []
    try:
        for box, times in where.items():
            out += media_captions.sample_luma(Path(info["path"]), box, times)
    except (NsError, OSError) as e:
        ctx.log.warn("caption_contrast_skipped", str(e)[:200], k=clip.k)
        return []
    return out


def _picked_caption_style(ctx: JobContext) -> str | None:
    """`caption_style` of `clip_params.json`, or None when the job has no params file."""
    if not (ctx.job_dir / ClipParams.FILE).exists():
        return None
    return ClipParams.load(ctx.job_dir).caption_style


class CaptionsStage:
    """ASS captions per clip from the transcript words (2-4 words on screen, active-word highlight).

    Smart placement (spec 17.2): captions keep out of the YouTube UI zones and off the facecam and detected
    faces, sit on the template's anchor, colour speakers differently, accent the plan's key words, mask
    profanity when the channel asks for it and switch to the boxed variant on a low-contrast backdrop.
    """

    name: str = "clip_captions"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("transcript.json", "clip_plan.json", "clip_layout.json")
    # Absent in a job made before the cleaned words existed: a missing file adds nothing to the hash, so
    # resuming an older job does not run this stage again (and render nothing again).
    optional_inputs: tuple[str, ...] = (CAPTION_WORDS_FILE,)
    outputs: tuple[str, ...] = ("captions/report.json",)

    def run(self, ctx: JobContext) -> None:
        """Build `captions/c<k>.ass` with C6's builder, anchored per template."""
        caps, tmod = media_captions, media_transcribe
        tr, plan, lay = _transcript(ctx), _cut_order(ctx), _layout(ctx)
        templates = layout.load_templates()
        _warn_broken_formats(ctx, plan, lay)
        info = _source(ctx)
        mask = mask_profanity_setting(ctx.channel)
        picked = _picked_caption_style(ctx)  # the owner's choice on Create wins
        drop_fillers = ctx.channel.captions.remove_fillers
        cleaned_words = load_caption_words(ctx)
        seg_speaker = {s.i: s.speaker for s in tr.segments}
        ctx.subdir("captions")
        report: dict[str, Any] = {}
        for clip in plan:
            dur = clip.end_s - clip.start_s
            src_words = select.words_in(tr.words, clip.start_s, clip.end_s)
            shown = cleaned_words.get(str(clip.k))
            if shown is not None and len(shown) != len(src_words):
                shown = None  # written for another span of this clip: keep the recogniser's spelling
            # one list of kept words: the caption words and their speakers both come from it, so they line up
            # when the channel leaves hesitations out (n is the index among the spoken words, as `shown` is)
            kept = [
                (n, w, si)
                for n, (w, si) in enumerate(zip(src_words, sentence_indices(src_words), strict=True))
                if not (drop_fillers and select.is_filler_word(w.w))
            ]
            words = [
                tmod.Word(
                    shown[n] if shown else w.w,
                    max(0.0, w.start - clip.start_s),
                    min(dur, max(0.0, w.end - clip.start_s)),
                    si,
                )
                for n, w, si in kept
            ]
            style = picked or (
                clip.caption_style
                if clip.caption_style in ctx.channel.pools.caption_styles
                else ctx.combo.caption_style
            )
            crops, main = _clip_crops(lay, clip), template_of(lay, clip.k)
            first = next((c for c in crops if c.template == main), crops[0])
            y_pct = layout.caption_y_pct(templates[str(first.template)], first)
            avoid = _avoid(lay, crops)
            speakers, breaks = speaker_plan(words, [seg_speaker.get(w.seg) for _, w, _ in kept], style)
            opts = AssOptions(
                variant="vertical", safe_zones=safe_zones_for("vertical"), avoid_regions=tuple(avoid),
                emphasis=emphasis_from_list(clip.emphasis), speakers=speakers, speaker_breaks=tuple(breaks),
                mask_profanity=mask, anchor_y_pct=y_pct,
            )
            band = caps.caption_band(
                style, "vertical", avoid_regions=avoid or None, safe_zones=opts.safe_zones, anchor_y_pct=y_pct
            )
            luma = _backdrop_luma(ctx, crops, clip, band, info)
            ass = opts.build(words, style, backdrop_luma=luma)
            ctx.file(f"captions/c{clip.k}.ass").write_text(ass, encoding="utf-8")
            report[f"c{clip.k}"] = {
                "ass": f"captions/c{clip.k}.ass",
                "words": len(words),
                "style": style,
                "first_caption_s": caps.first_event_start(ass),
                "drift_ms": 0.0,  # captions keep the ASR word timings
                "avoid_regions": len(avoid),
                "speakers": len(set(speakers.values())),
                "backdrop_luma": luma,
                "boxed": bool(luma) and caps.ensure_contrast(caps.caption_style(style), luma).box,
            }
            if shown is not None:
                # only then: a job without cleaned words writes the same report bytes as before, so
                # the render stage (which hashes this file) does not run again on a resumed older job
                report[f"c{clip.k}"]["cleaned"] = True
        ctx.write_json("captions/report.json", report)


# ---------- C7 render ----------
class RenderStage:
    """Cut, render and check each clip with its template graph: `clips/c<k>.mp4`, best first, until as many
    are good as the plan keeps. A clip that cannot be made or fails its check is left out
    (`render/dropped.json`, `qc/dropped.json`) and the next spare takes its place. A finished clip is kept
    when the stage runs again."""

    name: str = "clip_render"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("clip_plan.json", "clip_layout.json", "captions/report.json", "source.json")
    optional_inputs: tuple[str, ...] = ("seo_clips.json",)
    outputs: tuple[str, ...] = ("render/report.json",)

    def run(self, ctx: JobContext) -> None:
        """Render the clips and write `render/report.json`; the last error when not one could be made."""
        info, order, lay = _source(ctx), _cut_order(ctx), _layout(ctx)
        need = sum(1 for c in order if c.status == "kept")
        templates = layout.load_templates()
        _warn_broken_formats(ctx, order, lay)
        ctx.subdir("clips")
        captions: dict[str, Any] = ctx.read_json("captions/report.json")
        no_title = _without_title(ctx)
        progress = ItemProgress(ctx, "render/progress.json")
        made: dict[str, Any] = {}
        unmade: dict[str, str] = {}
        unfit: dict[str, str] = {}
        last: NsError | None = None
        for clip in order:
            if len(made) - len(unfit) >= need:
                break
            item = f"c{clip.k}"
            if item in no_title:
                unmade[item] = no_title[item]
                continue
            out, ass = ctx.file(f"clips/{item}.mp4"), ctx.file(f"captions/{item}.ass")
            spec = render.RenderSpec(
                video=Path(info["path"]),
                out=out,
                start=clip.start_s,
                end=clip.end_s,
                template=templates[template_of(lay, clip.k)],
                crops=[c for c in lay.crops if c.t_end > clip.start_s and c.t_start < clip.end_s],
                src_w=int(info["width"]),
                src_h=int(info["height"]),
                ass=ass,
                encoder=ctx.runtime.video.encoder,
                preset=ctx.runtime.video.preset,
            )
            key = key_of(info.get("sha256"), spec.start, spec.end, spec.template.model_dump(),
                         [c.model_dump() for c in spec.crops], ass, spec.encoder, spec.preset)  # fmt: skip
            done = progress.get(item, key)
            if done is None:
                try:
                    _, loudness = render.render_clip_report(spec, ctx.log)
                    seconds = round(ffmpeg.duration_s(out), 3)
                    qc = _check_clip(ctx, item, out, captions.get(item, {}))
                except NsError as e:
                    if e.code == "NS-E104" or passes(e):  # a full drive stops every clip, not this one
                        raise
                    last = e
                    unmade[item] = f"could not be made ({e.code}: {e.detail[:200]})"
                    ctx.log.warn("clip_skipped", job_id=ctx.job_id, k=clip.k, code=e.code,
                                 detail=e.detail[:200])  # fmt: skip
                    continue
                entry = {"path": str(out), "duration_s": seconds, "template": template_of(lay, clip.k),
                         "loudness": loudness, "qc": qc}  # fmt: skip
                progress.put(item, key, [out], entry=entry)
            else:
                entry = done["entry"]
            made[item] = entry
            if not entry["qc"]["passed"]:
                unfit[item] = str(entry["qc"]["reason"])
        write_dropped(ctx, RENDER_DROPPED, unmade)
        write_dropped(ctx, QC_DROPPED, unfit)
        ctx.write_json("render/report.json", made)
        report.write_report(ctx)
        if not made:
            raise last or NsError("NS-E404", "; ".join(f"{i}: {why}" for i, why in unmade.items()))


def _without_title(ctx: JobContext) -> dict[str, str]:
    """The clips whose title and tags could not be written, and why (they cannot be published)."""
    if not ctx.file("seo_clips.json").exists():
        return {}
    return {f"c{s['k']}": f"metadata check failed ({s['skipped']})"
            for s in ctx.read_json("seo_clips.json") if "skipped" in s}  # fmt: skip


def _check_clip(ctx: JobContext, item: str, video: Path, cap: dict[str, Any]) -> dict[str, Any]:
    """The spec 7.7 Short checks (C6) of one clip: writes `qc/c<k>.json`; whether it passed, and why not."""
    result = media_qc.run_qc(
        item, video, "short", bucket_s=None, drift_ms=cap.get("drift_ms"),
        first_caption_s=cap.get("first_caption_s"),
    )
    ctx.write_json(f"qc/{item}.json", result.model_dump(mode="json"))
    return {"passed": result.passed, "reason": result.reason}


# ---------- C8 seo ----------
class SeoStage:
    """Clip titles, descriptions and tags (`seo_clips.json`) with metadata-only policy checks, and the cleaned
    caption words of each clip (`CAPTION_WORDS_FILE`, beside the plan, which has no field for them)."""

    name: str = "clip_seo"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("clip_plan.json", "transcript.json", "source.json")
    # The caption words are not listed: a job made before them has no such file, and a listed output that is
    # missing would run this stage again. Without it the captions show the recogniser's words.
    outputs: tuple[str, ...] = ("seo_clips.json", "policy_text.json")

    def run(self, ctx: JobContext) -> None:
        """Generate, normalise and check the metadata of every clip (NS-E602/E603/E606 on failure)."""
        tr, plan, info = _transcript(ctx), _cut_order(ctx), _source(ctx)
        sheets: list[dict[str, Any]] = []
        merged: dict[str, list[tuple[bool, str]]] = {}
        last_error: NsError | None = None
        progress = ItemProgress(ctx, "seo_progress.json")
        patience = Patience(progress.items)
        model = Path(ctx.runtime.llama.model_path).name
        cleaned: dict[str, list[str]] = {}
        for clip in plan:
            words = select.words_in(tr.words, clip.start_s, clip.end_s)
            excerpt = " ".join(w.w for w in words)
            item = f"c{clip.k}"
            key = key_of(load_prompt("clip_seo").version, model, clip.model_dump(exclude={"status"}), excerpt,
                         info["title"], ctx.channel.creator_note, ctx.channel.seed_keywords)  # fmt: skip
            done = progress.get(item, key)
            try:
                if done is not None:
                    sheet = seo.ClipSheet(Seo.model_validate(done["seo"]),
                                          PolicyResult.model_validate(done["policy"]), done["caption_text"])
                else:
                    sheet = seo.generate_seo(
                        ctx, clip, excerpt=excerpt, source_title=str(info["title"]),
                        creator_note=ctx.channel.creator_note,
                    )
                    patience.answered()
                    progress.put(item, key, seo=sheet.seo.model_dump(mode="json"),
                                 policy=sheet.policy.model_dump(mode="json"), caption_text=sheet.caption_text)
            except NsError as e:  # one clip's metadata must not cost the owner the others
                if e.code in ("NS-E301", "NS-E302"):  # but an engine that is down stops the stage
                    try:
                        patience.lose(key, e)
                    finally:
                        ctx.write_json(progress.name, progress.items)
                last_error = e
                detail = str(e.detail)[:200]
                ctx.log.warn("clip_skipped", job_id=ctx.job_id, k=clip.k, code=e.code, detail=detail)
                sheets.append({"k": clip.k, "skipped": f"{e.code}: {e.detail}"})
                continue
            sheets.append({"k": clip.k, **sheet.seo.model_dump(mode="json")})
            shown = select.align_caption_text(words, sheet.caption_text)
            if shown is not None:
                cleaned[str(clip.k)] = shown
            for name, chk in sheet.policy.checks.items():
                detail = f"c{clip.k}: {chk.detail}" if chk.detail else ""
                merged.setdefault(name, []).append((chk.passed, detail))
        if last_error is not None and all("skipped" in s for s in sheets):
            raise last_error  # every clip failed its checks: nothing to publish
        checks = {
            name: PolicyCheck(passed=all(ok for ok, _ in rows), detail="; ".join(d for _, d in rows if d))
            for name, rows in merged.items()
        }
        policy_all = PolicyResult(
            stage="text",
            passed=all(c.passed for c in checks.values()),
            checks=checks,
            advice=PolicyAdvice(ai_disclosure="no", made_for_kids=ctx.channel.made_for_kids),
        )
        ctx.write_json(CAPTION_WORDS_FILE, cleaned)
        ctx.write_json("seo_clips.json", sheets)
        ctx.write_json("policy_text.json", policy_all.model_dump(mode="json"))


# ---------- C9 qc + outbox ----------
class QcStage:
    """The spec 7.7 Short checks (C6) of every clip that was cut, in one report; NS-E404 when not one passed.

    The render stage checks each clip as it makes it (so a spare can take the place of one that fails); a clip
    of a job rendered before that is checked here."""

    name: str = "clip_qc"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("render/report.json", "captions/report.json")
    outputs: tuple[str, ...] = ("qc/report.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `qc/report.json` (and `qc/c<k>.json`) before raising on failures."""
        rendered: dict[str, Any] = ctx.read_json("render/report.json")
        captions: dict[str, Any] = ctx.read_json("captions/report.json")
        summary: dict[str, Any] = {
            item: r.get("qc") or _check_clip(ctx, item, Path(r["path"]), captions.get(item, {}))
            for item, r in rendered.items()
        }
        failed = {item: str(c["reason"]) for item, c in summary.items() if not c["passed"]}
        ctx.write_json("qc/report.json", summary)
        write_dropped(ctx, QC_DROPPED, failed)
        for item, why in failed.items():  # the owner sees why the others did not
            ctx.log.warn("clip_skipped", job_id=ctx.job_id, code="NS-E404", detail=f"{item}: {why}"[:200])
        if len(failed) == len(rendered):
            report.write_report(ctx)
            raise NsError("NS-E404", "; ".join(f"{i}: {why}" for i, why in dropped_items(ctx).items()))


def write_clip_sidecars(
    json_path: Path, txt_path: Path, meta: ClipMetadata, video_name: str, notes: Notes | None = None
) -> None:
    """The clip's metadata (`.json`) and upload sheet (`.txt`), each swapped in whole.

    The nightly scheduler (`ns_studio.daily`), `retime_sheet` and a person with the Outbox open read them
    while a re-run rewrites them."""
    write_text_atomic(json_path, meta.model_dump_json(indent=2) + "\n", newline=None)
    write_text_atomic(txt_path, clip_sheet_text(meta, video_name, notes=notes), newline=None)


def fitted_clip_sheet(meta: ClipMetadata, duration_s: float) -> tuple[ClipMetadata, Notes]:
    """A clip's sheet fitted to YouTube's rules (`youtube_rules.fit`, the story outbox's rules) and the
    notes that tell the owner what was changed; the altered-content answer of a clip with its reason."""
    f = youtube_rules.fit(
        title=meta.title, description=meta.description, tags=meta.tags, hashtags=meta.hashtags,
        fallback_title=Path(meta.source_video).stem or f"Clip {meta.k}", short_seconds=duration_s,
    )
    told = youtube_rules.disclosure(meta.ai_disclosure, None, kind="clip")
    data = {**meta.model_dump(), "title": f.title, "description": f.description, "tags": f.tags,
            "hashtags": f.hashtags, "ai_disclosure": told.stored}
    return ClipMetadata.model_validate(data), youtube_rules.notes_for(told, f.warnings, f.changes)


def clip_sheet_text(meta: ClipMetadata, video_name: str, *, notes: Notes | None = None) -> str:
    """Plain-text upload sheet of a clip (the notes first, as on a story's sheet)."""
    yes_no = {True: "Yes", False: "No"}
    notes = notes or Notes()
    return (
        "\n".join(
            [
                *notes.head_lines(),
                f"FILE: {video_name}",
                f"TITLE: {meta.title}",
                "",
                "DESCRIPTION:",
                meta.description.rstrip(),
                "",
                " ".join(meta.hashtags),
                "",
                "TAGS: " + ", ".join(meta.tags),
                "",
                media_outbox.publish_line(meta.publish_after),
                "",
                "SETTINGS:",
                *youtube_rules.disclosure_lines(meta.ai_disclosure, notes),
                f"  Made for kids: {yes_no[meta.made_for_kids]}",
                f"  Age restriction suggested: {yes_no[meta.age_restrict_suggested]}",
                f"  Source video: {meta.source_video} (template {meta.template})",
            ]
        )
        + "\n"
    )


_RESERVED_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)


def _local_safe_slug(text: str, max_len: int = 80) -> str:
    """Windows-safe file or folder name: no reserved characters or device names, at most 80 chars."""
    s = _RESERVED_CHARS.sub(" ", text)
    s = re.sub(r"\s+", " ", s).strip(" .")
    if s.lower() in _RESERVED_NAMES:
        s = f"{s}_"
    return s[:max_len].rstrip(" .")


def safe_slug(text: str, max_len: int = 80) -> str:
    """C6's `safe_slug` when `ns_studio.media.outbox` has one, else the local equivalent (spec 15.2a)."""
    fn = getattr(media_outbox, "safe_slug", None)
    out = str(fn(text)) if callable(fn) else _local_safe_slug(text, max_len)
    return out[:max_len].rstrip(" .")


def clip_folder(ctx: JobContext, source_id: str, original_name: str) -> Path:
    """`outbox/<channel>/clips/<source-video-name-slug>`; a different source with the same name gets `-2`."""
    base = ctx.paths.outbox / ctx.channel.slug / "clips"
    stem = safe_slug(Path(original_name).stem) or source_id
    cand, n = base / stem, 2
    while ctx.db.one(
        "SELECT 1 FROM outputs WHERE source_id != ? AND path LIKE ? LIMIT 1",
        (source_id, f"{cand}{os.sep}%"),
    ):
        cand = base / f"{stem}-{n}"
        n += 1
    return cand


def clip_file_stem(k: int, title: str) -> str:
    """`clip-01 <clip title>`: numbered in production order, at most 80 characters."""
    prefix = f"clip-{k:02d}"
    return f"{prefix} {safe_slug(title, 80 - len(prefix) - 1)}".strip()


class OutboxStage:
    """Copy clips to `outbox/<channel>/clips/<source name>/clip-01 <title>.{mp4,json,txt}` (spec 15.2a)."""

    name: str = "clip_outbox"
    tenant: Tenant = None
    inputs: tuple[str, ...] = ("qc/report.json", "seo_clips.json", "clip_plan.json")
    outputs: tuple[str, ...] = ("outbox/manifest.json",)

    def run(self, ctx: JobContext) -> None:
        """Publish every clip; `outputs.kind` is "clip" and `outputs.source_id` references the source."""
        ob = media_outbox
        info, lay = _source(ctx), _layout(ctx)
        rendered: dict[str, Any] = ctx.read_json("render/report.json")
        seos = {int(s["k"]): s for s in ctx.read_json("seo_clips.json") if "skipped" not in s}
        qc_report: dict[str, Any] = ctx.read_json("qc/report.json")
        skipped: dict[str, str] = {}
        advice = ctx.read_json("policy_text.json")["advice"]
        dest_dir = clip_folder(ctx, str(info["source_id"]), str(info["original_name"]))
        manifest: dict[str, Any] = {}
        now = datetime.now(UTC).isoformat()
        for item, rinfo in rendered.items():
            k = int(item[1:])
            if k not in seos or not qc_report.get(item, {}).get("passed", False):
                reason = qc_report.get(item, {}).get("reason")
                skipped[item] = str(reason) if k in seos else "metadata check failed"
                continue
            s = seos[k]
            meta = ClipMetadata(
                channel=ctx.channel.slug,
                job_id=ctx.job_id,
                k=k,
                title=s["title"],
                description=s["description"],
                tags=s["tags"],
                hashtags=s["hashtags"],
                publish_after=ob.publish_after(
                    ctx.channel, ctx.job_id, item, day_offset=ob.short_day_offset(ctx.channel, k)
                ),
                source_video=str(info["original_name"]),
                template=template_of(lay, k),
                ai_disclosure=advice["ai_disclosure"],
                made_for_kids=bool(advice["made_for_kids"]),
                age_restrict_suggested=bool(advice["age_restrict_suggested"]),
                combo_id=ctx.combo.combo_id,
                prompt_versions=ctx.versions(),
            )
            meta, notes = fitted_clip_sheet(meta, float(rinfo["duration_s"]))
            stem = clip_file_stem(k, meta.title)
            mp4 = ob.copy_if_changed(Path(rinfo["path"]), dest_dir / f"{stem}.mp4")
            json_path, txt_path = dest_dir / f"{stem}.json", dest_dir / f"{stem}.txt"
            write_clip_sidecars(json_path, txt_path, meta, mp4.name, notes)
            ctx.db.execute(
                "INSERT INTO outputs(output_id, job_id, channel, kind, k, title, path, duration_s, combo_id,"
                " status, source_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)"
                " ON CONFLICT(output_id) DO UPDATE SET title=excluded.title, path=excluded.path,"
                " duration_s=excluded.duration_s, source_id=excluded.source_id",
                (f"{ctx.job_id}/{item}", ctx.job_id, ctx.channel.slug, "clip", k, meta.title, str(mp4),
                 float(rinfo["duration_s"]), meta.combo_id, info["source_id"], now),
            )
            manifest[item] = {"mp4": str(mp4), "json": str(json_path), "txt": str(txt_path)}
        keep = {Path(p).name for v in manifest.values() for p in v.values()}
        for row in ctx.db.query("SELECT path FROM outputs WHERE job_id=? AND kind='clip'", (ctx.job_id,)):
            old = Path(row["path"])
            if old.name not in keep:
                for ext in (".mp4", ".json", ".txt"):
                    old.with_suffix(ext).unlink(missing_ok=True)
        ctx.db.execute(
            "DELETE FROM outputs WHERE job_id=? AND kind='clip' AND output_id NOT IN "
            f"({','.join('?' * len(manifest)) or 'NULL'})",
            (ctx.job_id, *[f"{ctx.job_id}/{i}" for i in manifest]),
        )
        ctx.write_json("outbox/manifest.json", manifest)
        skipped = {**dropped_items(ctx), **skipped}
        ctx.write_json("outbox/skipped.json", skipped)  # clips left out, with the reason
        told = report.write_report(ctx)
        if skipped:
            ctx.log.warn("clip_outbox_skipped", job_id=ctx.job_id, skipped=skipped)
        if not manifest:
            # SEO and QC each let the job through while one clip survived; together they can drop them all
            reasons = "; ".join(f"{item}: {why}" for item, why in sorted(skipped.items()))
            raise NsError("NS-E404", f"no clip passed the metadata and quality checks ({reasons})")
        write_text_atomic(dest_dir / "clip report.txt", report.report_text(told), newline=None)
        source.set_source_status(ctx.db, info["source_id"], "done")
        source.mark_used(ctx.paths, info["source_id"])
        ctx.log.info("clip_outbox_done", job_id=ctx.job_id, items=list(manifest))
        self.recheck_on_skip(ctx)
        source.release_old_sources(ctx.paths, ctx.log)

    def recheck_on_skip(self, ctx: JobContext) -> None:
        """The audio (115 MB an hour) is not needed once the clips are out; a re-run takes it from the video
        again in seconds, byte for byte the same, so it repeats nothing. Also when a resume that had nothing
        to do took it again."""
        ctx.file("audio.wav").unlink(missing_ok=True)


# ---------- registry ----------
CLIP_STAGES: list[Stage] = [
    ImportStage(),
    AudioStage(),
    AnalyzeStage(),
    TranscribeStage(),
    SelectStage(),
    SeoStage(),  # beside the selection: the story model is loaded once, and it needs no rendered clip (02-08)
    LayoutStage(),
    CaptionsStage(),
    RenderStage(),
    QcStage(),
    OutboxStage(),
]


def register_clip_stages() -> None:
    """Add the clip stages to the C7 registry and set `FORMAT_STAGES["clip"]` (idempotent)."""
    for st in CLIP_STAGES:
        register(st)
    FORMAT_STAGES["clip"] = [st.name for st in CLIP_STAGES]


register_clip_stages()


def resume_clip_job(
    paths: Paths,
    job_id: str,
    channel: Channel,
    *,
    fake: Collection[str] = (),
    runtime: Runtime | None = None,
    llm_fixtures: Path | None = None,
) -> JobContext:
    """Rebuild the context of an existing clip job (e.g. to re-run selection with new options)."""
    params = ClipParams.load(paths.job_dir(job_id))
    return create_clip_job(
        paths, channel, params, fake=fake, runtime=runtime, llm_fixtures=llm_fixtures, job_id=job_id
    )
