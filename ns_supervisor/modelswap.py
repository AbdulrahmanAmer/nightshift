"""T09: move an existing install to the story model of this version, and say when that is still to do.

The story model is data (`manifest.json`, `ns_common.story_model`); an update brings a new manifest, and
nothing else ever wrote `runtime.json`'s `llama.model_path`, so an install stayed on the former model and
its nights were refused for the "missing" new one (08a-01). `adopt` is the one step that moves it: download
(resumed, checked by SHA256), then `runtime.json` in one write. Who runs it:

* an update, from the new program's `ns verify --quick` (`cli._adopt_model`): the only code of the new
  version that every updater in the field runs, the ones that know nothing of this step included, and it
  runs after they took their settings copy. A new model that does not pass the check is undone with the
  program by that copy, and `ns update --rollback` goes back the same way;
* `ns models get language`, when the download could not be had during the update;
* setup over an existing install has its own route (s03 downloads, s06 switches and tunes) with the same two
  rules: `modelmarks.former_model` (is a swap owed) and `runtime_cfg.use_model` (what is written).

A swap that cannot be done now (no internet, no room) stops nothing: the former model stays in use, its file
is the one every check reads (`verify_downloads.plan_for_install`), and `ns doctor`, the night's note and
the update's result say what is owed. The former model's file is never deleted here: the way back needs it.

Interleavings. Two runs at once (the Dashboard and an update): the second does not start
(`run/model-swap.lock`). `runtime.json` changed during the download, which can take an hour: it is read
again right before the one write, and one that no longer names the former model is left alone. Killed while
downloading: `runtime.json` still names the former model; the next run goes on. Killed between the file and
the write: the same, and the swap stays owed because it was written down (`llama.model`) before the download
began.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ns_common import story_model
from ns_common.atomic import read_text_retry, write_text_atomic
from ns_common.config import load_runtime, save_runtime
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import ModelProfile
from ns_common.paths import Paths
from ns_common.singleton import AlreadyRunning, FileLock
from ns_common.sizes import size_text

if TYPE_CHECKING:
    from installer.stage2.downloader import DownloadItem, PlanResult

#: What is left free on the drive beyond the download: a swap must not take a night's working room.
SPARE_BYTES = 5 * 1024**3
COMMAND = "ns models get language"
NONE, MOVED, OWED = "none", "moved", "owed"


@dataclass(frozen=True)
class Swap:
    """What `adopt` did: `NONE` (the install is on this version's model), `MOVED`, or `OWED` (still on the
    former one, and why); `said` is the sentence for the owner."""

    state: str
    said: str = ""
    code: str = ""          # the error code of an owed swap


def record_file(paths: Paths) -> Path:
    """`run/model-swap.json`: the last swap (or why it is owed) and the model every older record was made
    with (`first`: `ns_studio.ledger` reads it)."""
    return story_model.swap_record(paths.home)


def read_record(paths: Paths) -> dict[str, Any]:
    try:
        data = json.loads(read_text_retry(record_file(paths)))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_record(paths: Paths, swap: Swap, former: str, new: str) -> None:
    """For `adopt`, and for setup (`runtime_cfg.ensure_baseline`)."""
    data = read_record(paths)
    if swap.state == MOVED:
        data.setdefault("first", former)
    data |= {"at": datetime.now(UTC).isoformat(timespec="seconds"), "state": swap.state, "said": swap.said,
             "from": former, "to": new}  # fmt: skip
    record_file(paths).parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(record_file(paths), json.dumps(data, indent=2) + "\n")


def result_since(paths: Paths, since: float) -> Swap:
    """The swap an update's check just made or could not make (`since`: when the check was started)."""
    try:
        if record_file(paths).stat().st_mtime < since - 1:
            return Swap(NONE)
    except OSError:
        return Swap(NONE)
    data = read_record(paths)
    return Swap(str(data.get("state") or NONE), str(data.get("said") or ""))


def _size(path: Path) -> str:
    try:
        return f" ({size_text(path.stat().st_size)})"
    except OSError:
        return ""


def owed_sentence(paths: Paths, app: Path) -> str:
    """What is owed, for `ns doctor` and the morning note; "" when the install is on this version's model."""
    from installer.stage2 import verify_downloads as vd

    owed = vd.owed_model(paths, app)
    if owed is None:
        return ""
    former, entry = owed
    size = f" ({size_text(entry.bytes)})" if entry.bytes else ""
    return (f"This version's story model is {story_model.file_name(entry)}{size}; this install still uses "
            f"{former.name}. Run '{COMMAND}' to download the new one and switch to it.")


