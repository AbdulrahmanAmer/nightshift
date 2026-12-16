"""T15b: which nights and jobs run now, asked of the one record of them, and how one is ended.

The record is `ns_studio.ownership` (`data/owners/<id>.json` and `<id>.lock`): the studio takes the OS lock of
a run or a job for as long as it works and the system drops it with the process, so "live" there is never a
guess from the age of a row. This module asks that record (`running`) and nothing else; it keeps no list of
its own.

Two callers, two rules (card T15b, 08a-03 and 10b-04):

* an update or rollback stops the engine, and the engine's stop ends what a running job needs (the model,
  the voice). It never goes on under a running job: `update_refusal` is the sentence that refuses it, naming
  the work, and nothing has been changed when it is said.
* Stop All, asked by a person, says what it will end (`describe`) and that the work is kept, then `end`s it.
  A killed run or job leaves what a killed process always leaves (a record with no holder), which `recover`
  closes at the next start of the engine, the studio or the night, offering Retry from the stage it reached.

A process is ended only when it is the one that took the work: the pid the record names must have been
started no later than the record's own time (plus `ownership.PID_START_SLACK_S`). A pid that was reused
since belongs to another program and is left alone (it is reported as not ended).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psutil

from ns_common.paths import Paths
from ns_studio import ownership

#: How long `end` waits, after the processes were ended, for the system to drop their locks.
END_WAIT_S = 15.0


@dataclass(frozen=True)
class Work:
    """A night's run or a job that a live process holds now."""

    id: str
    kind: str                       # "run" or "job"
    origin: str
    channel: str
    fmt: str
    pid: int | None
    started_at: datetime | None
    #: the jobs a run holds (job id, channel), from the run's own record
    jobs: tuple[tuple[str, str], ...] = ()

    def __str__(self) -> str:
        at = f", started {self.started_at.astimezone().strftime('%H:%M')}" if self.started_at else ""
        if self.kind == "run":
            inside = "".join(f" (job {j}, channel {c})" if c else f" (job {j})" for j, c in self.jobs)
            what = "the night's run" if self.origin == "daily" else "run"
            return f"{what} {self.id}{at}{inside}"
        where = f" of channel {self.channel}" if self.channel else ""
        return f"job {self.id}{where}{at}"


@dataclass
class Ended:
    """What `end` did: a line for each, and the ones that are still running."""

    lines: list[str] = field(default_factory=list)
    not_ended: list[str] = field(default_factory=list)


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _pid(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def running(paths: Paths) -> list[Work]:
    """Every run and job with a live holder now (`ownership.liveness`), oldest first. A job that belongs to
    a live run is listed inside that run, not twice."""
    live: list[dict[str, Any]] = []
    for rec in ownership.list_records(paths):
        if rec.get("state") not in ownership.OPEN_STATES:
            continue
        if ownership.liveness(paths, str(rec["id"]), rec) == "live":
            live.append(rec)
    inside = {
        str(j.get("job_id"))
        for r in live if r.get("kind") == "run"
        for j in r.get("jobs") or [] if isinstance(j, dict)
    }
    out: list[Work] = []
    for rec in live:
        kind = str(rec.get("kind") or "job")
        if kind == "job" and str(rec["id"]) in inside:
            continue
        jobs = tuple(
            (str(j.get("job_id")), str(j.get("channel") or ""))
            for j in rec.get("jobs") or [] if isinstance(j, dict) and j.get("job_id")
        )
        out.append(Work(
            id=str(rec["id"]), kind=kind, origin=str(rec.get("origin") or ""),
            channel=str(rec.get("channel") or ""), fmt=str(rec.get("fmt") or ""),
            pid=_pid(rec.get("pid")), started_at=_when(rec.get("started_at") or rec.get("announced_at")),
            jobs=jobs if kind == "run" else (),
        ))
    return out


def describe(works: list[Work]) -> str:
    """The work in words, for the owner: "job X of channel Y, started 03:02; the night's run ..."."""
    return "; ".join(str(w) for w in works)


def update_refusal(paths: Paths) -> str | None:
    """The sentence that refuses an update or rollback while work runs, or None when none does."""
    works = running(paths)
    if not works:
        return None
    noun = "is" if len(works) == 1 else "are"
    return (
        f"{describe(works)} {noun} running. An update stops Nightshift, which would end it. Nothing was "
        "changed. Wait for it to finish, or stop it first with Nightshift - Stop All (the work done so far "
        "is kept and continues from where it stopped), then update again."
    )


def _ours(work: Work, family: set[int]) -> psutil.Process | str:
    """The process that took `work`, or the reason it cannot be told from another program."""
    if work.pid is None:
        return "its record names no process"
    if work.pid in family:
        return "it is the process that is stopping Nightshift"
    try:
        proc = psutil.Process(work.pid)
        created = proc.create_time()
    except psutil.NoSuchProcess:
        return "its process is gone"
    except psutil.Error as e:
        return f"its process cannot be read ({type(e).__name__})"
    if work.started_at is not None and created > work.started_at.timestamp() + ownership.PID_START_SLACK_S:
        return f"process {work.pid} was started after this work began, so it is another program"
    return proc


def end(
    paths: Paths,
    works: list[Work],
    *,
    family: set[int] | None = None,
    wait_s: float = END_WAIT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> Ended:
    """End each run or job by its recorded process (and what that process started), then wait until the
    system has dropped its lock. Never raises for a process."""
    out = Ended()
    mine = set(family or ())
    ended: list[Work] = []
    for work in works:
        found = _ours(work, mine)
        if isinstance(found, str):
            if found == "its process is gone":
                continue
            out.not_ended.append(f"{work} ({found})")
            continue
        try:
            victims = [*found.children(recursive=True), found]
        except psutil.Error:
            victims = [found]
        for proc in victims:
            try:
                proc.kill()
            except psutil.NoSuchProcess:
                continue
            except psutil.Error as e:
                out.not_ended.append(f"{work} (process {proc.pid}: {type(e).__name__})")
                break
        else:
            ended.append(work)
    deadline = time.monotonic() + wait_s
    pending = list(ended)
    while pending:
        pending = [w for w in pending if ownership.liveness(paths, w.id) == "live"]
        if not pending or time.monotonic() >= deadline:
            break
        sleep(0.25)
    for work in ended:
        if work in pending:
            out.not_ended.append(f"{work} (it still holds its work {round(wait_s)} s after it was ended)")
        else:
            out.lines.append(f"Ended {work}.")
    return out
