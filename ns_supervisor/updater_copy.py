r"""C2: the update worker runs from a private copy of the supervisor venv, not from `venvs\supervisor`.

Why: the worker re-installs the app into `venvs\supervisor` (`uv pip install -e`). A worker started with that
venv's own `python.exe` has the venv's interpreter, its DLLs and its `.pyd` files open while uv removes and
rewrites files in the same folders (`Scripts\ns.exe`, and any dependency a release bumps). Windows refuses to
replace a file that a running program has open (WinError 5 or 32), so the re-sync failed with NS-E702 and the
rollback's own re-sync hit the same lock.

So the caller makes a copy of the venv under `<home>\run\updater\venv-<stamp>` and starts the worker with the
copy's `python.exe`. The copy's `pyvenv.cfg` still names the base interpreter, and its editable-install `.pth`
points at the app folder, so the worker imports the same code as before; no file under `venvs\` is open in it.
The copy cannot be deleted by its own worker, but a detached helper does it once the worker has exited after a
successful relaunch (`discard_own_copy`); if that did not happen the next update removes it, and uninstall
removes the whole `run` folder.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ns_common.logging import NsLogger
from ns_common.paths import Paths
from ns_common.psquote import ps_literal
from ns_common.singleton import AlreadyRunning, FileLock

COPY_PREFIX = "venv-"


def updater_root(paths: Paths) -> Path:
    """`<home>\\run\\updater`."""
    return paths.home / "run" / "updater"


def venv_python(venv: Path) -> Path:
    """`Scripts\\python.exe` of a venv folder."""
    return venv / "Scripts" / "python.exe"


def stage_worker_python(
    paths: Paths,
    *,
    stamp: str | None = None,
    copytree: Callable[..., object] = shutil.copytree,
    rmtree: Callable[..., object] = shutil.rmtree,
) -> Path | None:
    """Copy `venvs\\supervisor` to `run\\updater\\venv-<stamp>`; returns the copy's `python.exe`.

    Returns None when there is no supervisor venv or the copy failed (disk full, a file in use): the caller
    then starts the worker with its own interpreter, as before. Copies left by earlier updates are removed
    first (best effort; one that is still in use stays).
    """
    src = paths.venvs / "supervisor"
    if not venv_python(src).is_file():
        return None
    root = updater_root(paths)
    dest = root / (COPY_PREFIX + (stamp or datetime.now().strftime("%Y%m%d-%H%M%S")))
    try:
        root.mkdir(parents=True, exist_ok=True)
        for old in root.glob(COPY_PREFIX + "*"):
            rmtree(old, ignore_errors=True)
        copytree(src, dest)
    except OSError:                       # shutil.Error is an OSError too
        rmtree(dest, ignore_errors=True)
        return None
    return venv_python(dest)


def is_inside(path: Path | str, folder: Path) -> bool:
    """True when `path` is `folder` or below it (case-insensitive on Windows)."""
    try:
        Path(path).resolve().relative_to(folder.resolve())
    except (ValueError, OSError):
        return False
    return True


def own_copy(paths: Paths, python: str | None = None) -> Path | None:
    """The `venv-<stamp>` folder the interpreter `python` (default: this one) runs from, else None.

    None for a worker that runs from the real venv itself (the copy failed): nothing to delete then.
    """
    root = updater_root(paths)
    exe = Path(python or sys.executable)
    if not is_inside(exe, root):
        return None
    try:
        first = exe.resolve().relative_to(root.resolve()).parts[0]
    except (ValueError, OSError, IndexError):
        return None
    return root / first if first.startswith(COPY_PREFIX) else None


@dataclass
class Swept:
    """What `sweep` did: the folders removed, the ones that could not be (path and why), and why it did
    nothing at all (`skipped`, empty when it looked)."""

    removed: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)
    skipped: str = ""


def launch_lock(paths: Paths) -> FileLock:
    """`run\\update-launch.lock`: held by whoever is starting an update worker, from the look at the update
    lock to the moment the worker holds that lock itself (`update_job.launch`), and by a sweep while it
    removes copies. One lock for the steps that must not interleave: a second starter, or a sweep, that
    arrives in the middle waits (a starter) or does nothing (a sweep) instead of removing the copy the
    worker is about to run from (08a-08)."""
    return FileLock(paths.home / "run" / "update-launch.lock")


def stale_copies(paths: Paths, keep: Path | None = None) -> list[Path]:
    """The `venv-<stamp>` folders under `run\\updater`, but the one `keep` names."""
    root = updater_root(paths)
    try:
        found = sorted(p for p in root.glob(COPY_PREFIX + "*") if p.is_dir())
    except OSError:
        return []
    kept = keep.resolve() if keep is not None else None
    return [p for p in found if kept is None or p.resolve() != kept]


def _log(paths: Paths) -> NsLogger:
    return NsLogger("update", paths.logs)


def sweep(paths: Paths, *, keep: Path | None = None) -> Swept:
    """Remove the venv copies no update uses (each is 100 to 300 MB), and say what stayed and why.

    The helper that deletes a worker's copy after the worker ended (`discard_own_copy`) can fail, and a
    copy then lasted until the next update. This is the second way: the engine runs it at every start and
    `ns doctor` runs it. It does nothing while an update is starting (`launch_lock` is held) or running (the
    update lock is held: a worker runs from one of the copies), and never touches `keep` (the copy this
    process itself runs from) or anything that is not named `venv-*` in `run\\updater`. A copy that cannot be
    removed is named with the reason, in the result and in the update log."""
    done = Swept()
    if not stale_copies(paths, keep):
        return done
    from ns_supervisor import update_job

    lock = launch_lock(paths)
    try:
        lock.acquire()
    except AlreadyRunning:
        done.skipped = "an update is starting"
        return done
    except OSError as e:
        done.skipped = f"the launch lock cannot be taken ({e})"
        return done
    try:
        running = update_job.busy(paths)
        if running is not None:
            done.skipped = "an update is running"
            return done
        for folder in stale_copies(paths, keep):
            try:
                shutil.rmtree(folder)
            except OSError as e:
                with contextlib.suppress(OSError):
                    shutil.rmtree(folder, ignore_errors=True)       # what can go, goes
                if folder.exists():
                    done.left.append(f"{folder}: {e}")
                    continue
            done.removed.append(str(folder))
    finally:
        lock.release()
    log = _log(paths)
    for line in done.removed:
        log.info("updater_copy_removed", f"removed the old update copy {line}", folder=line)
    for line in done.left:
        log.warn("updater_copy_left", f"could not remove the old update copy {line}")
    return done


def start_sweep(paths: Paths) -> threading.Thread:
    """`sweep` in a daemon thread, started by the engine: it never delays the start, and whatever it raises
    is logged and tried again at the next start."""

    def work() -> None:
        try:
            sweep(paths, keep=own_copy(paths))
        except Exception as e:  # noqa: BLE001 - a clean-up never stops the engine
            _log(paths).warn("updater_copy_sweep_failed", f"{type(e).__name__}: {e}")

    thread = threading.Thread(target=work, name="updater-copy-sweep", daemon=True)
    thread.start()
    return thread


ROW = "old update copies"


def doctor_row(paths: Paths) -> tuple[str, bool, str]:
    """`ns doctor`, row "old update copies": removes what no update uses, and names what stays and why."""
    try:
        done = sweep(paths, keep=own_copy(paths))
    except Exception as e:  # noqa: BLE001 - a row must answer
        return (ROW, False, f"could not be checked ({type(e).__name__}: {e})")
    if done.left:
        stays = "; ".join(done.left)
        return (ROW, False, f"stay in {stays}. Close what uses them, delete the folder, or run this again.")
    if done.removed:
        return (ROW, True, f"removed {len(done.removed)} left by earlier updates")
    if done.skipped:
        return (ROW, True, f"not looked at now: {done.skipped}")
    return (ROW, True, "no old update copies")


def cleanup_script(
    folder: Path, pid: int, log: Path | None = None, *, tries: int = 60, pause_s: float = 2
) -> str:
    """PowerShell that waits for process `pid` to exit, then removes `folder` (retried: the files of a
    process that just ended can stay locked for a moment).

    What it does is written to `log` (the update's own log, appended to): "removed <folder>", or "could not
    remove <folder>: <the last error>". An error here used to be silenced, and a 97 MB copy stayed for weeks
    with nothing said why (08a-04). The script itself always ends with exit 0."""
    where = ps_literal(str(log)) if log is not None else "''"
    return "\n".join(
        [
            "$ErrorActionPreference = 'Continue'",
            f"$log = {where}",
            f"$t = {ps_literal(str(folder))}",
            "function Say($m) {",
            "    if (-not $log) { return }",
            "    try {",
            "        $line = (Get-Date).ToString('s') + ' updater copy: ' + $m + \"`r`n\"",
            "        $utf8 = New-Object System.Text.UTF8Encoding $false",
            "        [System.IO.File]::AppendAllText($log, $line, $utf8)",
            "    } catch { $null = $_ }",
            "}",
            f"Wait-Process -Id {int(pid)} -Timeout 300 -ErrorAction SilentlyContinue",
            f"if (Get-Process -Id {int(pid)} -ErrorAction SilentlyContinue) {{",
            f"    Say ('the update process {int(pid)} still runs after 300 s; ' + $t + ' stays')",
            "    exit 0",
            "}",
            "$err = ''",
            f"for ($i = 0; $i -lt {int(tries)}; $i++) {{",
            "    if (-not (Test-Path -LiteralPath $t)) { break }",
            "    try { Remove-Item -LiteralPath $t -Recurse -Force -ErrorAction Stop } "
            "catch { $err = $_.Exception.Message }",
            f"    if (Test-Path -LiteralPath $t) {{ Start-Sleep -Milliseconds {int(pause_s * 1000)} }}",
            "}",
            "if (Test-Path -LiteralPath $t) { Say ('could not remove ' + $t + ': ' + $err) } "
            "else { Say ('removed ' + $t) }",
            "exit 0",
        ]
    )


def discard_own_copy(
    paths: Paths,
    *,
    spawn: Callable[..., int],
    pid: int | None = None,
    python: str | None = None,
    log: Path | None = None,
) -> Path | None:
    """After a successful relaunch: start a detached helper that deletes the venv copy this worker runs from.

    A process cannot delete its own interpreter, so the helper waits for this worker (`pid`) to exit first.
    `spawn(argv, cwd=...)` starts it detached (`update_job.spawn_detached`). Returns the folder it will
    delete, or None when this worker does not run from a copy. A failure to start the helper is not fatal:
    the next update removes the copy, as before.
    """
    folder = own_copy(paths, python)
    if folder is None:
        return None
    script = cleanup_script(folder, pid if pid is not None else os.getpid(), log)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden"]
    argv += ["-EncodedCommand", encoded]
    try:
        spawn(argv, cwd=paths.home if paths.home.is_dir() else folder.parent)
    except OSError:
        return None
    return folder
