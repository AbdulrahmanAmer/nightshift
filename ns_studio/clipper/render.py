"""C8 Clipper: per-template FFmpeg render (spec 19.2 C7).

`build_filter_graph` is pure: it turns a template plus crops into one `-filter_complex` string. The panels
come from the template's format preset through the generic engine in `ns_studio.media.layout` (crop + scale
+ overlay, blurred fill); this module adds the speaker border and the burned `ass=` captions.
`render_clip` adds the two-pass loudnorm to -14 LUFS (behind a peak limiter when the clip is too peaky to be
lifted linearly) and runs FFmpeg through `ns_common.ffmpeg.run`.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path

from ns_common import ffmpeg
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import CANVAS_H, CANVAS_W, ClipTemplate, Crop, Format, Rect
from ns_studio.clipper import layout
from ns_studio.media import audio
from ns_studio.media.diskfull import run_ffmpeg
from ns_studio.media.layout import SourceSpec, build_regions_graph, fit_facecam_height
from ns_studio.media.render import escape_filter_path

TARGET_LUFS = -14.0
TARGET_TP = -1.5
TARGET_LRA = 11.0
FPS = 30


@dataclass(frozen=True)
class RenderSpec:
    """Everything needed to render one clip. `crops` use absolute source seconds."""

    video: Path
    out: Path
    start: float
    end: float
    template: ClipTemplate
    crops: list[Crop]
    src_w: int
    src_h: int
    ass: Path | None = None
    encoder: str = "libx264"
    preset: str = "ultrafast"

    @property
    def duration(self) -> float:
        """Clip length in seconds."""
        return self.end - self.start


# ---------- helpers ----------
def filter_path(p: Path) -> str:
    """Escape a path for use inside a single-quoted FFmpeg filter option (Windows drive colons)."""
    return escape_filter_path(p)[1:-1]  # the quoting is added by the caller; apostrophes handled once, in C6


def relative_crops(crops: list[Crop], start: float, end: float) -> list[Crop]:
    """Crops overlapping [start, end], clipped to it and shifted so the clip starts at 0."""
    out: list[Crop] = []
    for c in crops:
        a, b = max(c.t_start, start), min(c.t_end, end)
        if b - a > 1e-3:
            out.append(c.model_copy(update={"t_start": round(a - start, 3), "t_end": round(b - start, 3)}))
    if not out and crops:
        nearest = min(crops, key=lambda c: min(abs(c.t_start - start), abs(c.t_end - start)))
        out.append(nearest.model_copy(update={"t_start": 0.0, "t_end": round(end - start, 3)}))
    return out


def lerp_expr(points: list[tuple[float, float]]) -> str:
    """FFmpeg expression of `t` interpolating linearly between (t, value) points (flat outside)."""
    pts: list[tuple[float, float]] = []
    for p in sorted(points):
        if pts and abs(p[0] - pts[-1][0]) < 1e-3:
            pts[-1] = p
        else:
            pts.append(p)
    # drop interior points that lie on a flat stretch
    slim = [
        p
        for i, p in enumerate(pts)
        if i in (0, len(pts) - 1) or not (pts[i - 1][1] == p[1] == pts[i + 1][1])
    ]
    if len(slim) == 1 or all(v == slim[0][1] for _, v in slim):
        return f"{slim[0][1]:g}"
    parts = [
        (t1, f"{v0:g}" if v0 == v1 else f"{v0:g}+({v1:g}-{v0:g})*(t-{t0:.3f})/{t1 - t0:.3f}")
        for (t0, v0), (t1, v1) in zip(slim, slim[1:], strict=False)
    ]

    def choose(lo: int, hi: int) -> str:
        """The branch for parts[lo:hi], halved each time: FFmpeg refuses a hundred nested conditions, which
        a face that moves for half a minute reached."""
        if lo == hi:
            return f"{slim[-1][1]:g}" if lo == len(parts) else parts[lo][1]
        mid = (lo + hi) // 2
        return f"if(lt(t,{parts[mid][0]:.3f}),{choose(lo, mid)},{choose(mid + 1, hi)})"

    return f"if(lt(t,{slim[0][0]:.3f}),{slim[0][1]:g},{choose(0, len(parts))})"


def _crop(r_x: int, r_y: int, r_w: int, r_h: int) -> str:
    return f"crop={r_w}:{r_h}:{r_x}:{r_y}"


def _speaker_borders(crops: list[Crop], border_px: int) -> list[str]:
    """drawbox filters outlining the speaking panel (0 top, 1 bottom) in its time intervals."""
    if border_px <= 0:
        return []
    out: list[str] = []
    for idx, y in ((0, 0), (1, CANVAS_H // 2)):
        spans = [(c.t_start, c.t_end) for c in crops if c.speaking == idx]
        if not spans:
            continue
        enable = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in spans)
        out.append(
            f"drawbox=x=0:y={y}:w={CANVAS_W}:h={CANVAS_H // 2}:color=white@0.9:t={border_px}"
            f":enable='{enable}'"
        )
    return out


def _rect(r: Rect) -> tuple[int, int, int, int]:
    return r.x, r.y, r.w, r.h


def _pan(crops: list[Crop]) -> str:
    """The x position of a following crop over time. Each crop starts at its position and holds it until the
    planner's next step, so a still stretch stays still and only the glide after it moves."""
    pts: list[tuple[float, float]] = []
    for c in crops:
        x = float(c.region.x)
        pts += [(c.t_start, x), (max(c.t_start, c.t_end - layout.TRACK_STEP_S), x)]
    return lerp_expr(pts)


