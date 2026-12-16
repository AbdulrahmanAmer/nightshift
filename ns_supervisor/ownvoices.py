"""`ns verify --voices` (and a step of the full `ns verify`): the owner's own voices, proven before a job
needs one (T11, 06-03 and 10a-01).

A fresh install has no designed or cloned voice, so nothing ever loaded their models. This makes one of each
for the test, has it say two lines by the route a job uses (one batch), listens to them with the install's
speech recognition, and removes it again. The clone is made from the built-in narrator's speech: it proves the
cloning model and the route, not how well a real person is imitated.

Every row is a part that works or does not (no limit): a voice that cannot be made, makes no sound or says
something else is a failed row. Only a design model that was never downloaded is not one: it is optional.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import GateCheck, Runtime
from ns_common.paths import Paths
from ns_common.spoken import share_said, was_said
from ns_common.tts_client import TtsClient, TtsItem
from ns_common.tts_timeout import save_rtf
from ns_common.voice_files import CHECK_PREFIX
from ns_supervisor import check_names as names
from ns_supervisor.childenv import child_env, window_flags

if TYPE_CHECKING:
    from ns_supervisor.verify import Controller

OWNER = "verify"
NARRATOR = "Ryan"
DESCRIPTION = "A calm, warm narrator with a low voice who speaks slowly and clearly."
LINES = (  # the first two of `verify.RATE_SENTENCES`
    "The rain had stopped by the time the last train left the station.",
    "Nobody on the platform noticed the man with the grey umbrella.",
)
HEAR_TIMEOUT_S = 900.0  # on the processor: the model's load and three short recordings
Heard = Callable[[Paths, list[Path]], list[str]]


def heard_in_studio(paths: Paths, wavs: list[Path]) -> list[str]:
    """What speech recognition hears in each of `wavs`: `studio voice heard`, which takes the card itself."""
    py = paths.venvs / "studio" / "Scripts" / "python.exe"
    if not py.exists():
        raise NsError("NS-E202", f"studio venv missing: {py}")
    cmd = [str(py), "-m", "ns_studio.cli", "voice", "heard", *map(str, wavs)]
    env = child_env({"NIGHTSHIFT_HOME": str(paths.home), "PYTHONUTF8": "1"})
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=HEAR_TIMEOUT_S, check=False, env=env,
                           creationflags=window_flags())  # fmt: skip
        said = json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as e:
        raise NsError("NS-E202", f"speech recognition gave no answer: {type(e).__name__}: {e}") from e
    if not isinstance(said, list) or len(said) != len(wavs):
        tail = " | ".join((r.stderr or r.stdout).strip().splitlines()[-3:])
        raise NsError("NS-E202", f"speech recognition failed: {tail}")
    return [str(s) for s in said]


def _remove(paths: Paths) -> None:
    for left in paths.models_tts_voices.glob(f"{CHECK_PREFIX}*"):
        shutil.rmtree(left, ignore_errors=True)


def _row(mode: str, passed: bool, log: str, value: Any = None) -> GateCheck:
    return GateCheck(name=f"{names.VOICES_PREFIX}{mode}", passed=passed, value=value, log=log)


def report_path(paths: Paths) -> Path:
    """`logs\\verify-voices.json`: what `ns verify --voices` found, for setup and the diagnostics."""
    return paths.logs / "verify-voices.json"


def check(
    paths: Paths, rt: Runtime, ctl: Controller, say: Callable[[str], None] | None = None, *,
    hear: Heard = heard_in_studio, measure: bool = False,
) -> list[GateCheck]:
    """The rows `voices.preset`, `voices.design` and `voices.clone`; tolerant like `run_verify`.

    `measure` also stores the speaking speed (06-06): the full run has measured it itself by now, while
    setup's `--quick` run has not.
    """
    from ns_supervisor.verify import RATE_SENTENCES, speaking_rate, tts_engine_kind

    tell = say or (lambda line: None)
    log = NsLogger("verify", paths.logs)
    rows: list[GateCheck] = []
    spoke: dict[str, tuple[float, list[Path]]] = {}

    def attempt(mode: str, make: Callable[[str], None] | None, lines: tuple[str, ...], tmp: Path) -> None:
        """Make the voice of `mode` (None: the built-in narrator) and have it say `lines` in one batch."""
        name = f"{CHECK_PREFIX}{mode}" if make else NARRATOR
        t0 = time.perf_counter()
        try:
            if make is not None:
                tell(f"making a {mode} voice for the test ...")
                make(name)
            tell(f"speaking two lines with the {mode} voice ...")
            items = [TtsItem(f"{mode}-{k}", text, name) for k, text in enumerate(lines)]
            batch = client.speak_batch_stamped(items, tmp)
        except Exception as err:  # tolerant by design: one voice failing must not hide the others
            e = err if isinstance(err, NsError) else NsError("NS-E310", f"{type(err).__name__}: {err}")
            if mode == "design" and e.code == "NS-E314":
                rows.append(_row(mode, True, "the voice design model is not downloaded (it is optional)",
                                 "not installed"))  # fmt: skip
                return
            log.warn("own_voice_failed", mode=mode, code=e.code, detail=e.detail)
            rows.append(_row(mode, False, f"the {mode} voice did not speak: {e} | Hint: {e.definition.hint}"))
            return
        spoke[mode] = (round(time.perf_counter() - t0, 1), [f.path for f in batch.files[: len(LINES)]])
        rate = speaking_rate(batch.stamps)
        if measure and mode == "preset" and rate is not None:
            save_rtf(paths, rate[0], quick=True)  # what every later time limit of a voice is made from

    with tempfile.TemporaryDirectory(prefix="ns-voices-") as td:
        tmp = Path(td)
        try:
            endpoint = ctl.acquire("tts", OWNER, timeout_s=600)
        except NsError as e:
            return [_row("preset", False, f"the voice service did not start: {e}")]
        client = TtsClient(endpoint.base_url)
        try:
            _remove(paths)  # left by a run that was killed
            fake = rt.dev_mode or tts_engine_kind(endpoint.base_url) == "fake"
            attempt("preset", None, RATE_SENTENCES if measure else LINES, tmp)
            attempt("design", lambda name: client.design(name, DESCRIPTION), LINES, tmp)
            if "preset" in spoke:
                sample = spoke["preset"][1][0]
                attempt("clone", lambda name: client.clone(name, sample, LINES[0]), LINES, tmp)
        finally:
            _remove(paths)
            client.client.close()
            try:
                ctl.release("tts", OWNER)
            except NsError as e:
                log.warn("release_failed", service="tts", detail=e.detail)
        wavs = [w for _s, files in spoke.values() for w in files]
        if fake:
            return rows + [_row(m, True, "a fake voice: its words are not checked", s)
                           for m, (s, _f) in spoke.items()]  # fmt: skip
        tell("listening to what was said ...")
        try:
            texts = hear(paths, wavs) if wavs else []
        except NsError as e:
            return rows + [_row(m, False, f"the {m} voice made a sound, but its words could not be checked: "
                                          f"{e.detail}") for m in spoke]  # fmt: skip
        for mode, (secs, files) in spoke.items():
            got = " ".join(texts[wavs.index(f)] for f in files)
            want = " ".join(LINES)
            ok = was_said(want, got)
            heard = f"{share_said(want, got):.0%} of the words were heard"
            rows.append(_row(mode, ok, f"said its two lines ({heard})" if ok else
                             f"the {mode} voice did not say its two lines ({heard}): {got[:200]!r}", secs))
    return rows
