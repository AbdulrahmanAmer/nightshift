"""T15b (08a-09): where the time of a slow start goes.

F55: a Desktop shortcut start did not bring the engine up within 120 s and the second start worked, and no log
line says where the first one spent its time. The cause cannot be known from the code. These tests hold the
lines that would show it on the next occurrence: the engine's own start (how long its process had run when it
began to serve, and how long its set-up took) and the launcher's steps (how long PowerShell had run at each).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from ns_common.logging import NsLogger
from ns_common.paths import Paths
from ns_supervisor import app, pwsh, start_timing

ROOT = Path(__file__).resolve().parent.parent
COMMON = ROOT / "launchers" / "_common.ps1"


class Recorder:
    """Stands for NsLogger: keeps what is logged."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str, dict[str, Any]]] = []

    def info(self, event: str, msg: str = "", **data: Any) -> None:
        self.lines.append((event, msg, data))


def test_the_engine_says_how_long_its_process_had_run_and_where_the_set_up_went() -> None:
    clock = start_timing.StartClock(process_age_s=lambda: 7.5)
    clock.mark("setup")
    clock.mark("supervisor")
    rec = Recorder()
    start_timing.report(rec, clock)
    assert len(rec.lines) == 1
    event, msg, data = rec.lines[0]
    assert event == "engine_start_timing"
    assert data["before_serving_s"] == 7.5            # the interpreter, the imports, the lock, the gate
    assert set(data["steps_s"]) == {"setup", "supervisor"}
    assert all(v >= 0 for v in data["steps_s"].values())
    assert "7.5" in msg and "setup" in msg and "supervisor" in msg


def test_the_engine_start_time_is_real_for_this_process() -> None:
    age = start_timing.process_age_s()
    assert age is not None and 0 < age < 24 * 3600
    assert abs(age - (time.time() - psutil.Process().create_time())) < 5


def test_an_unreadable_process_age_is_said_not_invented() -> None:
    def broken() -> float:
        raise psutil.AccessDenied(1)

    rec = Recorder()
    start_timing.report(rec, start_timing.StartClock(process_age_s=broken))
    event, msg, data = rec.lines[0]
    assert data["before_serving_s"] is None and "unknown" in msg


def test_serving_logs_the_timing_line_once_the_supervisor_exists(tmp_path: Path) -> None:
    text = (ROOT / "ns_supervisor" / "app.py").read_text(encoding="utf-8")
    body = text[text.index("def _serve("):]
    body = body[: body.index("\n\n\n")]
    assert body.index("start_timing.StartClock(") < body.index("sup = Supervisor(")
    assert body.index("sup = Supervisor(") < body.index("start_timing.report(sup.log")
    assert app.start_timing is start_timing
    # and the log it writes is the engine's own, in the engine's format
    paths = Paths(tmp_path / "ns")
    paths.ensure()
    log = NsLogger("supervisor", paths.logs)
    start_timing.report(log, start_timing.StartClock(process_age_s=lambda: 1.0))
    written = "".join(p.read_text(encoding="utf-8") for p in paths.logs.glob("supervisor-*.jsonl"))
    assert "engine_start_timing" in written


LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} pid=\d+ (INFO|ERROR) (\S*) (.*)$")


def _run_launcher_steps(tmp_path: Path, body: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.chdir(tmp_path)         # (PowerShell caches its analysis under USERPROFILE: not the repo)
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    r = pwsh.run_powershell(f". '{COMMON}'\n{body}\n", env_extra={"NIGHTSHIFT_HOME": str(home)}, timeout_s=90)
    assert r.returncode == 0, r.stdout + r.stderr
    logs = sorted((home / "logs").glob("launch-*.log"))
    assert logs, r.stdout + r.stderr
    return logs[-1].read_text(encoding="utf-8").splitlines()


def test_a_launcher_line_says_how_long_powershell_had_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "Write-NsLaunchLog 'launcher' ('started ' + (Get-NsTimingWords))"
    lines = _run_launcher_steps(tmp_path, body, monkeypatch)
    assert len(lines) == 1
    m = LINE.match(lines[0])
    assert m, lines[0]
    found = re.search(r"this PowerShell began (\d+\.\d) s before", m.group(3))
    assert found, m.group(3)
    assert 0.0 <= float(found.group(1)) < 120


def test_the_age_is_in_tenths_of_a_second_and_grows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[math]::Max(0, 0.4) is Max(int, int): it rounded the age to whole seconds."""
    body = (
        "1..5 | ForEach-Object { Start-Sleep -Milliseconds 170; Write-NsLaunchLog 'age' (Get-NsTimingWords) }"
    )
    lines = _run_launcher_steps(tmp_path, body, monkeypatch)
    ages = [float(re.search(r"began (\d+\.\d) s", ln).group(1)) for ln in lines]    # type: ignore[union-attr]
    assert len(ages) == 5 and ages == sorted(ages), ages
    assert any(a != int(a) for a in ages), ages          # (five whole numbers by chance: one in 100,000)


def test_the_start_steps_carry_their_own_duration() -> None:
    text = COMMON.read_text(encoding="utf-8")
    gate = text[text.index("function Assert-NsVenvsFinished"): text.index("function Start-NsSupervisor")]
    assert "Stopwatch" in gate and "took " in gate
    waits = text[text.index("function Wait-NsSupervisor"): text.index("function Invoke-NsPost ")]
    assert "answers after ' + " in waits and "Get-NsTimingWords" in waits
    page = text[text.index("function Wait-NsPort"): text.index("function Get-NsJsonProp")]
    assert "answers after" in page
    service = text[text.index("function Start-NsDashboardService"): text.index("function Wait-NsPort")]
    assert "Write-NsLaunchLog 'dashboard'" in service and "after " in service
    for name in ("nightshift-dashboard.ps1", "nightshift-code.ps1"):
        launcher = (ROOT / "launchers" / name).read_text(encoding="utf-8")
        started = [ln for ln in launcher.splitlines() if "Write-NsLaunchLog 'launcher'" in ln]
        assert started and "Get-NsTimingWords" in started[0], name
    dashboard = (ROOT / "launchers" / "nightshift-dashboard.ps1").read_text(encoding="utf-8")
    window = [ln for ln in dashboard.splitlines() if "Write-NsLaunchLog 'window'" in ln]
    assert window and "Get-NsTimingWords" in window[0]
