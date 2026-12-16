"""T15b (08a-04, 08a-08): the update worker's private venv copy is removed, or says why not, and two updates
that start together never take the copy of the other.

08a-04: a copy of 97 MB stayed under `run\\updater` for weeks and nothing said why: the helper that removes it
ran with every error silenced. Now the helper writes what it did to the update's log, and every start of the
engine (and `ns doctor`) removes the copies no update uses.

08a-08: `ns update` looked at the update lock (`busy`), then `stage_worker_python` removed EVERY `venv-*`
folder, then the worker took the lock a moment later. A second `ns update` that looked in that gap removed the
first worker's copy under it. The steps of that interleaving, each of which can happen between two of the
others: A looks (free), B looks (free), A removes old copies and copies, B removes old copies (A's included)
and copies, A starts its worker on a copy that is gone. The fix is one lock around look, copy and start, held
until the worker holds the update lock itself (`updater_copy.launch_lock`); the test slows the copy of the
first launch so the second really arrives in the middle of it.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ns_common.errors import NsError
from ns_common.paths import Paths
from ns_supervisor import pwsh, update_job, updater_copy

needs_powershell = pytest.mark.skipif(pwsh.find_powershell() is None, reason="powershell not on PATH")

#: A worker stand-in: takes the update lock `delay` seconds after it started, holds it `hold` seconds.
WORKER = (
    "import sys, time; from pathlib import Path; from ns_common.singleton import FileLock; "
    "time.sleep(float(sys.argv[2])); lock = FileLock(Path(sys.argv[1])); lock.acquire(); "
    "print('held', flush=True); time.sleep(float(sys.argv[3]))"
)
assert "\n" not in WORKER


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(tmp_path / "ns")
    py = p.venvs / "supervisor" / "Scripts" / "python.exe"
    py.parent.mkdir(parents=True)
    py.write_bytes(b"x")
    (p.venvs / "supervisor" / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    p.logs.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def children() -> Iterator[list[subprocess.Popen[str]]]:
    made: list[subprocess.Popen[str]] = []
    yield made
    for c in made:
        if c.poll() is None:
            c.kill()
        c.wait(timeout=30)


def copy_of(paths: Paths, stamp: str) -> Path:
    return updater_copy.updater_root(paths) / f"venv-{stamp}"


def worker_spawner(paths: Paths, children: list[subprocess.Popen[str]], *, delay: float, hold: float) -> Any:
    def spawn(argv: list[str], *, cwd: Path) -> int:
        child = subprocess.Popen(
            [sys.executable, "-c", WORKER, str(update_job.update_lock(paths).path), str(delay), str(hold)],
            stdout=subprocess.PIPE, text=True,
        )
        children.append(child)
        return child.pid

    return spawn


# ------------------------------------------------------------------------------------------- 08a-08
def test_a_second_launch_in_the_middle_of_the_first_never_takes_its_copy(
    paths: Paths, children: list[subprocess.Popen[str]]
) -> None:
    inside_copy = threading.Event()

    def slow_copytree(src: Path, dest: Path) -> Path:
        inside_copy.set()
        time.sleep(1.0)                                  # the slowed step: B arrives while A is copying
        return Path(shutil.copytree(src, dest))

    def stage_a(p: Paths) -> Path | None:
        return updater_copy.stage_worker_python(p, stamp="a", copytree=slow_copytree)

    def stage_b(p: Paths) -> Path | None:
        return updater_copy.stage_worker_python(p, stamp="b")

    first: dict[str, Any] = {}

    def launch_a() -> None:
        try:
            first["result"] = update_job.launch(
                paths, ["--github"], wait_pid=None, stage=stage_a,
                spawn=worker_spawner(paths, children, delay=1.5, hold=6.0),
            )
        except BaseException as e:  # noqa: BLE001 - reported by the assertion below
            first["error"] = e

    a = threading.Thread(target=launch_a)
    a.start()
    assert inside_copy.wait(30)
    with pytest.raises(NsError) as refused:
        update_job.launch(
            paths, ["--github"], wait_pid=None, stage=stage_b,
            spawn=worker_spawner(paths, children, delay=0.0, hold=1.0),
        )
    a.join(60)
    assert refused.value.code == "NS-E705"
    assert "error" not in first, first
    assert (copy_of(paths, "a") / "Scripts" / "python.exe").is_file(), "the first worker's copy was taken"
    assert not copy_of(paths, "b").exists()
    assert len(children) == 1, "a second worker was started"


def test_a_launch_that_finds_an_update_running_stages_and_starts_nothing(
    paths: Paths, children: list[subprocess.Popen[str]]
) -> None:
    held = subprocess.Popen(
        [sys.executable, "-c", WORKER, str(update_job.update_lock(paths).path), "0", "20"],
        stdout=subprocess.PIPE, text=True,
    )
    children.append(held)
    assert held.stdout is not None and held.stdout.readline().strip() == "held"
    staged: list[Path] = []
    with pytest.raises(NsError) as refused:
        update_job.launch(
            paths, ["--github"], wait_pid=None, stage=lambda p: staged.append(p.home) or None,
            spawn=worker_spawner(paths, children, delay=0.0, hold=1.0),
        )
    assert refused.value.code == "NS-E705" and staged == [] and len(children) == 1


def test_the_launch_lock_is_free_again_once_the_worker_holds_the_update_lock(
    paths: Paths, children: list[subprocess.Popen[str]]
) -> None:
    pid, _log = update_job.launch(
        paths, ["--github"], wait_pid=None, stage=lambda p: None,
        spawn=worker_spawner(paths, children, delay=0.5, hold=3.0),
    )
    assert pid == children[0].pid
    assert update_job.busy(paths) is not None, "launch returned before the worker held the update lock"
    probe = updater_copy.launch_lock(paths)
    probe.acquire()                                      # not held any more
    probe.release()


# ------------------------------------------------------------------------------------------- 08a-04
def test_the_sweep_removes_every_stale_copy_and_nothing_else(paths: Paths) -> None:
    root = updater_copy.updater_root(paths)
    for stamp in ("20261112-224323", "20261113-010101"):
        (copy_of(paths, stamp) / "Lib").mkdir(parents=True)
        (copy_of(paths, stamp) / "Lib" / "x.py").write_text("x", encoding="utf-8")
    (root / "notes").mkdir()
    (root / "notes" / "keep.txt").write_text("not a venv copy", encoding="utf-8")
    done = updater_copy.sweep(paths)
    assert sorted(Path(p).name for p in done.removed) == ["venv-20261112-224323", "venv-20261113-010101"]
    assert done.left == [] and done.skipped == ""
    assert [p.name for p in root.iterdir()] == ["notes"]


def test_the_sweep_keeps_the_copy_that_runs_now(paths: Paths) -> None:
    (copy_of(paths, "mine") / "Scripts").mkdir(parents=True)
    (copy_of(paths, "old") / "Scripts").mkdir(parents=True)
    updater_copy.sweep(paths, keep=copy_of(paths, "mine"))
    assert copy_of(paths, "mine").is_dir() and not copy_of(paths, "old").exists()


def test_the_sweep_does_nothing_while_an_update_runs(
    paths: Paths, children: list[subprocess.Popen[str]]
) -> None:
    (copy_of(paths, "worker") / "Scripts").mkdir(parents=True)
    held = subprocess.Popen(
        [sys.executable, "-c", WORKER, str(update_job.update_lock(paths).path), "0", "20"],
        stdout=subprocess.PIPE, text=True,
    )
    children.append(held)
    assert held.stdout is not None and held.stdout.readline().strip() == "held"
    done = updater_copy.sweep(paths)
    assert done.removed == [] and "update" in done.skipped
    assert copy_of(paths, "worker").is_dir(), "the running worker's copy was removed"


def test_the_sweep_does_nothing_while_an_update_is_starting(paths: Paths) -> None:
    (copy_of(paths, "starting") / "Scripts").mkdir(parents=True)
    lock = updater_copy.launch_lock(paths)
    lock.acquire()
    try:
        done = updater_copy.sweep(paths)
    finally:
        lock.release()
    assert done.removed == [] and "starting" in done.skipped
    assert copy_of(paths, "starting").is_dir()


def test_a_copy_that_cannot_be_removed_is_named_with_the_reason(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    (copy_of(paths, "stuck") / "Scripts").mkdir(parents=True)

    def refuse(path: Any, *a: Any, **k: Any) -> None:
        raise PermissionError(5, "Access is denied", str(path))

    monkeypatch.setattr(updater_copy.shutil, "rmtree", refuse)
    done = updater_copy.sweep(paths)
    assert done.removed == [] and len(done.left) == 1
    assert "venv-stuck" in done.left[0] and "Access is denied" in done.left[0]
    log = "\n".join(f.read_text(encoding="utf-8") for f in paths.logs.glob("update-*.jsonl"))
    assert "venv-stuck" in log, "a copy that stays is not in the update log"


def test_the_engine_start_sweeps_in_a_thread_that_ends(paths: Paths) -> None:
    (copy_of(paths, "old") / "Scripts").mkdir(parents=True)
    thread = updater_copy.start_sweep(paths)
    thread.join(60)
    assert not thread.is_alive() and not copy_of(paths, "old").exists()


def test_doctor_says_when_a_copy_stays(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> None:
    label, ok, detail = updater_copy.doctor_row(paths)
    assert ok and "no old" in detail, (label, detail)
    (copy_of(paths, "stuck") / "Scripts").mkdir(parents=True)

    def in_use(*a: Any, **k: Any) -> None:
        raise OSError("in use")

    monkeypatch.setattr(updater_copy.shutil, "rmtree", in_use)
    label, ok, detail = updater_copy.doctor_row(paths)
    assert not ok and "venv-stuck" in detail and "in use" in detail


@needs_powershell
def test_the_cleanup_helper_writes_what_it_did_to_the_update_log(tmp_path: Path) -> None:
    gone = tmp_path / "run" / "updater" / "venv-1"
    (gone / "Lib").mkdir(parents=True)
    (gone / "Lib" / "x.txt").write_text("x", encoding="utf-8")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    log = tmp_path / "logs" / "update-1.log"
    log.parent.mkdir()
    log.write_text("earlier line\n", encoding="utf-8")
    r = pwsh.run_powershell(updater_copy.cleanup_script(gone, dead.pid, log), timeout_s=120)
    assert r.returncode == 0, r.stdout + r.stderr
    text = log.read_text(encoding="utf-8")
    assert not gone.exists() and "earlier line" in text and "removed" in text and "venv-1" in text


@needs_powershell
def test_the_cleanup_helper_logs_why_a_folder_could_not_be_removed(tmp_path: Path) -> None:
    gone = tmp_path / "run" / "updater" / "venv-2"
    (gone / "Lib").mkdir(parents=True)
    held = gone / "Lib" / "in_use.txt"
    held.write_text("x", encoding="utf-8")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    log = tmp_path / "logs" / "update-2.log"
    log.parent.mkdir()
    with held.open("rb"):                    # open without delete sharing: Windows refuses to remove it
        r = pwsh.run_powershell(
            updater_copy.cleanup_script(gone, dead.pid, log, tries=2, pause_s=0.2), timeout_s=120
        )
    assert r.returncode == 0, r.stdout + r.stderr
    text = log.read_text(encoding="utf-8")
    assert gone.exists() and "could not remove" in text and "venv-2" in text, text


def test_the_worker_hands_its_log_to_the_cleanup_helper(paths: Paths) -> None:
    exe = copy_of(paths, "w") / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    started: list[list[str]] = []
    log = paths.logs / "update-9.log"
    updater_copy.discard_own_copy(
        paths, spawn=lambda argv, **kw: started.append(argv) or 1, pid=5, python=str(exe), log=log
    )
    import base64

    script = base64.b64decode(started[0][-1]).decode("utf-16-le")
    assert str(log) in script