def _to_fetch(items: list[DownloadItem]) -> int:
    """The bytes still to come (what a stopped download left is kept)."""
    from installer.stage2 import downloader

    left = 0
    for i in items:
        part = downloader._part(Path(i.dest))
        left += max(0, (i.size or 0) - (part.stat().st_size if part.is_file() else 0))
    return left


def adopt(
    paths: Paths,
    app: Path,
    say: Callable[[str], None],
    *,
    run_plan: Callable[..., PlanResult] | None = None,
    free: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
    log: NsLogger | None = None,
) -> Swap:
    """Download this version's story model and point `runtime.json` at it (see the module). Never raises for
    a download that cannot be had: the former model stays in use. `NsError` only for a `runtime.json` that
    cannot be read or written."""
    from installer.stage2 import verify_downloads as vd

    lg = log or NsLogger("models", paths.logs, echo=False)
    lock = FileLock(paths.home / "run" / "model-swap.lock")
    try:
        lock.acquire()
    except AlreadyRunning:
        return Swap(OWED, "Another Nightshift program is changing the story model already.", "NS-E705")
    try:
        owed = vd.owed_model(paths, app)
        if owed is None:
            return Swap(NONE)
        former, entry = owed
        swap = _adopt(paths, former, entry, say, run_plan, free, lg)
        if swap.state != NONE:
            write_record(paths, swap, former.name, story_model.file_name(entry))
        return swap
    finally:
        lock.release()


def _adopt(
    paths: Paths, former: Path, entry: Any, say: Callable[[str], None],
    run_plan: Callable[..., PlanResult] | None, free: Callable[[Path], int], lg: NsLogger,
) -> Swap:  # fmt: skip
    from installer.stage2 import downloader
    from installer.stage2.runtime_cfg import use_model
    from ns_supervisor import fitmigrate, services
    from ns_supervisor.models_get import EchoReporter

    name = story_model.file_name(entry)
    stays = f"This install still uses {former.name}. Run '{COMMAND}' to go on."
    paths.models_llm.mkdir(parents=True, exist_ok=True)
    todo = [i for i in downloader.language_items(entry, paths.models_llm) if not downloader.is_done(i)]
    need = _to_fetch(todo)
    if todo and free(paths.models_llm) < need + SPARE_BYTES:
        lg.warn("model_swap_owed", "no room", need=need, code="NS-E104")
        return Swap(OWED, f"There is no room for this version's story model {name}: it needs "
                          f"{size_text(need)} and {size_text(SPARE_BYTES)} to spare. {stays}", "NS-E104")
    rt = load_runtime(paths)
    if rt.llama.model is None or rt.llama.model.file != former.name:
        # written down first: with the new file in place nothing else would tell that this install was on the
        # former one by Nightshift's choice (`modelmarks.former_model`). These are the defaults: no change.
        rt.llama.model = ModelProfile(file=Path(rt.llama.model_path).name)
        save_runtime(paths, rt)
    if todo:
        say(f"This version has another story model: downloading {name} ({size_text(need)}).")
        try:
            (run_plan or downloader.run_plan)(todo, reporter=EchoReporter(say), log=lg, say=say)
        except NsError as e:
            lg.warn("model_swap_owed", e.detail, code=e.code)
            said = f"This version's story model {name} could not be downloaded ({e}). {stays}"
            return Swap(OWED, said, e.code)
    rt = load_runtime(paths)        # again: the download can take an hour
    if os.path.normcase(Path(rt.llama.model_path)) != os.path.normcase(former):
        lg.info("model_swap_not_needed", "runtime.json names another model now", model=rt.llama.model_path)
        return Swap(NONE)
    use_model(rt, entry, paths.models_llm)
    if "--fit" in services.llama_caps(paths, paths.bin_llama / "llama-server.exe"):
        rt, _ = fitmigrate.moved(paths, rt)     # what an engine start did once for the former model
    save_runtime(paths, rt)
    lg.info("model_swapped", f"{former.name} -> {name}", flags=rt.llama.flags.model_dump())
    return Swap(MOVED, f"The story model is {name} now (it was {former.name}). The former file"
                       f"{_size(former)} stays in models\\llm: ns update --rollback needs it. Delete it by "
                       "hand to free space when you will not go back.")