def region_sources(spec: RenderSpec, kind: str, crops: list[Crop], src: str) -> dict[str, SourceSpec]:
    """What each region source of a layout shows of the pad `src`, from the planned crops (shot-relative)."""
    specs = _region_sources(spec.src_w, spec.src_h, kind, crops)
    return {name: replace(s, label=src) for name, s in specs.items()}


def _region_sources(w: int, h: int, kind: str, crops: list[Crop]) -> dict[str, SourceSpec]:
    first = crops[0]
    if kind in ("gaming", "screen_cam"):
        assert first.region_b is not None
        cam = SourceSpec(w, h, crop=_rect(first.region_b))
        if kind == "gaming":
            return {"facecam": cam, "full": SourceSpec(w, h, crop=_rect(first.region))}
        return {"facecam": cam, "screen": SourceSpec(w, h, fit="contain"), "full": SourceSpec(w, h)}
    if kind == "stacked":
        assert first.region_b is not None
        return {"face:0": SourceSpec(w, h, crop=_rect(first.region)),
                "face:1": SourceSpec(w, h, crop=_rect(first.region_b)), "full": SourceSpec(w, h)}
    if kind == "tracked":
        window = SourceSpec(w, h, crop=_rect(first.region), x_expr=_pan(crops))
        return {"face:0": window, "full": window}
    return {"full": SourceSpec(w, h, crop=_rect(first.region))}  # center: the blurred fill ignores the crop


def clip_format(tpl: ClipTemplate, first: Crop) -> Format:
    """The template's format preset with the facecam panel sized to the camera's aspect (spec 19.3), or the
    centre panel to the whole frame."""
    fmt = layout.format_for(tpl.name)
    if tpl.layout == "whole":
        panel = layout.canvas_panels(tpl, first)["fg"]
        regions = [r.model_copy(update={"x": panel.x, "y": panel.y, "w": panel.w, "h": panel.h})
                   if r.name == "fg" else r for r in fmt.layout.regions]  # fmt: skip
        return fmt.model_copy(update={"layout": fmt.layout.model_copy(update={"regions": regions})})
    if first.region_b is not None and any(r.source == "facecam" for r in fmt.layout.regions):
        fmt = fit_facecam_height(fmt, first.region_b.w, first.region_b.h)
    return fmt


# ---------- graph ----------
def shots_of(crops: list[Crop]) -> list[list[Crop]]:
    """The crops of each shot; a shot starts at a crop marked `cut`."""
    out: list[list[Crop]] = []
    for c in crops:
        if c.cut or not out:
            out.append([])
        out[-1].append(c)
    return out


def _shot_graph(
    spec: RenderSpec, crops: list[Crop], src: str, out: str, *, end: list[str], prefix: str = ""
) -> list[str]:
    """The fragments that draw one shot from the pad `src` (its own clock) to the pad `out`, through the
    filters `end`."""
    tpl = layout.load_templates()[crops[0].template] if crops[0].template else spec.template
    t0 = crops[0].t_start
    own = [c.model_copy(update={"t_start": max(0.0, c.t_start - t0), "t_end": c.t_end - t0}) for c in crops]
    parts = build_regions_graph(
        clip_format(tpl, own[0]), region_sources(spec, tpl.layout, own, src), out_label=f"{prefix}v0",
        duration_s=own[-1].t_end, prefix=prefix,
    )
    borders = _speaker_borders(own, tpl.speaker_border_px) if tpl.layout == "stacked" else []
    parts.append(f"[{prefix}v0]" + ",".join([*borders, *end]) + f"[{out}]")
    return parts


