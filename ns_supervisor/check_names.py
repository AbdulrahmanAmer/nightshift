"""C2: the names of the checks `ns verify` reports. Standard library only, so the installer can import it.

`ns_supervisor.verify` records checks under these names; `installer/stage2/steps/s08_smoke.py`, the setup
window labels and the installer's fake `ns verify` read them back. Never spell a check name as a literal in
a consumer: a typo there silently turns a failing check into a pass (the smoke test once matched `llm`
and `mtp`, which do not exist).
"""

from __future__ import annotations

SUPERVISOR_STATUS = "supervisor.status"
SUPERVISOR_COLD_START = "supervisor.cold_start"  # full run only
LLAMA_START = "llama.start"
LLAMA_HEALTH = "llama.health"
LLAMA_JSON = "llama.json_completion"
LLAMA_TOK_S = "llama.tok_s"  # full run only
EMBED_START = "embed.start"
EMBED_VECTOR = "embed.vector"
TTS_START = "tts.start"
TTS_VOICES = "tts.voices"
TTS_ENGINE = "tts.engine"  # only with the reference engine: a passing check that carries NS-W301
TTS_RATE = "tts.rate"  # full run only: the speaking rate of six sentences in one batch (limit: RTF target)
TTS_START_S = "tts.start_s"  # full run only: seconds to that batch's first sentence (soft bench tts_start_s)
WHISPER_LOAD = "whisper.load"
NVENC_PROBE = "nvenc.probe"
JOB_FAKE_SERVICES = "job.fake_services"  # full run only
VRAM_IDLE = "vram.idle"

#: Prefix of the per-mode TTS checks (`tts.preset`, `tts.design`, `tts.clone`).
TTS_MODE_PREFIX = "tts."
TTS_PRESET = "tts.preset"
#: `voices.preset`, `voices.design`, `voices.clone`: a voice of each kind made for the test, which said its
#: lines (`ns_supervisor.ownvoices`: `ns verify --voices`, and the full run). Not under `tts.`: setup answers
#: a failed `tts.` row by changing the voice engine.
VOICES_PREFIX = "voices."
#: The `value` of the row of a designed or cloned voice that did not speak: the row is `passed` (a voice that
#: cannot speak is a warning, never a failure of `ns verify`, an update or setup; only the preset and the
#: engine are checks that fail) and its `log` is the sentence the owner reads.
TALKER_WARNING_VALUE = "warning"

#: Area prefixes: every check of an area starts with its prefix.
LLAMA_PREFIX = "llama."
EMBED_PREFIX = "embed."
TTS_PREFIX = "tts."
WHISPER_PREFIX = "whisper."
NVENC_PREFIX = "nvenc."

#: The checks `ns verify --quick` records, in order, when everything works and the preset is the only mode
#: installed (a fresh install). Every further installed mode (a designed or a cloned voice) adds its own
#: `tts.<mode>` check after `tts.preset`: quick speaks one sentence with every installed talker.
QUICK_CHECKS: tuple[str, ...] = (
    SUPERVISOR_STATUS,
    LLAMA_START,
    LLAMA_HEALTH,
    LLAMA_JSON,
    EMBED_START,
    EMBED_VECTOR,
    TTS_START,
    TTS_PRESET,
    TTS_VOICES,
    WHISPER_LOAD,
    NVENC_PROBE,
    VRAM_IDLE,
)


def tts_mode(mode: str) -> str:
    """Check name of one TTS mode (`preset`, `design`, `clone`)."""
    return f"{TTS_MODE_PREFIX}{mode}"
