"""The report of a clip job: which clips were made, which were left out and why (T13).

`clip_report.json` is for programs, `clip_report.txt` for the owner; both are in the job folder, and the
text lies beside the finished clips in the Outbox too. They are put together from what the stages saved, again
after each stage that decides something, so a job that stopped has a report. Only this module knows where each
reason is kept.
"""

from __future__ import annotations

import json
from typing import Any

from ns_common.atomic import read_text_retry, write_text_atomic
from ns_common.errors import NsError
from ns_studio.clipper.models import ClipParams
from ns_studio.context import JobContext
from ns_studio.media.dropped import dropped_items

REPORT = "clip_report.json"
REPORT_TEXT = "clip_report.txt"
SELECTION = "clip_selection.json"  # what the selection wants to say beside the plan: the windows it lost


def _read(ctx: JobContext, name: str, empty: Any) -> Any:
    try:
        return json.loads(read_text_retry(ctx.file(name)))
    except (OSError, ValueError):
        return empty


def build_report(ctx: JobContext, *, cut: bool = True) -> dict[str, Any]:
    """The report from what is in the job folder now. `cut=False`: a new selection was just made, so the clips
    of an earlier one say nothing about it."""
    plan: list[dict[str, Any]] = _read(ctx, "clip_plan.json", [])
    duration = float(_read(ctx, "source.json", _read(ctx, "transcript.json", {})).get("duration_s") or 0.0)
    made: dict[str, Any] = _read(ctx, "render/report.json", {}) if cut else {}
    out: dict[str, Any] = _read(ctx, "outbox/manifest.json", {}) if cut else {}
    gone = dropped_items(ctx) if cut else {}
    shown: dict[str, Any] = _read(ctx, "clip_layout.json", {}) if cut else {}
    notes: dict[str, str] = shown.get("notes") or {}
    layouts: dict[str, str] = shown.get("per_clip") or {}
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    unused: list[dict[str, Any]] = []
    for c in plan:
        item = f"c{c['k']}"
        row = {f: c[f] for f in ("k", "title", "start_s", "end_s", "score")}
        if c["status"] == "dropped" or item in gone:
            dropped.append({**row, "why": gone.get(item) or "; ".join(c["reasons"])})
        elif item in made if made else c["status"] == "kept":
            kept.append({**row, "file": out.get(item, {}).get("mp4"), "layout": layouts.get(str(c["k"]))})
        else:
            unused.append(row)
    used = {str(r["k"]) for r in kept}
    try:
        target = ClipParams.load(ctx.job_dir).target(duration)
    except NsError:  # a job folder that lost its options: the report never costs finished clips
        target = len(plan)
    return {
        "target": target,
        "duration_s": duration,
        "kept": kept,
        "dropped": dropped,
        "unused": unused,
        "lost_windows": _read(ctx, SELECTION, {}).get("lost_windows", []),
        "framing_notes": {k: v for k, v in notes.items() if k in used},
    }


def _clock(s: float) -> str:
    n = int(s)
    return f"{n // 3600}:{n % 3600 // 60:02d}:{n % 60:02d}"


def _span(row: dict[str, Any]) -> str:
    return f"{_clock(row['start_s'])} to {_clock(row['end_s'])}"


def report_text(r: dict[str, Any]) -> str:
    """The report for a person."""
    count = f"{len(r['kept'])} of {r['target']}"
    lines = [f"Clips made: {count} looked for in {_clock(r['duration_s'])} of video"]
    if len(r["kept"]) < r["target"]:
        lines.append("Fewer than looked for: the other moments were not good enough or failed, see below.")
    lines += ["", "KEPT"]
    lines += [f"  {c['k']:>2}. {_span(c)}  {c['title']}" for c in r["kept"]] or ["  none"]
    lines += ["", "LEFT OUT"]
    lines += [f"  {_span(d)}  {d['title']}: {d['why']}" for d in r["dropped"]] or ["  none"]
    if r["unused"]:
        lines += ["", "GOOD BUT NOT NEEDED"] + [f"  {_span(u)}  {u['title']}" for u in r["unused"]]
    if r["lost_windows"]:
        lines += ["", "PARTS OF THE VIDEO THAT WERE NOT SEARCHED"]
        lines += [f"  {_span(w)}: {w['why']}" for w in r["lost_windows"]]
    if r["framing_notes"]:
        lines += ["", "FRAMING"] + [f"  clip {k}: {v}" for k, v in r["framing_notes"].items()]
    return "\n".join(lines) + "\n"


def write_report(ctx: JobContext, *, cut: bool = True) -> dict[str, Any]:
    """Write both files from the job folder's present state; returns the report."""
    r = build_report(ctx, cut=cut)
    ctx.write_json(REPORT, r)
    write_text_atomic(ctx.file(REPORT_TEXT), report_text(r))
    return r
