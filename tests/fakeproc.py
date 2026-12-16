"""A stand-in for `subprocess.Popen` made from a stand-in for `subprocess.run`: setup's runner starts its
programs with Popen (it must be able to end them), the rest of the product with run."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Any

import pytest


class DoneProc:
    """A process that has already ended with `result`."""

    pid = 0

    def __init__(self, result: subprocess.CompletedProcess[Any]) -> None:
        self.returncode = result.returncode
        self._out = (result.stdout, result.stderr)

    def communicate(self, *_a: Any, **_kw: Any) -> tuple[Any, Any]:
        return self._out

    def poll(self) -> int:
        return self.returncode


def starts_nothing(m: pytest.MonkeyPatch, run: Callable[..., Any]) -> None:
    """Every start of a program, by run or by Popen, goes to `run`; nothing is started."""
    m.setattr(subprocess, "run", run)
    m.setattr(subprocess, "Popen", lambda argv, *a, **kw: DoneProc(run(argv, *a, **kw)))
