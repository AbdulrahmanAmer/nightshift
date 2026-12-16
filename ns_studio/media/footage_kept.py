"""The footage a `clips` stage has already chosen, part by part (T04): a stage that stopped half way (the
network, a restart) goes on at the first part that has none."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ns_studio.context import JobContext
from ns_studio.media.clips import ClipCache
from ns_studio.media.progress import ItemProgress, key_of
from ns_studio.media.shotplan import Shot

PROGRESS = "clips/progress.json"
_EXCLUDED = "_excluded"


class KeptFootage:
    """`clips/progress.json`: the shots of every finished part, and the clips that cannot be used (black,
    unreadable or not given out by the site), which are not downloaded or probed again."""

    def __init__(self, ctx: JobContext, cache: ClipCache) -> None:
        self.cache = cache
        self.progress = ItemProgress(ctx, PROGRESS)
        known = self.progress.items.get(_EXCLUDED, {}).get("clips") or []
        cache.excluded |= {(str(c[0]), str(c[1])) for c in known}

    def part(
        self, label: str, made_from: list[Any], blocked: set[tuple[str, str]], used: set[tuple[str, str]],
        choose: Callable[[], list[Shot]],
    ) -> list[Shot]:
        """The shots of part `label`: the kept ones when they were chosen from the same things (the seed of a
        regeneration differs) and no other video has used one of the clips since, else `choose()`'s, kept."""
        key = key_of(*made_from)
        entry = self.progress.get(label, key)
        if entry is not None:
            kept = [Shot.from_json(s) for s in entry["shots"]]
            if all(s.relaxed or (s.source, s.clip_id) not in blocked for s in kept):
                used |= {(s.source, s.clip_id) for s in kept}
                for _ in kept:
                    self.cache.shot_placed()
                return kept
        try:
            shots = choose()
        finally:
            lost = sorted(self.cache.excluded - self.cache.unreachable)
            if lost:
                self.progress.put(_EXCLUDED, "", clips=lost)
        self.progress.put(label, key, [Path(s.path) for s in shots], shots=[s.to_json() for s in shots])
        return shots
