"""Job context and service wiring for the studio (component C7)."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ns_common.acquire import Acquirer, DevAcquirer
from ns_common.atomic import read_text_retry, write_text_atomic
from ns_common.db import Db
from ns_common.embed_client import Embed, EmbedClient, FakeEmbed
from ns_common.llm_client import FakeLlm, Llm, LlmClient
from ns_common.logging import NsLogger
from ns_common.models import Channel, Combo, Runtime
from ns_common.paths import Paths, repo_root
from ns_common.tts_client import FakeTts, Tts, TtsClient
from ns_studio.acquirer import StudioAcquirer, wants_supervisor
from ns_studio.nightclock import Clock, Night, SystemClock

if TYPE_CHECKING:
    from ns_studio.media.clip_sources import ClipSource
    from ns_studio.media.transcribe import Transcriber

PROMPT_VERSIONS_FILE = "prompt_versions.json"
FAKEABLE: frozenset[str] = frozenset({"llm", "tts", "whisper", "embed", "clips"})
FIXTURES_LLM = repo_root() / "tests" / "fixtures" / "llm"


@dataclass
class Services:
    """Every collaborator a stage may call, selected by `build_services`."""

    llm: Llm
    tts: Tts
    embed: Embed
    transcriber: Transcriber
    clip_sources: list[ClipSource]
    acquirer: Acquirer
    #: False when the real clip sources have no key: a story video cannot be made (`footage_keys`).
    footage_key: bool = True


def build_services(
    runtime: Runtime,
    *,
    fake: Collection[str],
    paths: Paths,
    keys: dict[str, str] | None = None,
    llm_fixtures: Path | None = None,
    acquirer: Acquirer | None = None,
) -> Services:
    """Build the service bundle; names in `fake` (subset of FAKEABLE) get in-process fakes.

    Real clip sources use `keys["pexels"]` and `keys["pixabay"]`; a source without a key is left out
    (Pexels is optional since 2026), and when neither key is present both stay in so the first search raises
    the coded error (`NS-E501`/`NS-E502`) instead of finding nothing. `Services.footage_key` says whether any
    key exists: the nightly planner, `studio run` and the dashboard refuse a story job without one up front.
    `runtime.fake_footage` (the engine test) counts as fake footage: the fake source, and a key is not needed.

    `acquirer` defaults to the supervisor-backed `StudioAcquirer` while any of llm, tts, whisper and embed is
    real (it connects on first use, so building the bundle never contacts anything, and it never asks the
    engine for a faked one), and to `DevAcquirer` when all four are faked: those need no process.
    """
    from ns_studio.media.clip_sources import FakeClipSource, PexelsSource, PixabaySource
    from ns_studio.media.transcribe import FakeTranscriber, WhisperTranscriber

    keys = keys or {}
    llm: Llm = (
        FakeLlm(llm_fixtures or FIXTURES_LLM) if "llm" in fake else LlmClient(runtime.llama.base_url, "story")
    )
    tts: Tts = FakeTts() if "tts" in fake else TtsClient(runtime.tts.base_url)
    embed: Embed = FakeEmbed() if "embed" in fake else EmbedClient(runtime.embed.base_url)
    transcriber: Transcriber = (
        FakeTranscriber() if "whisper" in fake else WhisperTranscriber(runtime.whisper, paths)
    )
    sources: list[ClipSource]
    footage_key = True
    if "clips" in fake or runtime.fake_footage:
        # `runtime.fake_footage` is the engine test (docs/DEV_MODE.md): real models, placeholder footage
        sources = [FakeClipSource(paths.cache_clips / "fake")]
    else:
        every: list[ClipSource] = [
            PexelsSource(keys.get("pexels", ""), paths.cache_search),
            PixabaySource(keys.get("pixabay", ""), paths.cache_search),
        ]
        keyed = [s for s, name in zip(every, ("pexels", "pixabay"), strict=True) if keys.get(name)]
        sources = keyed or every
        footage_key = bool(keyed)
    return Services(
        llm=llm,
        tts=tts,
        embed=embed,
        transcriber=transcriber,
        clip_sources=sources,
        footage_key=footage_key,
        acquirer=acquirer
        if acquirer is not None
        else (
            StudioAcquirer(runtime, paths, fake=set(fake))
            if wants_supervisor(set(fake))
            else DevAcquirer(runtime)
        ),
    )


#: The marker `studio calibrate` writes into each of its throw-away job folders.
CALIBRATION_FILE = "calibration.json"


def owner_script_of(job_dir: Path) -> bool:
    """True when the job folder holds a story the owner wrote (`JobRunRequest.script`), not a series part.

    `jobs.make_script_job` marks its `script_source.json` with `owner_script`. Such a story is narrated as
    written: the stages never rewrite or extend it.
    """
    try:
        data = json.loads(read_text_retry(job_dir / "script_source.json"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("owner_script") is True


@dataclass
class JobContext:
    """Everything a stage needs: identity, paths, DB, services and the job directory helpers."""

    job_id: str
    channel: Channel
    combo: Combo
    fmt: Literal["master_first", "shorts_only", "series_compilation", "clip", "master_from_script"]
    paths: Paths
    job_dir: Path
    db: Db
    runtime: Runtime
    services: Services
    log: NsLogger
    prompt_versions: dict[str, int] = field(default_factory=dict)
    #: Whether this job runs the policy gates, chosen when the job is made and kept in `job.json` (`policy`).
    #: `jobs.make_job` and `jobs.load_job` set it, and so does the series part of the dashboard. A context
    #: built by hand (the clipper, the series workshop's prompts, a test) runs none: its plan never depends on
    #: what another job in the same process asked for.
    policy: bool = False
    #: The clock every timing of this job reads (the ledger's seconds); the nightly passes its own.
    clock: Clock = field(default_factory=SystemClock)
    #: The night that runs this job (`nightclock.Night`: its deadline, checked before every stage and every
    #: wait for the graphics card); None on every other route, which is never refused for time.
    deadline: Night | None = None
    #: The nightly run this job runs in (its ledger lines say so); None outside the nightly.
    run_id: str | None = None

    def _saved_prompt_versions(self) -> dict[str, int]:
        f = self.job_dir / PROMPT_VERSIONS_FILE
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def note_prompt(self, name: str, version: int) -> None:
        """Remember that prompt `name` at `version` produced output for this job, in memory and on disk.

        `prompt_versions.json` keeps the lineage across `--resume` and regeneration, when the process that
        called the earlier prompts is gone.
        """
        saved = self._saved_prompt_versions()
        self.prompt_versions[name] = version
        if saved.get(name) != version:
            self.write_json(PROMPT_VERSIONS_FILE, {**saved, **self.prompt_versions})

    def versions(self) -> dict[str, int]:
        """Every prompt version used by this job so far: the saved ones plus this process's."""
        return {**self._saved_prompt_versions(), **self.prompt_versions}

    @property
    def series(self) -> dict[str, Any]:
        """`series_context.json` of a series part (title, part numbers, end card, design); empty otherwise."""
        f = self.job_dir / "series_context.json"
        try:
            data = json.loads(read_text_retry(f))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def owner_script(self) -> bool:
        """True for a job made from the owner's own script (`owner_script_of`)."""
        return owner_script_of(self.job_dir)

    @property
    def calibration(self) -> bool:
        """True for a throw-away job of `studio calibrate` (its folder holds `CALIBRATION_FILE`, 04-07).

        Such a job measures the critic on stories of the model's own: it never draws an idea from the
        owner's bank.
        """
        return (self.job_dir / CALIBRATION_FILE).exists()

    def _attempts_data(self) -> dict[str, Any]:
        f = self.job_dir / "policy_attempts.json"
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def attempt(self) -> int:
        """How many times the policy gate has already sent this job back (0 on the first pass).

        The total over the three causes of `policy.regen` (idea, text, media; card story-robust S4): the
        file's `regenerations` stays that total, so the hotter prompts and the new seeds follow every one.
        """
        try:
            return int(self._attempts_data().get("regenerations", 0))
        except (TypeError, ValueError):
            return 0

    @property
    def generation(self) -> int:
        """Which pass of the text this job is on: regenerations plus idea redraws (0 on the first pass).

        A cached draft or memo is keyed on it. The same generation (a resume, a retry of an interrupted job)
        reuses what was saved; the next one (a regeneration restarts a stage, a redraw starts a new idea)
        makes the stage do its work again instead of handing back the text that just failed. A job folder
        from before this key has none: its drafts count as generation 0.
        """
        history = self._attempts_data().get("history", [])
        if not isinstance(history, list):
            history = []
        return self.attempt + sum(1 for h in history if isinstance(h, dict) and "idea" in h)

    def file(self, name: str) -> Path:
        """Path of `name` inside the job directory."""
        return self.job_dir / name

    def read_json(self, name: str) -> Any:
        """Read and parse a JSON file from the job directory."""
        return json.loads(read_text_retry(self.file(name)))

    def write_json(self, name: str, data: Any) -> Path:
        """Write `data` as pretty JSON into the job directory and return the path."""
        p = self.file(name)
        write_text_atomic(p, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return p

    def subdir(self, name: str) -> Path:
        """Create (if needed) and return a subdirectory of the job directory."""
        d = self.job_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d
