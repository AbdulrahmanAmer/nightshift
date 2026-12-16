"""T15b (08a-03, 10b-04): an update never stops a running night or job, and Stop All says what it ends.

Every job here is held by a real process (`ns_studio.ownership.hold_job` in a child interpreter, the way the
studio holds it), found through the same records the studio and the dashboard read. Each child is ended by
its recorded pid when the test ends, whatever happened.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil
import pytest
from typer.testing import CliRunner

from ns_common.config import save_runtime
from ns_common.errors import NsError
from ns_common.models import Runtime
from ns_common.paths import Paths
from ns_studio import ownership
from ns_supervisor import cli, control, running_work, stopping, update_job

HOLDER = (
    "import sys, time; from pathlib import Path; from ns_common.paths import Paths; "
    "from ns_studio import ownership; "
    "cm = ownership.hold_job(Paths(Path(sys.argv[1])), sys.argv[2], origin=sys.argv[3], channel=sys.argv[4], "
    "fmt='shorts_only'); cm.__enter__(); print('held', flush=True); time.sleep(600)"
)
assert "\n" not in HOLDER
runner = CliRunner()


class Holder:
    """A child process that holds the job `job_id` of `paths`' home."""

    def __init__(self, paths: Paths, job_id: str, origin: str = "manual", channel: str = "c1") -> None:
        self.paths, self.job_id = paths, job_id
        self.popen = subprocess.Popen(
            [sys.executable, "-c", HOLDER, str(paths.home), job_id, origin, channel],
            stdout=subprocess.PIPE, text=True,
        )
        assert self.popen.stdout is not None
        assert self.popen.stdout.readline().strip() == "held"

    @property
    def pid(self) -> int:
        rec = ownership.read_record(self.paths, self.job_id) or {}
        return int(rec["pid"])

    def alive(self) -> bool:
        return psutil.pid_exists(self.pid) and psutil.Process(self.pid).status() != psutil.STATUS_ZOMBIE

    def end(self) -> None:
        rec = ownership.read_record(self.paths, self.job_id) or {}
        pid = rec.get("pid")
        for number in (pid, self.popen.pid):
            if number and psutil.pid_exists(number):
                try:
                    psutil.Process(number).kill()
                except psutil.Error:
                    pass
        self.popen.wait(timeout=30)


@pytest.fixture
def paths(tmp_path: Path, closed_port: int) -> Paths:
    """A home whose engine is down (a port of its own, never the real 8099)."""
    p = Paths(tmp_path / "ns")
    p.ensure()
    rt = Runtime.default("gpu")
    rt.supervisor_port = closed_port
    save_runtime(p, rt)
    return p


@pytest.fixture
def holders() -> Iterator[list[Holder]]:
    made: list[Holder] = []
    yield made
    for h in made:
        h.end()


def hold(paths: Paths, made: list[Holder], job_id: str, **kw: Any) -> Holder:
    h = Holder(paths, job_id, **kw)
    made.append(h)
    return h


def write_dead_record(paths: Paths, job_id: str, state: str) -> None:
    ownership.write_record(
        paths, job_id, kind="job", state=state, pid=999999, started_at="2026-01-01T00:00:00+00:00",
        origin="manual", channel="c1", fmt="shorts_only",
    )


# ------------------------------------------------------------------------------------------- what runs
def test_a_job_held_by_a_process_is_running_work(paths: Paths, holders: list[Holder]) -> None:
    h = hold(paths, holders, "job-20261216-aaaa", channel="news")
    found = running_work.running(paths)
    assert [w.id for w in found] == ["job-20261216-aaaa"]
    assert found[0].pid == h.pid and found[0].channel == "news" and found[0].kind == "job"
    words = running_work.describe(found)
    assert "job-20261216-aaaa" in words and "news" in words


def test_work_that_ended_or_died_is_not_running(paths: Paths) -> None:
    write_dead_record(paths, "job-done", "done")
    write_dead_record(paths, "job-failed", "failed")
    write_dead_record(paths, "job-killed", "running")       # no process holds its lock: dead, not running
    assert running_work.running(paths) == []
    assert running_work.update_refusal(paths) is None


def test_a_job_that_was_killed_stops_being_running_work(paths: Paths, holders: list[Holder]) -> None:
    h = hold(paths, holders, "job-1")
    assert running_work.running(paths)
    h.end()
    assert running_work.running(paths) == []


