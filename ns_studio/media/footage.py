"""Footage economy (T12): data limits, size-aware ranking and clip sections that never overlap.

One long stock clip may fill several shots of a part, each shot taking its own part of the file
(`Sections`), so a Short needs a fifth of the files it needed when every shot took a whole file of its own
(03-01). The numbers that decide how much a job may download and how much the clip cache may hold are in
`presets/footage_limits.yaml`; the owner's own copy in `<home>/config/footage_limits.yaml` overrides single
values (03-01, 03-06).
"""

from __future__ import annotations

import json
import os
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from pydantic import ValidationError

from ns_common.models import Strict
from ns_common.paths import Paths
from ns_studio.media.presets import PRESETS_DIR

if TYPE_CHECKING:
    from ns_studio.media.clip_sources import ClipCandidate, Orientation

MB = 1 << 20
LIMITS_FILE = "footage_limits.yaml"
#: assign_clips keeps the last 0.2 s of a clip out of a shot (a clip's end is often a fade).
SECTION_PAD_S = 0.2

Key = tuple[str, str]


class FootageLimits(Strict):
    """What a job may download, what the cache may hold, and how one clip is shared between shots."""

    #: Megabytes one Shorts job may download over all its attempts (a redo counts).
    job_budget_mb: float = 400.0
    #: The same for a master-first job (a long video, its chapters and its derived Shorts).
    long_job_budget_mb: float = 1200.0
    #: The clip cache's size; the least recently used files go first when it is over.
    cache_cap_mb: float = 20480.0
    #: A file used within this many hours is never evicted (another job may be using it).
    evict_grace_hours: float = 24.0
    #: How many shots one clip may fill (each with its own, non-overlapping part of the file).
    max_uses_per_clip: int = 4
    #: Seconds left unused between two parts of one clip.
    section_gap_s: float = 0.6
    #: A candidate whose site does not announce its size is taken to weigh this much per second of video.
    unknown_mb_per_s: float = 0.6
    #: Megabytes per shot at which the size penalty of a candidate is full.
    size_ref_mb: float = 8.0
    #: How much a full size penalty weighs against a perfect match (fit is 0..1).
    size_weight: float = 0.5

    def budget_bytes(self, *, long: bool) -> int:
        """The job's download limit in bytes."""
        return int((self.long_job_budget_mb if long else self.job_budget_mb) * MB)


def load_limits(paths: Paths | None) -> tuple[FootageLimits, str | None]:
    """The shipped limits with the owner's overrides; (defaults, the problem) when a file cannot be used.

    A broken owner file must never stop a video: the shipped numbers apply and the problem is returned so the
    caller can say it in the log.
    """
    values: dict[str, Any] = {}
    problem: str | None = None
    for f in (PRESETS_DIR / LIMITS_FILE, paths.config / LIMITS_FILE if paths else None):
        if f is None or not f.is_file():
            continue
        try:
            loaded = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError("the file must hold `name: number` lines")
            FootageLimits(**{**values, **loaded})
            values.update(loaded)
        except (OSError, ValueError, ValidationError, yaml.YAMLError) as e:
            problem = f"{f.name}: {str(e)[:200]}"
            if f.parent == PRESETS_DIR:
                values = {}
    try:
        return FootageLimits(**values), problem
    except ValidationError as e:  # pragma: no cover - the two checks above passed each file
        return FootageLimits(), str(e)[:200]


