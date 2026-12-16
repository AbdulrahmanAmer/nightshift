"""08b-12: FFmpeg or ffprobe that does not finish is an NS-E401 that says so, not a bare `TimeoutExpired`
(which the job runner turned into the generic NS-E327), and ffprobe has a time limit at all.

No FFmpeg is started: `subprocess.run` is replaced, and the programs are named through the environment.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from ns_common import ffmpeg as ff
from ns_common.errors import NsError


def _hangs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kw)
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 0)

    monkeypatch.setenv("NS_FFMPEG", "ffmpeg-stand-in")
    monkeypatch.setenv("NS_FFPROBE", "ffprobe-stand-in")
    monkeypatch.setattr(ff.subprocess, "run", fake)
    return seen


def test_an_ffmpeg_that_does_not_finish_is_ns_e401(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen = _hangs(monkeypatch)
    with pytest.raises(NsError) as ei:
        ff.run(["-i", str(tmp_path / "in.mp4"), str(tmp_path / "out.mp4")], timeout_s=7)
    assert ei.value.code == "NS-E401" and "7" in str(ei.value) and "did not finish" in str(ei.value)
    assert seen[0]["timeout"] == 7


def test_an_ffprobe_that_does_not_finish_is_ns_e401_and_has_a_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen = _hangs(monkeypatch)
    with pytest.raises(NsError) as ei:
        ff.probe(tmp_path / "in.mp4")
    assert ei.value.code == "NS-E401" and "did not finish" in str(ei.value)
    assert isinstance(seen[0].get("timeout"), int | float) and seen[0]["timeout"] > 0