# ------------------------------------------------------------------------------------------- update (08a-03)
def test_the_update_refuses_while_a_job_runs_and_names_it(paths: Paths, holders: list[Holder]) -> None:
    hold(paths, holders, "job-20261216-bbbb", channel="news")
    why = running_work.update_refusal(paths)
    assert why is not None
    assert "job-20261216-bbbb" in why and "news" in why
    assert "nothing was changed" in why.lower()


def test_ns_update_exits_with_an_error_and_starts_no_worker_while_a_job_runs(
    paths: Paths, holders: list[Holder], monkeypatch: pytest.MonkeyPatch
) -> None:
    hold(paths, holders, "job-20261216-cccc")
    started: list[Any] = []
    monkeypatch.setattr(update_job, "launch", lambda *a, **k: started.append(a) or (1, paths.logs / "x.log"))
    r = runner.invoke(cli.app, ["update", "--github", "--detach"], env={"NIGHTSHIFT_HOME": str(paths.home)})
    assert r.exit_code != 0, r.output
    assert started == [], "a worker was started under a running job"
    assert "NS-E706" in r.output and "job-20261216-cccc" in r.output


def test_a_job_that_began_after_the_command_looked_still_stops_the_update_before_the_engine(
    paths: Paths, holders: list[Holder], monkeypatch: pytest.MonkeyPatch
) -> None:
    hold(paths, holders, "job-20261216-dddd")
    asked: list[Any] = []
    monkeypatch.setattr(control, "stop", lambda *a, **k: asked.append(a) or [])
    with pytest.raises(NsError) as e:
        cli._stop_engine(paths)
    assert e.value.code == "NS-E706" and "job-20261216-dddd" in e.value.detail
    assert asked == [], "the engine was asked to stop under a running job"


def test_without_work_the_update_stops_the_engine_as_before(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[Any] = []
    monkeypatch.setattr(control, "stop", lambda *a, **k: asked.append(a) or ["done"])
    cli._stop_engine(paths)
    assert len(asked) == 1


# ------------------------------------------------------------------------------------- Stop All (10b-04)
def test_stop_all_says_what_it_ends_that_the_work_is_kept_and_ends_it(
    paths: Paths, holders: list[Holder]
) -> None:
    h = hold(paths, holders, "job-20261216-eeee", channel="news")
    r = runner.invoke(cli.app, ["stop"], env={"NIGHTSHIFT_HOME": str(paths.home)})
    assert r.exit_code == 0, r.output
    assert "job-20261216-eeee" in r.output and "kept" in r.output
    deadline = time.monotonic() + 15
    while h.alive() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not h.alive()
    # what it leaves is what a killed job always leaves: a record `recover` closes, so Retry continues it
    assert ownership.liveness(paths, "job-20261216-eeee") == "dead"


def test_stop_all_never_ends_a_process_that_only_has_the_recorded_number(
    paths: Paths, holders: list[Holder]
) -> None:
    """The record says pid P, but the process now at P was started after the work began: a reused number."""
    hold(paths, holders, "job-20261216-ffff")
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        time.sleep(0.5)
        old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        ownership.write_record(paths, "job-20261216-ffff", pid=stranger.pid, started_at=old)
        found = running_work.running(paths)
        done = running_work.end(paths, found)
        assert psutil.pid_exists(stranger.pid) and stranger.poll() is None, "an unrelated process was ended"
        assert done.not_ended and "job-20261216-ffff" in done.not_ended[0]
    finally:
        stranger.kill()
        stranger.wait(timeout=30)
        ownership.write_record(paths, "job-20261216-ffff", pid=None)


def test_stop_all_exits_with_an_error_when_something_could_not_be_ended(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = stopping.Stopped(not_ended=["python.exe (process 5, the engine)"])
    monkeypatch.setattr(stopping, "stop_nightshift", lambda *a, **k: result)
    monkeypatch.setattr(stopping, "engine_lives", lambda p: True)
    r = runner.invoke(cli.app, ["stop"], env={"NIGHTSHIFT_HOME": str(paths.home)})
    assert r.exit_code != 0, r.output
    assert "could not be ended" in r.output


def test_stop_all_succeeds_with_nothing_running(paths: Paths) -> None:
    r = runner.invoke(cli.app, ["stop"], env={"NIGHTSHIFT_HOME": str(paths.home)})
    assert r.exit_code == 0, r.output
    assert "not running" in r.output


def test_a_record_file_is_json(paths: Paths) -> None:        # guards the helper used above
    write_dead_record(paths, "job-x", "done")
    assert json.loads(ownership.record_path(paths, "job-x").read_text(encoding="utf-8"))["id"] == "job-x"
