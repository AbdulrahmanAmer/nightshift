"""C8 Clipper: how the picture of one clip is framed, shot by shot (spec 19.3, 19.4; T13).

A video that cuts between cameras has no face that is there all the time, and a screen recording has none at
all. So a clip is split at the scene cuts inside it, and each shot is framed by the people seen in that shot:
two stacked, one followed, nobody: the whole frame over its blurred self. The centre crop, which throws the
sides away, is only used when the owner asked for it. Pure functions; `LayoutStage` calls them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ns_common.models import ClipLayout, Crop, FaceFrame, Rect
from ns_studio.clipper import detect, layout
from ns_studio.clipper.models import Analysis, SeenFrame

MIN_SHOT_S = 1.5       # a shorter shot is framed with its neighbour; a longer one has a sampled frame
CUT_GUARD_S = 0.1      # a frame sampled this close to a cut may show the other side of it
PRESENCE = 0.5         # share of a shot's sampled frames a person is in
MIN_FACE_H = 0.08      # of the frame's height: smaller faces are a crowd, a poster or a thumbnail
CORNER_FACE_H = 0.2    # a face this small in the outer fifth is somebody beside the content, not the subject
CORNER_W = 0.2
FACECAM_FACE_SHARE = 0.2  # a camera window shows a face in at least this share of the frames

FACECAM_TEMPLATES = ("gaming_facecam", "screen_plus_cam")
WHOLE_CLIP = ("center_crop", "whole_frame")

# (the layout wanted for a shot, people in it) -> the layout the channel allows and a note, or None for none
Allow = Callable[[str, int], tuple[str, str | None] | None]


@dataclass(frozen=True)
class Framing:
    """How a clip is framed: its main layout, the crops of all its shots and what to tell the owner."""

    template: str
    crops: list[Crop]
    faces: list[FaceFrame]
    notes: list[str]


def shots_in(cuts: list[float], start: float, end: float) -> list[tuple[float, float]]:
    """[start, end] split at the scene cuts; a shot under `MIN_SHOT_S` belongs to its neighbour."""
    out = [start]
    for c in sorted(cuts):
        if c - out[-1] >= MIN_SHOT_S and end - c >= MIN_SHOT_S:
            out.append(c)
    return list(zip(out, [*out[1:], end], strict=True))


def seen_frames(an: Analysis) -> list[SeenFrame]:
    """The faces of every sampled second; an analysis made before they were kept has the stable ones only."""
    if an.seen is not None:
        return an.seen
    return [
        SeenFrame(t=f.t, boxes=f.boxes, motion=[1.0 if i == f.speaking else 0.0 for i in range(len(f.boxes))])
        for f in an.faces
    ]


def facecam_shows_a_face(an: Analysis) -> bool:
    """Whether the rectangle found in a corner is a camera: a minimap or a logo has no face in it. Taken on
    trust when no faces were looked for."""
    cam = an.facecam
    if cam is None:
        return False
    if not an.faces_detected or an.seen is None:
        return True
    hits = sum(1 for f in an.seen if any(_inside(b, cam) for b in f.boxes))
    return hits >= FACECAM_FACE_SHARE * len(an.seen)


def _inside(b: Rect, outer: Rect) -> bool:
    cx, cy = b.center
    return outer.x <= cx <= outer.right and outer.y <= cy <= outer.bottom


def _is_subject(b: Rect, w: int, h: int) -> bool:
    if b.h < MIN_FACE_H * h:
        return False
    outer = not CORNER_W * w <= b.center[0] <= (1 - CORNER_W) * w
    return not (outer and b.h < CORNER_FACE_H * h)


def people_in(seen: list[SeenFrame], t0: float, t1: float, w: int, h: int) -> tuple[int, list[FaceFrame]]:
    """How many people the shot [t0, t1] is about, and their box in each sampled frame, left to right. At most
    the two that move most: more do not fit a tall picture. (0, []) when nobody is there for long enough.

    Somebody who walks about is nobody's steady place, yet there: then the one face of each frame is followed.
    """
    frames = [f for f in seen if t0 + CUT_GUARD_S <= f.t < t1 - CUT_GUARD_S]
    frames = frames or [f for f in seen if t0 <= f.t < t1]
    if not frames:
        return 0, []
    rows = [[(b, m) for b, m in zip(f.boxes, f.motion, strict=True) if _is_subject(b, w, h)] for f in frames]
    boxes = [[(b.x, b.y, b.w, b.h) for b, _ in row] for row in rows]
    tracks = detect.cluster_faces(boxes, w, min_presence=PRESENCE)
    if not tracks:
        if sum(1 for row in rows if row) < PRESENCE * len(rows):
            return 0, []
        return 1, [FaceFrame(t=f.t, boxes=[b for b, _ in row]) for f, row in zip(frames, rows, strict=True)]
    motion = [[0.0] * len(tracks) for _ in rows]
    for k, tr in enumerate(tracks):
        for i, box in tr.hits.items():
            motion[i][k] = rows[i][boxes[i].index(box)][1]
    if len(tracks) > 2:
        busiest = sorted(range(len(tracks)), key=lambda k: -sum(row[k] for row in motion))[:2]
        keep = sorted(busiest)
        tracks, motion = [tracks[k] for k in keep], [[row[k] for k in keep] for row in motion]
    speaking = detect.speaking_from_motion(motion) if len(tracks) == 2 else [None] * len(rows)
    out: list[FaceFrame] = []
    for i, f in enumerate(frames):
        at = [Rect(x=max(0, x), y=max(0, y), w=max(1, bw), h=max(1, bh))
              for x, y, bw, bh in (tr.hits.get(i, tr.box) for tr in tracks)]  # fmt: skip
        out.append(FaceFrame(t=f.t, boxes=at, speaking=speaking[i]))
    return len(tracks), out


def _wanted(requested: str, people: int) -> str:
    if people == 0:
        return "whole_frame"
    if requested in ("talking_head", "podcast_single"):
        return requested
    return "podcast_stacked" if people >= 2 else "talking_head"


def frame_clip(an: Analysis, start: float, end: float, requested: str, allow: Allow) -> Framing | None:
    """The framing of the clip [start, end]; `requested` is the owner's layout or "auto". None when the
    channel allows no layout that fits any of its shots."""
    w, h = an.width, an.height
    notes: list[str] = []
    asked = requested
    if requested in FACECAM_TEMPLATES and an.facecam is None:
        requested = "auto"
    elif requested == "auto" and an.facecam is not None:
        if facecam_shows_a_face(an):
            requested = "gaming_facecam"
        else:
            notes.append("a frame in the corner has no face in it and was not taken for a face cam")
    if requested in FACECAM_TEMPLATES or requested in WHOLE_CLIP:
        got = allow(requested, 0)
        if got is not None and got[0] in (*FACECAM_TEMPLATES, *WHOLE_CLIP):
            template, note = got
            base = ClipLayout(template=template, facecam=an.facecam)
            crops = layout.plan_layout(template, w, h, base, t_start=start, t_end=end)
            if template == "center_crop" and crops[0].region.w < 0.9 * w:
                notes.append("only the middle of the picture is shown, the sides are cut off")
            seen = [FaceFrame(t=f.t, boxes=f.boxes) for f in seen_frames(an) if start <= f.t < end]
            return Framing(template, crops, seen, notes + ([note] if note else []))
        requested = "auto"
    crops, faces = [], []
    shown: dict[str, float] = {}
    barred = 0
    shots = shots_in(an.scene_cuts, start, end)
    seen = seen_frames(an)
    for a, b in shots:
        n, frames = people_in(seen, a, b, w, h)
        got = allow(_wanted(requested, n), n)
        if got is None:
            barred += 1
            template, note = "whole_frame", "no allowed layout fits a shot without faces, it is shown whole"
        else:
            template, note = got
        if note and note not in notes:
            notes.append(note)
        base = ClipLayout(template=template, facecam=an.facecam, faces=frames)
        got_crops = layout.plan_layout(template, w, h, base, t_start=a, t_end=b)
        last = crops[-1] if crops else None
        whole = template in (*WHOLE_CLIP, *FACECAM_TEMPLATES)
        if last is not None and whole and (last.template, last.region) == (template, got_crops[0].region):
            crops[-1] = last.model_copy(update={"t_end": b})  # the same picture: no cut to make
        else:
            crops += [c.model_copy(update={"template": template, "cut": i == 0 and last is not None})
                      for i, c in enumerate(got_crops)]  # fmt: skip
        faces += frames
        shown[template] = shown.get(template, 0.0) + b - a
    if barred == len(shots):
        return None
    if asked != "auto" and asked not in shown:
        notes.insert(0, f"NS-W402: {asked} does not apply here, used {', '.join(shown)}")
    return Framing(max(shown, key=lambda t: shown[t]), crops, faces, notes)