class Sections:
    """The parts of each clip already given to a shot: non-overlapping `(start, end)` in the clip's time."""

    def __init__(self, gap_s: float = 0.6) -> None:
        self.gap_s = gap_s
        self._used: dict[Key, list[tuple[float, float]]] = {}

    def clone(self) -> Sections:
        """A copy a plan can try shots on without touching this one."""
        c = Sections(self.gap_s)
        c._used = {k: list(v) for k, v in self._used.items()}
        return c

    def uses(self, key: Key) -> int:
        """Shots that already take a part of the clip."""
        return len(self._used.get(key, ()))

    def intervals(self, key: Key) -> list[tuple[float, float]]:
        """The clip's taken parts, in order."""
        return sorted(self._used.get(key, ()))

    def find(self, key: Key, duration: float, length: float, offset: float = 0.0) -> float | None:
        """The earliest in-point whose part (`length` + `SECTION_PAD_S`) fits the clip and keeps `gap_s`
        from every taken part; None when no room is left. `offset` moves the first part of an unused clip."""
        need = length + SECTION_PAD_S
        taken = self.intervals(key)
        cursor = offset if not taken else 0.0
        for a, b in taken:
            if a - self.gap_s - cursor >= need:
                return round(cursor, 3)
            cursor = max(cursor, b + self.gap_s)
        return round(cursor, 3) if duration - cursor >= need else None

    def add(self, key: Key, ss: float, length: float) -> None:
        """Record the part [ss, ss + length + pad) as taken."""
        self._used.setdefault(key, []).append((ss, ss + length + SECTION_PAD_S))


def first_offset(key: Key, duration: float, length: float, seed: int) -> float:
    """Where the first part of a clip starts: 0 to 1 s in, drawn from the clip and the job's seed, and never
    more than a quarter of what the clip has to spare. The plan and the placement both ask, so they agree."""
    spare = max(0.0, duration - length - SECTION_PAD_S)
    h = zlib.crc32(f"{seed}|{key[0]}|{key[1]}".encode()) % 1000 / 1000.0
    return round(min(1.0, spare * 0.25) * h, 3)


def est_bytes(c: ClipCandidate, limits: FootageLimits) -> int:
    """What downloading `c` costs: the size the site announced, else a guess from the clip's length."""
    return c.size if c.size > 0 else int(max(c.duration, 1.0) * limits.unknown_mb_per_s * MB)


