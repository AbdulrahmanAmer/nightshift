"""A replay of one long Short's footage search, made of made-up Pixabay answers with realistic sizes.

The numbers come from the 75 real Pixabay answers of the rc8 trial (5,812 hits): the chosen rendition has a
median of 9.7 MB, a mean of 14 MB, a 90th percentile of 27.9 MB, a maximum of 195.6 MB; clips run 23 s on
average. The answers here are drawn from distributions with those figures (fixed seed), go through the real
`parse_pixabay`, and the source reports every byte of a download the way the real one does (`progress`), so
`ClipCache.bytes` is what a real run would have paid. Nothing here touches the network.
"""

from __future__ import annotations

import hashlib
import math
import random
from pathlib import Path
from typing import Any

from ns_studio.media.clip_sources import ClipCandidate, Orientation, parse_pixabay, pick_pixabay_rendition
from ns_studio.media.shotplan import ShotSlot, plan_slots

MB = 1 << 20

#: The rc8 Short: 12 beats, abstract three-word phrases (the visual plan's habit), mood "eerie".
PHRASES = [
    ("undeniable fact write", "pen paper desk"), ("hang shadow stain", "wall ceiling dark"),
    ("darkness stretch thin", "corridor night fog"), ("empty hallway door", "door hall dim"),
    ("window rain night", "glass storm drops"), ("phone screen light", "hand device glow"),
    ("old house stairs", "stairs wood dust"), ("mirror cracked face", "glass reflection dark"),
    ("forest path fog", "trees mist trail"), ("kitchen midnight silence", "table lamp cup"),
    ("footsteps behind me", "street shadow walk"), ("morning light relief", "sun curtain bed"),
]
GENERIC = ["dark", "night", "abstract", "nature", "city", "texture", "light", "smoke", "water", "sky",
           "road", "building", "background", "slow motion", "cinematic", "moody", "fire", "clouds", "street",
           "forest"]


#: Seconds of each beat: 173.7 s in all, as the rc8 Short.
BEAT_S = [9.5, 17.4, 14.6, 17.9, 11.3, 14.3, 13.2, 18.5, 16.2, 13.8, 16.1, 10.9]


def beats() -> list[dict[str, Any]]:
    """12 beats; sentence i starts beat i."""
    return [{"sentence_start": i, "sentence_end": i, "keywords": [a, b], "mood": "eerie"}
            for i, (a, b) in enumerate(PHRASES)]


def slots_88() -> list[ShotSlot]:
    """handheld_grit (cut 1.5-2.4 s) over a 173.7 s Short: 88 shots."""
    spans, t = [], 0.0
    for i, ln in enumerate(BEAT_S):
        spans.append((i, t, t + ln))
        t += ln
    return plan_slots(spans, (1.5, 2.4))


def _lognormal(rng: random.Random, median: float, sigma: float) -> float:
    return median * math.exp(rng.gauss(0.0, sigma))


def answer(keyword: str) -> dict[str, Any]:
    """A Pixabay `/api/videos/` answer for `keyword`: 12-40 hits, ~40 % portrait, 10 % `isLowQuality`.

    Half of the hits are tagged with a word of the keyword, the rest with generic stock words: the search
    order says nothing about which is which, as in the real answers.
    """
    rng = random.Random(int.from_bytes(hashlib.sha256(keyword.encode()).digest()[:6], "little"))
    words = keyword.split()
    hits: list[dict[str, Any]] = []
    for i in range(rng.randint(12, 40)):
        dur = max(4.0, min(120.0, _lognormal(rng, 17.0, 0.7)))
        small_mb = min(195.6, _lognormal(rng, 0.55, 0.6) * dur)  # MB of the 1080p rendition
        portrait = rng.random() < 0.4
        about = rng.random() < 0.5
        tags = rng.sample(GENERIC, 3)
        if about:
            tags = [rng.choice(words), *tags[:2], rng.choice(words) if rng.random() < 0.5 else tags[2]]
        w, h = (1080, 1920) if portrait else (1920, 1080)

        def rend(scale: float, mult: float, w=w, h=h, small_mb=small_mb, i=i) -> dict[str, Any]:
            return {"url": f"https://cdn.example/{keyword.replace(' ', '-')}-{i}-{scale}.mp4",
                    "width": int(w * scale), "height": int(h * scale), "size": int(small_mb * mult * MB)}

        hits.append({
            "id": int.from_bytes(hashlib.sha256(f"{keyword}|{i}".encode()).digest()[:3], "little"),
            "pageURL": f"https://pixabay.example/videos/{i}", "tags": ", ".join(tags), "duration": round(dur),
            "isLowQuality": rng.random() < 0.1, "isAiGenerated": False,
            "videos": {"large": rend(2.0, 3.3), "medium": rend(4 / 3, 1.8), "small": rend(1.0, 1.0),
                       "tiny": rend(2 / 3, 0.26)},
        })
    return {"total": len(hits), "hits": hits}


class ReplaySource:
    """A Pixabay stand-in: made-up answers through the real parser; a download reports its declared bytes."""

    name = "pixabay"

    def __init__(self) -> None:
        self.progress: Any = None
        self.sizes: dict[str, int] = {}
        self.durations: dict[str, float] = {}
        self.downloads: list[str] = []
        self.searches: list[tuple[str, str]] = []

    def search(self, keyword: str, *, orientation: Orientation, per_page: int = 80) -> list[ClipCandidate]:
        self.searches.append((keyword, orientation))
        data = answer(keyword)
        for h in data["hits"]:  # what a download of the rendition the parser picks would transfer
            pick = pick_pixabay_rendition(h["videos"])
            if pick is not None:
                self.sizes[str(h["id"])] = int(pick["size"])
                self.durations[str(h["id"])] = float(h["duration"])
        return parse_pixabay(data, orientation)[:per_page]

    def download(self, cand: ClipCandidate, dest: Path) -> Path:
        self.downloads.append(cand.id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"clip")  # the file is a stub; the cost is the declared size
        if self.progress is not None:
            self.progress(self.sizes[cand.id])
        return dest
