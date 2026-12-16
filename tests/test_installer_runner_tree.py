"""10a-09 / 10a-13: a timeout or Stop ends the whole process tree setup started, and only that tree.

Real processes: a child that starts a grandchild (as `ns verify` starts llama-server), run through the real
SubprocessRunner. The grandchild sleeps 25 s: a runner that kills only its direct child either leaves it
alive or waits for it, so both the elapsed time and the pid are checked.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from installer.stage2.bridge import SetupStopped
from installer.stage2.runner import SubprocessRunner

PARENT = """\
import pathlib, subprocess, sys, time
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"])
pathlib.Path(sys.argv[1]).write_text(str(g.pid))
print("parent started", flush=True)
time.sleep(25)
"""


def _wait_for(path: Path, seconds: float = 10.0) -> int:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if path.is_file() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError("the grandchild never started")


def _gone(pid: int, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not psutil.pid_exists(pid):
            return True
        time.sleep(0.1)
    return not psutil.pid_exists(pid)


@pytest.fixture
def tree(tmp_path: Path):
    script = tmp_path / "parent.py"
    script.write_text(PARENT)
    pidfile = tmp_path / "grandchild.pid"
    yield [sys.executable, str(script), str(pidfile)], pidfile
    if pidfile.is_file() and pidfile.read_text().strip():      # never leave a process behind
        try:
            psutil.Process(int(pidfile.read_text())).kill()
        except psutil.Error:
            pass


def test_a_timeout_ends_the_children_of_the_child_too(tree):
    argv, pidfile = tree
    t0 = time.monotonic()
    res = SubprocessRunner().run(argv, timeout=2)
    elapsed = time.monotonic() - t0
    assert res.returncode == 124 and "timed out" in res.stderr
    assert elapsed < 12, f"the runner waited {elapsed:.0f} s for a grandchild that holds the pipe"
    assert _gone(int(pidfile.read_text())), "the grandchild of the timed-out tool is still running"


def test_stop_ends_the_tool_and_its_children_and_raises_setup_stopped(tree):
    argv, pidfile = tree
    stop = threading.Event()
    threading.Timer(1.5, stop.set).start()
    t0 = time.monotonic()
    with pytest.raises(SetupStopped):
        SubprocessRunner(stop=stop).run(argv, timeout=60)
    assert time.monotonic() - t0 < 12
    assert _gone(_wait_for(pidfile)), "the grandchild of the stopped tool is still running"


def test_a_process_setup_did_not_start_is_left_alone(tree, tmp_path: Path):
    argv, pidfile = tree
    bystander = psutil.Popen([sys.executable, "-c", "import time; time.sleep(25)"])
    try:
        SubprocessRunner().run(argv, timeout=2)
        assert bystander.is_running() and bystander.status() != psutil.STATUS_ZOMBIE
    finally:
        bystander.kill()
        bystander.wait(5)


def test_a_normal_run_still_returns_its_output_and_exit_code():
    res = SubprocessRunner(stop=threading.Event()).run(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
        timeout=30)
    assert (res.returncode, res.stdout.strip(), res.stderr.strip()) == (3, "out", "err")


def test_the_window_killing_its_setup_process_ends_the_tools_below_it_too(tree):
    from installer.stage2.web.engine import EngineProcess

    argv, pidfile = tree
    engine = EngineProcess(argv, env=dict(__import__("os").environ), cwd=pidfile.parent,
                           on_event=lambda e: None, on_line=lambda t: None, on_exit=lambda c: None)
    engine.start()
    try:
        grandchild = _wait_for(pidfile)
        engine.kill()
        assert _gone(grandchild), "the tool below the killed setup process is still running"
    finally:
        engine.kill()