def build_filter_graph(spec: RenderSpec) -> str:
    """The video part of `-filter_complex`; its output pad is `[vout]`.

    The regions come from the format preset of each shot's layout and are drawn by the generic engine
    (`ns_studio.media.layout`); this function only supplies the sources, the speaker border and the captions.
    A clip with several shots is drawn shot by shot and put back together, so the framing jumps on the same
    frame as the picture.
    """
    crops = relative_crops(spec.crops, spec.start, spec.end)
    if not crops:
        raise NsError("NS-E401", "no crops for the clip")
    parts: list[str] = [f"[0:v]setpts=PTS-STARTPTS,fps={FPS},setsar=1[src]"]
    captions = [f"ass='{filter_path(spec.ass)}'"] if spec.ass is not None else []
    shots = shots_of(crops)
    n = len(shots)
    if n == 1:
        return ";".join(parts + _shot_graph(spec, crops, "src", "vout", end=["format=yuv420p", *captions]))
    firsts = [round(s[0].t_start * FPS) for s in shots]
    parts.append(f"[src]split={n}" + "".join(f"[in{i}]" for i in range(n)))
    for i, shot in enumerate(shots):
        last = f":end_frame={firsts[i + 1]}" if i + 1 < n else ""
        parts.append(f"[in{i}]trim=start_frame={firsts[i]}{last},setpts=PTS-STARTPTS[s{i}src]")
        end = ["setsar=1", "format=yuv420p"]  # concat wants the same pixel shape from every shot
        parts += _shot_graph(spec, shot, f"s{i}src", f"shot{i}", end=end, prefix=f"s{i}")
    joined = ",".join([f"concat=n={n}:v=1:a=0", *captions])
    parts.append("".join(f"[shot{i}]" for i in range(n)) + f"{joined}[vout]")
    return ";".join(parts)


# ---------- audio ----------
_JSON_BLOCK = re.compile(r"\{[^{}]*\}", re.S)


def parse_loudnorm(stderr: str) -> dict[str, float] | None:
    """The measured values of a loudnorm pass-1 report; None when unmeasurable (silence)."""
    blocks = _JSON_BLOCK.findall(stderr)
    if not blocks:
        return None
    try:
        raw = json.loads(blocks[-1])
        keys = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
        vals = {k: float(raw[k]) for k in keys}
    except (ValueError, KeyError):
        return None
    return vals if all(math.isfinite(v) for v in vals.values()) else None


def linear_possible(input_i: float, input_tp: float) -> bool:
    """Whether a plain gain to `TARGET_LUFS` keeps the true peak at or under `TARGET_TP` (see `audio`)."""
    return audio.linear_possible(input_i, input_tp, i=TARGET_LUFS, tp=TARGET_TP)


def measure_loudness(spec: RenderSpec, log: NsLogger | None = None, pre: str = "") -> dict[str, float] | None:
    """Loudnorm pass 1 over the clip's audio, after the optional `pre` filter (what pass 2 will see)."""
    chain = f"{pre}," if pre else ""
    proc = ffmpeg.run(
        [
            "-ss", f"{spec.start:.3f}", "-t", f"{spec.duration:.3f}", "-i", str(spec.video), "-vn",
            "-af", f"{chain}loudnorm=I={TARGET_LUFS:g}:TP={TARGET_TP:g}:LRA={TARGET_LRA:g}:print_format=json",
            "-f", "null", "-",
        ],
        log=log,
    )
    return parse_loudnorm(proc.stderr)


@dataclass(frozen=True)
class LoudnessPlan:
    """How a clip's audio reaches the target: the peak stage (empty when linear) and the pass-1 values.

    `measured` is what loudnorm will see (after `pre`); `source` is the clip as recorded; `boost_db` is
    the lift the peak stage applies before its limiter.
    """

    pre: str
    measured: dict[str, float] | None
    source: dict[str, float] | None
    boost_db: float | None = None

    @property
    def mode(self) -> str:
        """`linear` (two-pass loudnorm alone) or `limited` (lifted, then peaks held down first)."""
        return "limited" if self.pre else "linear"

    def report(self) -> dict[str, float | str | None]:
        """The `loudness` entry of `render/report.json`: enough to explain a QC miss from the job folder."""
        src = self.source
        out: dict[str, float | str | None] = {
            "mode": self.mode,
            "input_i": src["input_i"] if src else None,
            "input_tp": src["input_tp"] if src else None,
        }
        if self.pre and self.measured and self.boost_db is not None:
            out["limited_i"] = self.measured["input_i"]
            out["limited_tp"] = self.measured["input_tp"]
            out["boost_db"] = round(self.boost_db, 2)
            out["ceiling_db"] = round(audio.limiter_ceiling_db(TARGET_TP), 2)
        return out