@dataclass
class PickPolicy:
    """What `pick_for_slots` knows beyond the pool: sharing of clips, bytes, and how well a clip fits."""

    limits: FootageLimits = field(default_factory=FootageLimits)
    sections: Sections = field(default_factory=Sections)
    #: Shots one clip may fill in this pick; 1 gives every shot a clip of its own.
    max_uses: int = 1
    #: How well a clip fits the beat, 0..1 (tags and description against the beat's words); None: not asked.
    fit: Callable[[ClipCandidate], float] | None = None
    #: Called with candidates before a pick: lets `fit` get what it needs (vectors) for all of them at once.
    prepare: Callable[[Sequence[ClipCandidate]], None] = lambda _cands: None
    #: True for a clip whose file is already in the cache (it costs no data).
    on_disk: Callable[[ClipCandidate], bool] = lambda _c: False
    #: Bytes this pick may still download; None: no limit.
    budget_bytes: int | None = None
    #: Seed of `first_offset`.
    seed: int = 0
    #: Clips in the cache in an orientation, for a job at its data limit (`ClipCache.cached_candidates`).
    cached: Callable[[Orientation], list[ClipCandidate]] = lambda _o: []
    #: Called with "footage_budget_reached" or "footage_budget_exceeded" when the limit changed a pick.
    note: Callable[..., None] = lambda _kind, **_kw: None

    def penalty(self, c: ClipCandidate, length: float, free: bool) -> float:
        """The size penalty of a candidate for one shot: its bytes per shot it can serve, 0 when it costs
        nothing more (already chosen in this pick or already in the cache)."""
        if free:
            return 0.0
        room = length + SECTION_PAD_S + self.limits.section_gap_s
        serves = max(1, min(self.max_uses, int(c.duration // room)))
        per_shot_mb = est_bytes(c, self.limits) / MB / serves
        return self.limits.size_weight * min(1.0, per_shot_mb / self.limits.size_ref_mb)


def pick_best(
    pool: Sequence[ClipCandidate],
    slots: Sequence[Any],
    *,
    used: set[Key],
    blocked: set[Key],
    skip: Callable[[ClipCandidate], bool],
    wanted: str,
    policy: PickPolicy,
) -> list[ClipCandidate] | None:
    """One candidate per slot, cheapest in bytes among the best fits; a clip may fill several shots.

    Hard rules first (>= 1080p, the wanted orientation, not flagged low quality), then the best score of fit
    minus the size penalty, then the site's own order. A clip already chosen in this pick costs nothing more,
    and so does one already on disk; a clip that would not fit the remaining bytes is not chosen. A clip
    should outlast its shot by 1 s; a shot no such clip can fill takes one with no margin.
    """
    sim = policy.sections.clone()
    spent = 0
    chosen: list[ClipCandidate] = []
    paid: set[Key] = set()
    prev: Key | None = None
    for slot in slots:
        best: tuple[Any, ClipCandidate, int] | None = None
        for margin in (1.0, 0.0):
            for idx, c in enumerate(pool):
                key = (c.source, c.id)
                if key in used or key in blocked or skip(c) or c.duration < slot.length + margin:
                    continue
                if sim.uses(key) >= policy.max_uses:
                    continue
                ss = sim.find(key, c.duration, slot.length, _offset(sim, key, c, slot.length, policy))
                if ss is None:
                    continue
                free = key in paid or policy.on_disk(c)
                cost = 0 if free else est_bytes(c, policy.limits)
                if policy.budget_bytes is not None and spent + cost > policy.budget_bytes:
                    continue
                score = (policy.fit(c) if policy.fit else 0.0) - policy.penalty(c, slot.length, free)
                if key == prev:  # keep the cut moving: one clip twice in a row only when nothing else fits
                    score -= 0.15
                rank = (min(c.width, c.height) < 1080, c.orientation != wanted, c.low_quality, -score, idx)
                if best is None or rank < best[0]:
                    best = (rank, c, cost)
            if best is not None:
                break
        if best is None:
            return None
        _rank, c, cost = best
        key = (c.source, c.id)
        ss = sim.find(key, c.duration, slot.length, _offset(sim, key, c, slot.length, policy))
        sim.add(key, ss if ss is not None else 0.0, slot.length)
        if key not in paid and not policy.on_disk(c):
            spent += cost
        paid.add(key)
        chosen.append(c)
        prev = key
    return chosen


def _offset(sim: Sections, key: Key, c: ClipCandidate, length: float, policy: PickPolicy) -> float:
    return first_offset(key, c.duration, length, policy.seed) if sim.uses(key) == 0 else 0.0


def clip_in_point(
    sections: Sections, key: Key, duration: float, length: float, seed: int
) -> float | None:
    """The in-point of a new shot on a clip: the part `pick_best` planned (None when no room is left)."""
    off = first_offset(key, duration, length, seed) if sections.uses(key) == 0 else 0.0
    return sections.find(key, duration, length, off)


def mb(n: int | float) -> float:
    """Bytes as megabytes, one decimal (log lines)."""
    return round(n / MB, 1)


#: The files of a job that name the clip files it uses (`Shot.path`): its shot files, and the footage already
#: chosen for a stage that stopped half way (`footage_kept.PROGRESS`).
SHOT_FILES = ("clips/shots.json", "clips/shorts_shots.json", "clips/progress.json")


def norm_path(p: str | Path) -> str:
    """A path as a comparable string (case and separators of the platform)."""
    return os.path.normcase(os.path.abspath(str(p)))


def files_of_unfinished_jobs(paths: Paths) -> set[str]:
    """The clip files that jobs not yet published still use: those named in the shot files of every job whose
    `outbox` stage is not done (running, failed, waiting for a resume, or not begun). Deleting one would break
    the render or the redo of that job. A shot file that cannot be read protects nothing, but the job's other
    files still do."""
    out: set[str] = set()
    root = paths.jobs_dir
    if not root.is_dir():
        return out
    for job in root.iterdir():
        if not job.is_dir():
            continue
        try:
            state = json.loads((job / "stage_state.json").read_text(encoding="utf-8"))
            finished = state.get("outbox", {}).get("status") == "done"
        except (OSError, ValueError, AttributeError):
            finished = False
        if finished:
            continue
        for name in SHOT_FILES:
            try:
                data = json.loads((job / name).read_text(encoding="utf-8"))
                out.update(norm_path(shot["path"]) for e in data.values() for shot in e.get("shots", []))
            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                continue
    return out
