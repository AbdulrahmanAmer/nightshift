"""`Status.test_mode`: a dashboard that does not run everything for real says so on every page."""

from __future__ import annotations

from pathlib import Path

import pytest

from ns_common import devmode
from ns_common.config import save_runtime
from ns_common.models import Runtime, Status
from ns_common.paths import Paths


def home(tmp_path: Path, *, bench: bool = False, **over: object) -> Paths:
    paths = Paths(tmp_path / "ns")
    save_runtime(paths, Runtime.default("gpu").model_copy(update=over))
    if bench:
        (paths.home / devmode.BENCH_FILE).write_text("{}", encoding="utf-8")
    return paths


def test_a_real_install_has_no_label(tmp_path: Path):
    assert devmode.test_mode(home(tmp_path), fake_services=False) is None


@pytest.mark.parametrize(("over", "fake", "label", "words"), [
    ({}, True, "Fake engines", "No story model"),
    ({"dev_mode": True}, False, "Fake engines", "No story model"),
    ({"bench": True}, False, "Test copy", "real models"),
    ({"bench": True, "fake_footage": True}, False, "Test copy", "placeholder"),
    ({"fake_footage": True}, False, "Placeholder footage", "placeholder"),
])
def test_the_label_names_what_is_not_real(tmp_path: Path, over: dict, fake: bool, label: str, words: str):
    mode = devmode.test_mode(home(tmp_path, **over), fake_services=fake)
    assert mode is not None and mode["label"] == label and words in mode["detail"]


def test_a_fake_voice_is_named(tmp_path: Path):
    rt = Runtime.default("gpu")
    paths = home(tmp_path, tts=rt.tts.model_copy(update={"engine": "fake"}))
    mode = devmode.test_mode(paths, fake_services=False)
    assert mode is not None and mode["label"] == "Fake voice"


def test_the_status_answer_carries_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closed_port: int):
    from ns_dashboard.handlers import Dashboard, build_state

    paths = home(tmp_path, supervisor_port=closed_port)
    monkeypatch.setenv("NIGHTSHIFT_HOME", str(paths.home))
    paths.ensure()
    status = Dashboard(build_state(paths, fake_services=True)).engine.status()
    assert status["test_mode"]["label"] == "Fake engines"
    Status.model_validate(status)


def test_a_call_that_does_not_get_through_never_switches_to_sample_data():
    src = (Path(__file__).resolve().parents[1] / "ns_dashboard/ui/src/lib/api.ts").read_text(encoding="utf-8")
    rule = next(line for line in src.splitlines() if line.startswith("export const noBackend"))
    assert "TypeError" not in rule and "SyntaxError" in rule and "404" in rule