def plan_loudness(spec: RenderSpec, log: NsLogger | None = None) -> LoudnessPlan:
    """Pass 1, and when the target is out of linear reach, a lift and limiter measured again until it fits.

    Quiet recordings with high peaks (phone audio, podcasts) sit 20 dB or more under their own peaks, so
    lifting them to -14 LUFS would clip. `audio.limit_to_linear` puts a boost and a fixed-ceiling limiter
    before loudnorm and repeats pass 1 on its output, so the `measured_*` values are those loudnorm sees
    and it can stay linear. After `audio.MAX_LIMITER_PASSES` loudnorm takes over as it did before.
    """
    source = measure_loudness(spec, log)
    if source is None or linear_possible(source["input_i"], source["input_tp"]):
        return LoudnessPlan("", source, source)
    pre, measured, boost = audio.limit_to_linear(
        lambda p: measure_loudness(spec, log, p), source, i=TARGET_LUFS, tp=TARGET_TP
    )
    if measured is None:
        return LoudnessPlan("", source, source)
    if log:
        log.info("loudness_limited", boost_db=round(boost, 2), ceiling_db=audio.limiter_ceiling_db(TARGET_TP),
                 input_i=measured["input_i"], input_tp=measured["input_tp"])
    return LoudnessPlan(pre, measured, source, boost)


def audio_filter(measured: dict[str, float] | None, pre: str = "") -> str:
    """The audio chain for `[aout]`: the `pre` peak stage, then two-pass loudnorm (one pass if unmeasured)."""
    base = f"loudnorm=I={TARGET_LUFS:g}:TP={TARGET_TP:g}:LRA={TARGET_LRA:g}"
    if measured:
        base += (
            f":measured_I={measured['input_i']:.2f}:measured_TP={measured['input_tp']:.2f}"
            f":measured_LRA={measured['input_lra']:.2f}:measured_thresh={measured['input_thresh']:.2f}"
            f":offset={measured['target_offset']:.2f}:linear=true"
        )
    return f"{pre + ',' if pre else ''}{base},aresample=48000"


def encoder_args(encoder: str, preset: str) -> list[str]:
    """Video encoder options for `libx264` or `h264_nvenc`."""
    cap = ["-maxrate", "12M", "-bufsize", "24M"]          # see ns_studio.media.render.MAXRATE
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", preset, "-rc", "vbr", "-cq", "23", "-b:v", "0", *cap]
    if preset == "ultrafast":
        preset = "veryfast"
    return ["-c:v", "libx264", "-preset", preset, "-crf", "22", *cap]


def build_args(spec: RenderSpec, measured: dict[str, float] | None, pre: str = "") -> list[str]:
    """Full FFmpeg argument list for the clip."""
    graph = build_filter_graph(spec) + f";[0:a]{audio_filter(measured, pre)}[aout]"
    return [
        "-ss", f"{spec.start:.3f}", "-t", f"{spec.duration:.3f}", "-i", str(spec.video),
        "-filter_complex", graph, "-map", "[vout]", "-map", "[aout]",
        *encoder_args(spec.encoder, spec.preset),
        "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", str(FPS * 2),
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart", str(spec.out),
    ]


def render_clip_report(
    spec: RenderSpec, log: NsLogger | None = None
) -> tuple[Path, dict[str, float | str | None]]:
    """Render one clip to `spec.out`; returns the path and the clip's `loudness` report entry.

    Falls back from NVENC to libx264 (NS-W401) when the encoder fails.
    """
    spec.out.parent.mkdir(parents=True, exist_ok=True)
    plan = plan_loudness(spec, log)
    script = spec.out.with_name(f"{spec.out.stem}.filtergraph.txt")  # keeps the command line short
    try:
        args = ffmpeg.graph_to_script(build_args(spec, plan.measured, plan.pre), script, log=log)
        run_ffmpeg(args, folder=spec.out.parent, out=spec.out, log=log)
    except NsError as e:
        if spec.encoder != "h264_nvenc" or e.code == "NS-E104":  # a full disk is not an encoder problem
            raise
        if log:
            log.warn("nvenc_fallback", "NVENC failed, retrying with libx264", code="NS-W401")
        fallback = RenderSpec(**{**spec.__dict__, "encoder": "libx264", "preset": "veryfast"})
        args = ffmpeg.graph_to_script(build_args(fallback, plan.measured, plan.pre), script, log=log)
        run_ffmpeg(args, folder=spec.out.parent, out=spec.out, log=log)
    return spec.out, plan.report()


def render_clip(spec: RenderSpec, log: NsLogger | None = None) -> Path:
    """Render one clip to `spec.out` (see `render_clip_report`)."""
    return render_clip_report(spec, log)[0]
