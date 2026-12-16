"""T15b (10b-04): Stop All reads what `ns stop` did, says it, and closes windows only after a good stop.

The shortcut's script runs as the shortcut runs it (`powershell -File`, Enter sent to the pause) against a
home made in a temporary folder. `ns.exe` there is a real executable compiled for the test: it prints the
text in FAKE_NS_SAY and exits with FAKE_NS_EXIT, so the script meets a real exit code. The dashboard window
is a sleeping process recorded in `run\\apphost-dashboard.json`, as the window host records itself.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ns_supervisor import pwsh

LAUNCHERS = Path(__file__).resolve().parents[1] / "launchers"
pytestmark = pytest.mark.skipif(pwsh.find_powershell() is None, reason="powershell not on PATH")

FAKE_NS = (
    "public static class P { public static int Main(string[] a) {"
    " System.Console.WriteLine(System.Environment.GetEnvironmentVariable(\"FAKE_NS_SAY\"));"
    " return int.Parse(System.Environment.GetEnvironmentVariable(\"FAKE_NS_EXIT\") ?? \"0\"); } }"
)


@pytest.fixture(scope="module")
def fake_ns(tmp_path_factory: pytest.TempPathFactory) -> Path:
    exe = tmp_path_factory.mktemp("fake_ns") / "ns.exe"
    ps = pwsh.find_powershell()
    assert ps is not None
    built = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command",
         f"Add-Type -TypeDefinition '{FAKE_NS}' -OutputAssembly '{exe}' -OutputType ConsoleApplication"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert built.returncode == 0 and exe.is_file(), built.stdout + built.stderr
    return exe


def make_home(tmp_path: Path, fake_ns: Path) -> Path:
    home = tmp_path / "home"
    launchers = home / "app" / "launchers"
    launchers.mkdir(parents=True)
    for name in ("stop-all.ps1", "_common.ps1"):
        shutil.copy(LAUNCHERS / name, launchers / name)
    (home / "config").mkdir()
    (home / "config" / "runtime.json").write_text("{}", encoding="utf-8")
    scripts = home / "venvs" / "supervisor" / "Scripts"
    scripts.mkdir(parents=True)
    shutil.copy(fake_ns, scripts / "ns.exe")
    return home


def run_stop_all(home: Path, *, say: str, code: int) -> subprocess.CompletedProcess[str]:
    ps = pwsh.find_powershell()
    assert ps is not None
    script = home / "app" / "launchers" / "stop-all.ps1"
    env = {**os.environ, "NIGHTSHIFT_HOME": str(home), "FAKE_NS_SAY": say, "FAKE_NS_EXIT": str(code)}
    return subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        input="\n", capture_output=True, text=True, timeout=120, env=env, check=False,
    )


class Window:
    """A process standing in for the dashboard window host, recorded as the host records itself."""

    def __init__(self, home: Path) -> None:
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        (home / "run").mkdir(exist_ok=True)
        self.record = home / "run" / "apphost-dashboard.json"
        self.record.write_text(json.dumps({"pid": self.proc.pid, "hwnd": 0}), encoding="utf-8")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def end(self) -> None:
        if self.alive():
            self.proc.kill()
        self.proc.wait(timeout=30)


def test_a_good_stop_is_said_and_then_the_windows_are_closed(tmp_path: Path, fake_ns: Path) -> None:
    home = make_home(tmp_path, fake_ns)
    window = Window(home)
    try:
        r = run_stop_all(home, say="The engine is not running.", code=0)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Nightshift is stopped" in r.stdout, r.stdout
        deadline = time.monotonic() + 20
        while window.alive() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not window.alive(), "the window was left open after a good stop"
        assert not window.record.exists()
    finally:
        window.end()


def test_a_failed_stop_is_shown_exits_with_an_error_and_leaves_the_windows_alone(
    tmp_path: Path, fake_ns: Path
) -> None:
    home = make_home(tmp_path, fake_ns)
    window = Window(home)
    try:
        said = "Still running, and could not be ended: llama-server.exe (process 7)."
        r = run_stop_all(home, say=said, code=1)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "llama-server.exe (process 7)" in r.stdout          # what ns said is on the screen
        assert "NOT stopped" in r.stdout, r.stdout                 # and the script says it in a plain line
        assert "Nightshift is stopped" not in r.stdout
        time.sleep(1.0)
        assert window.alive() and window.record.exists(), "a window was closed although the stop failed"
        log = "\n".join(p.read_text(encoding="utf-8") for p in (home / "logs").glob("launch-*.log"))
        assert "stop-all.ps1" in log and "exit 1" in log
    finally:
        window.end()


def test_a_stop_all_without_the_tool_says_so(tmp_path: Path, fake_ns: Path) -> None:
    home = make_home(tmp_path, fake_ns)
    (home / "venvs" / "supervisor" / "Scripts" / "ns.exe").unlink()
    r = run_stop_all(home, say="", code=0)
    assert r.returncode == 1 and "not installed" in r.stdout, r.stdout + r.stderr
