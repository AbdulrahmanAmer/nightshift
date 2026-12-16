"""Subprocess access for the installer (component C1).

Steps never call ``subprocess`` themselves: they go through a ``Runner`` so CI can replace it with the
scripted ``FakeRunner`` from ``simulate``. ``tag`` names the logical command (for example ``ns tune``) and
``meta`` carries structured arguments for the fake; the real runner ignores both.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ns_common.avblock import blocked_hint, is_blocked_error
from ns_common.testguard import refuse_machine_writes, refuse_task_scheduler
from ns_supervisor.childenv import window_flags


#: How often a running command is looked at for Stop and for its time limit.
POLL_S = 0.25
#: How long the output of a killed command is waited for (its pipes close when the tree is gone).
DRAIN_S = 5.0


def kill_tree(proc: subprocess.Popen[str]) -> None:
    """End ``proc`` and everything it started (llama-server of ``ns verify``, for one).

    Only the tree below a process this runner started: ``taskkill /T`` walks the children of that pid, which
    stays reserved while ``proc`` is not waited for. Elsewhere (CI on another system) the process group the
    command was started in is killed.
    """
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20, check=False,
                creationflags=window_flags(),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


@dataclass(frozen=True)
class RunResult:
    """Outcome of a command: exit code and captured text (empty when output was not captured)."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """True when the exit code is 0."""
        return self.returncode == 0

    @property
    def text(self) -> str:
        """stdout and stderr joined."""
        return (self.stdout + "\n" + self.stderr).strip()


class Runner(Protocol):
    """Runs one external command."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        capture: bool = True,
        tag: str = "",
        meta: Mapping[str, str] | None = None,
    ) -> RunResult:
        """Run ``argv``; never raises for a non-zero exit (see ``RunResult``)."""
        ...


class SubprocessRunner:
    """The real runner. ``capture=False`` lets the child write straight to the terminal.

    A child never opens a console window of its own: in setup's console it shares that console (what it
    prints with ``capture=False`` is seen there, as before); started by a process that has no console (the
    engine's first-start reach) it gets ``CREATE_NO_WINDOW`` (``ns_supervisor.childenv.window_flags``).

    With ``bridge=True`` (the wizard talks JSON lines on its own stdout and reads commands from its stdin)
    children get no stdin and write to this process's stderr instead, so they cannot corrupt the stream.
    """

    def __init__(self, *, bridge: bool = False, stop: threading.Event | None = None) -> None:
        self.bridge = bridge
        self.stop = stop

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        capture: bool = True,
        tag: str = "",
        meta: Mapping[str, str] | None = None,
    ) -> RunResult:
        """Run ``argv`` without a shell. Exit code 127: not found, 124: timeout.

        A timeout or Stop (``stop`` is set) ends the command and every process it started, then returns 124
        (timeout) or raises ``SetupStopped``: ``subprocess.run`` kills only the direct child, and on Windows
        waits for a grandchild that still holds the output pipe (10a-09, 10a-13).
        """
        full_env = {**os.environ, **(env or {})}
        extra: dict[str, object] = {}
        if self.bridge:
            extra["stdin"] = subprocess.DEVNULL
            if not capture:
                extra["stdout"] = sys.stderr
                extra["stderr"] = sys.stderr
        refuse_task_scheduler(list(argv))   # a test run never reaches the real Task Scheduler,
        refuse_machine_writes(list(argv))   # nor the registry, the user's environment, a UAC prompt
        if capture:
            extra["stdout"] = subprocess.PIPE
            extra["stderr"] = subprocess.PIPE
        if sys.platform != "win32":
            extra["start_new_session"] = True       # a process group of its own, for kill_tree
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            proc = subprocess.Popen(
                list(argv),
                cwd=str(cwd) if cwd else None,
                env=full_env,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=window_flags(),
                **extra,  # type: ignore[arg-type]
            )
        except FileNotFoundError as e:
            return RunResult(127, "", str(e))
        except OSError as e:
            if is_blocked_error(e):         # Smart App Control / antivirus refused to start the program
                return RunResult(126, "", f"{blocked_hint(argv[0], e)} ({e})")
            raise
        try:
            while True:
                wait = POLL_S if deadline is None else max(0.0, min(POLL_S, deadline - time.monotonic()))
                try:
                    out, err = proc.communicate(timeout=wait)
                    return RunResult(proc.returncode, out or "", err or "")
                except subprocess.TimeoutExpired:
                    pass
                if self.stop is not None and self.stop.is_set():
                    self._end(proc)
                    from installer.stage2.bridge import SetupStopped
                    raise SetupStopped()
                if deadline is not None and time.monotonic() >= deadline:
                    out, err = self._end(proc)
                    return RunResult(124, out, (err + "\n" if err else "") + f"timed out after {timeout} s")
        except BaseException:
            if proc.poll() is None:
                self._end(proc)         # Ctrl+C, SetupStopped: nothing is left running
            raise

    @staticmethod
    def _end(proc: subprocess.Popen[str]) -> tuple[str, str]:
        """Kill the tree of ``proc`` and collect what it wrote; never waits on a pipe for more than DRAIN_S."""
        kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=DRAIN_S)
        except subprocess.TimeoutExpired:
            return "", ""
        return out or "", err or ""
