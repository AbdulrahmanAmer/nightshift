"""Where the time of an engine start goes (08a-09).

F55: a Desktop shortcut start did not bring the engine up within 120 s, a second start worked, and no log line
says where the first one spent its time. The cause cannot be known from the code (the launcher's own log did
not exist yet that day). What this module adds is the one line that would show it on the next occurrence: how
long the engine's process had already run when it began to serve (the interpreter, the imports, the lock, the
start check of the Python environments: all before the engine's own log has a line) and how long each step of
its set-up took. The launcher's log has the other half (`launchers\\_common.ps1`, `Get-NsTimingWords`).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import psutil


def process_age_s() -> float | None:
    """Seconds since this process was created, or None when the system does not say."""
    try:
        return round(max(0.0, time.time() - psutil.Process().create_time()), 1)
    except (psutil.Error, OSError, ValueError):
        return None


class StartClock:
    """Started where the engine begins to serve; `mark(step)` notes how long that step took since the last."""

    def __init__(self, *, process_age_s: Callable[[], float | None] = process_age_s) -> None:
        try:
            self.before_serving_s = process_age_s()
        except (psutil.Error, OSError, ValueError):
            self.before_serving_s = None
        self._last = time.monotonic()
        self.steps_s: dict[str, float] = {}

    def mark(self, step: str) -> None:
        now = time.monotonic()
        self.steps_s[step] = round(now - self._last, 2)
        self._last = now


def report(log: Any, clock: StartClock) -> None:
    """One `engine_start_timing` line in the engine's log. Never raises."""
    try:
        before = clock.before_serving_s
        steps = ", ".join(f"{name} {secs} s" for name, secs in clock.steps_s.items())
        head = f"the engine's process had run {before} s when it began to serve" if before is not None else (
            "how long the engine's process had run when it began to serve is unknown"
        )
        log.info(
            "engine_start_timing", f"{head}; set-up: {steps}" if steps else head,
            before_serving_s=before, steps_s=dict(clock.steps_s),
        )
    except Exception:  # noqa: BLE001 - a timing line is never a reason for the engine not to start
        return
