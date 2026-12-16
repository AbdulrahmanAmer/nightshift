"""T15b (08a-05, code side): what could stop a scheduled night on a real install, and what `ns doctor` says.

Nothing here asks Task Scheduler or the power settings of this PC: the task is a `TaskState`, Windows' words
are canned text. The night itself (S4U, the card, the keys) is proven only on the PC.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from ns_common.paths import Paths
from ns_supervisor import doctor, schedule


def b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


READ_OUT = "\n".join([
    "state: Ready",
    "start: 2026-11-09T03:00:00",
    "logon: S4U",
    "limit: PT6H",
    "settings: wake=True catch_up=True battery_start=True battery_stop=False",
    "workdir64: " + b64(r"C:\Nightshift-home"),
    "args64: " + b64('/d /s /c "set "NIGHTSHIFT_HOME=C:\\Nightshift-home" && ..."'),
])


def test_the_read_script_asks_for_the_settings_a_night_needs() -> None:
    script = schedule.build_read_script()
    for needle in ("WakeToRun", "StartWhenAvailable", "DisallowStartIfOnBatteries", "StopIfGoingOnBatteries",
                   "WorkingDirectory"):
        assert needle in script, needle


def test_the_settings_are_read_from_what_windows_printed() -> None:
    task = schedule.parse_task_state(READ_OUT)
    assert task is not None
    assert task.wake is True and task.catch_up is True and task.runs_on_battery is True
    assert task.workdir == r"C:\Nightshift-home"
    assert task.logon == "S4U" and task.interactive is False


def test_a_setting_that_is_off_is_read_as_off() -> None:
    out = READ_OUT.replace("wake=True catch_up=True battery_start=True battery_stop=False",
                           "wake=False catch_up=False battery_start=False battery_stop=True")
    task = schedule.parse_task_state(out)
    assert task is not None
    assert task.wake is False and task.catch_up is False and task.runs_on_battery is False


def test_a_task_read_without_settings_says_not_known() -> None:
    dropped = ("settings:", "workdir64:")
    out = "\n".join(line for line in READ_OUT.splitlines() if not line.startswith(dropped))
    task = schedule.parse_task_state(out)
    assert task is not None
    assert (task.wake, task.catch_up, task.runs_on_battery, task.workdir) == (None, None, None, None)


AC_ON = "    Current AC Power Setting Index: 0x00000001\n    Current DC Power Setting Index: 0x00000001\n"


@pytest.mark.parametrize("text, expected", [
    (AC_ON, (1, 1)),
    ("Current AC Power Setting Index: 0x00000000\nCurrent DC Power Setting Index: 0x00000002\n", (0, 2)),
    ("Current AC Power Setting Index: 0x00000001\n", (1, None)),      # a desktop: no battery line
    ("Invalid Parameters -- try \"/?\" for help\n", (None, None)),
    ("", (None, None)),
])
def test_the_wake_timer_setting_is_read_from_powercfg_text(
    text: str, expected: tuple[int | None, int | None]
) -> None:
    assert doctor.parse_wake_timers(text) == expected


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    p = Paths(tmp_path / "home")
    p.ensure()
    return p


def task_for(paths: Paths, **change: object) -> schedule.TaskState:
    base: dict[str, object] = dict(
        enabled=True, run_time="03:00", interactive=False, home=str(paths.home), stub=True, logon="S4U",
        limit_s=21600, wake=True, catch_up=True, runs_on_battery=True, workdir=str(paths.home),
    )
    base.update(change)
    return schedule.TaskState(**base)  # type: ignore[arg-type]


def row(paths: Paths, task: schedule.TaskState | None, wake: tuple[int | None, int | None] = (1, 1)) -> str:
    name, ok, text = doctor.task_settings_row(paths, read=lambda: task, wake_timers=lambda: wake)
    assert name == doctor.SETTINGS_ROW and ok is True
    return text


def test_a_good_task_on_a_good_plan_has_no_warning(paths: Paths) -> None:
    text = row(paths, task_for(paths))
    assert not text.startswith(doctor.WARN) and "wakes the PC" in text and "signed out" in text


def test_no_task_is_not_a_warning(paths: Paths) -> None:
    text = row(paths, None)
    assert not text.startswith(doctor.WARN) and "no nightly task" in text


@pytest.mark.parametrize("change, words", [
    ({"wake": False}, "does not wake the PC"),
    ({"catch_up": False}, "start it missed"),
    ({"runs_on_battery": False}, "battery"),
    ({"interactive": True, "logon": "Interactive"}, "only while you are signed in"),
    ({"enabled": False}, "switched off"),
    ({"workdir": r"C:\Nightshift-home\app"}, "working folder"),
])
def test_each_setting_that_can_stop_a_night_is_said(
    paths: Paths, change: dict[str, object], words: str
) -> None:
    text = row(paths, task_for(paths, **change))
    assert text.startswith(doctor.WARN), text
    assert words in text, text


def test_a_power_plan_that_disables_wake_timers_is_said_with_the_way_back(paths: Paths) -> None:
    text = row(paths, task_for(paths), wake=(0, 1))
    assert text.startswith(doctor.WARN)
    assert "Allow wake timers" in text and "plugged in" in text and "Power Options" in text


def test_the_battery_setting_of_the_plan_is_named_as_battery(paths: Paths) -> None:
    text = row(paths, task_for(paths), wake=(1, 0))
    assert text.startswith(doctor.WARN) and "on battery" in text


def test_important_only_is_said_but_not_called_a_fault(paths: Paths) -> None:
    text = row(paths, task_for(paths), wake=(2, 2))
    assert "Important Wake Timers Only" in text and "not verified" in text


def test_a_wake_setting_that_could_not_be_read_is_said_not_assumed(paths: Paths) -> None:
    text = row(paths, task_for(paths), wake=(None, None))
    assert "could not be read" in text


def test_several_problems_are_all_listed(paths: Paths) -> None:
    text = row(paths, task_for(paths, wake=False, catch_up=False))
    assert "does not wake the PC" in text and "start it missed" in text


def test_a_test_run_does_not_ask_windows(paths: Paths) -> None:
    name, ok, text = doctor.task_settings_row(paths)
    assert name == doctor.SETTINGS_ROW and ok and "not read" in text


def test_the_row_is_part_of_the_doctor() -> None:
    body = (Path(doctor.__file__)).read_text(encoding="utf-8")
    assert "rows.append(task_settings_row(paths))" in body
