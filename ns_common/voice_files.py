"""The narrator of a channel and the files of the owner's own voices, read without the voice service (T11).

A designed or cloned voice is a folder under `models/tts/voices/<name>/` (`ns_tts.voices` writes it). Its name
is not its identity: the owner can remove a voice and make another one under the same name, so whatever keeps
speech (the sample cache, a job's narration, an interrupted batch) keys it by `voice_identity`. Standard
library only: the dashboard, the studio and the voice service all read voices through this module.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ns_common.models import Voice

#: Files in a voice's folder that are not the voice: what it said as a sample.
SPOKEN = frozenset({"sample.wav", "preview.wav"})
#: What qwentts.cpp reads of a stored voice (`ns_tts.engine.QwenttsEngine._voice_args`).
QWENTTS_FILES = ("speaker.spk", "speaker.rvq", "ref.txt")
#: The throwaway voices `ns verify --voices` makes and removes; never offered as a narrator.
CHECK_PREFIX = "ns-check-"


def narrator(voice: Voice) -> str:
    """The name the voice service knows the narrator of a profile by; "" when an own voice has no name.

    A built-in narrator is its speaker whatever name an earlier own voice left in the profile, and an own
    voice is its name whatever speaker an earlier built-in one left: one is never spoken by the other.
    """
    if voice.mode == "preset":
        return voice.speaker or "Ryan"
    return voice.name or ""


def voice_identity(root: Path, name: str) -> str:
    """A digest of the stored voice `name` under `root` (its files, not its samples); "" when there is none
    (a built-in narrator)."""
    folder = root / name
    if not name or not (folder / "voice.json").is_file():
        return ""
    h = hashlib.sha256()
    for f in sorted(p for p in folder.iterdir() if p.is_file() and p.name not in SPOKEN):
        h.update(f.name.encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()[:16]


def own_voice_problem(root: Path, name: str, engine: str) -> str | None:
    """Why the own voice `name` cannot speak with the voice engine `engine` (`TtsCfg.engine`), in words that
    complete "the voice 'Dee' ..."; None when its files are whole."""
    if not name:
        return "has no name"
    folder = root / name
    if not folder.is_dir():
        return "does not exist (it was removed, or never made)"
    try:
        meta = json.loads((folder / "voice.json").read_text(encoding="utf-8"))
        listed = meta.get("files")
    except (OSError, ValueError, AttributeError):
        return "is damaged (its voice.json cannot be read)"
    files = [str(f) for f in listed] if isinstance(listed, list) and listed else ["speaker.bin"]
    bad = [f for f in files if not (folder / f).is_file() or (folder / f).stat().st_size == 0]
    if bad:
        return f"is damaged ({', '.join(bad)} is missing or empty)"
    if engine in ("qwentts", "faster"):
        fits = all(f in files for f in QWENTTS_FILES)
    else:
        fits = engine != "reference" or "speaker.spk" not in files
    return None if fits else "was made by the other voice engine"
