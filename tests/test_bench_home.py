"""A bench home (docs/DEV_MODE.md, "Real GPU bench"): the real engines on a data folder of their own. What a
bench must never do to the PC it runs on, and the port its dashboard uses."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dev import bench
from ns_common import devmode
from ns_common.config import save_runtime
from ns_common.models import Runtime
from ns_common.paths import Paths, home_env
from ns_supervisor import launch_reach, schedule, services
from ns_supervisor.cli import app as ns_app


def bench_home(tmp_path: Path, marker: str | None = None) -> Paths:
    paths = Paths(tmp_path / "bench")
    save_runtime(paths, Runtime.default("gpu"))
    body = marker if marker is not None else json.dumps({"kind": devmode.BENCH_KIND, "dashboard_port": 18123})
    (paths.home / devmode.BENCH_FILE).write_text(body, encoding="utf-8")
    return paths


def test_a_normal_home_is_no_bench_and_keeps_port_8100(tmp_path: Path):
    paths = Paths(tmp_path / "ns")
    save_runtime(paths, Runtime.default("gpu"))
    assert devmode.is_bench(paths) is False
    d = services.build_service(Runtime.default("gpu"), paths, "dashboard")
    assert d.port == 8100 and "--port" not in d.cmd


def test_the_dashboard_of_a_bench_runs_on_the_port_of_its_marker(tmp_path: Path):
    d = services.build_service(Runtime.default("gpu"), bench_home(tmp_path), "dashboard")
    assert d.port == 18123 and d.cmd[-2:] == ["--port", "18123"]
    assert d.health_url == "http://127.0.0.1:18123/api/health"


@pytest.mark.parametrize("marker", ["{ broken", "[]", '{"dashboard_port": 8100}', '{"dashboard_port": "x"}',
                                    '{"dashboard_port": true}', '{"dashboard_port": 70000}'])
def test_a_marker_that_cannot_be_used_is_still_a_bench_and_never_gives_port_8100(tmp_path: Path, marker: str):
    paths = bench_home(tmp_path, marker)
    assert devmode.is_bench(paths) is True
    assert devmode.dashboard_port(paths, 8100) == devmode.BENCH_DASHBOARD_PORT


def test_a_bench_never_touches_the_nightly_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    asked: list[str] = []
    monkeypatch.setattr(schedule, "_run", lambda script, timeout_s=60: asked.append(script) or "")
    monkeypatch.setattr(schedule, "read_task", lambda *a, **k: asked.append("read"))
    paths = bench_home(tmp_path)
    for change in (
        lambda: schedule.install(paths, "03:00", tmp_path),
        lambda: schedule.set_automatic(paths, tmp_path, on=True),
        lambda: schedule.remove(paths),
        lambda: schedule.refresh_action(paths, tmp_path),
    ):
        with pytest.raises(schedule.ScheduleError, match="bench"):
            change()
    assert schedule.sync_record(paths) is False
    assert asked == []


def test_the_engine_of_a_bench_leaves_shortcuts_task_and_commands_alone(tmp_path: Path):
    ran = threading.Event()
    thread = launch_reach.start(bench_home(tmp_path), tmp_path, run=lambda *a, **k: ran.set())
    thread.join(10)
    assert not thread.is_alive() and not ran.is_set()


def test_a_bench_is_never_updated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = bench_home(tmp_path)
    for name, value in home_env(paths.home).items():
        monkeypatch.setenv(name, value)
    out = CliRunner().invoke(ns_app, ["update", "--rollback"])
    assert out.exit_code == 2 and "bench" in out.output
    assert not (paths.home / "run" / "update_state.json").exists()


# ------------------------------------------------------------------------------------------- dev/bench.py
def test_the_bench_settings_keep_the_engines_and_move_ports_and_paths(tmp_path: Path):
    src, home = tmp_path / "ns", tmp_path / "bench"
    rt = Runtime.default("gpu").model_dump(mode="json")
    rt["llama"]["model_path"] = str(src / "models" / "llm" / "m.gguf")
    rt["tts"]["model_dir"] = str(src / "models" / "tts")
    out = bench.bench_runtime(rt, src, home, real_footage=False)
    assert out["llama"]["model_path"] == str(home / "models" / "llm" / "m.gguf")
    assert out["tts"]["model_dir"] == str(home / "models" / "tts")
    assert out["llama"]["flags"] == rt["llama"]["flags"] and out["tts"]["engine"] == rt["tts"]["engine"]
    ports = {out["llama"]["port"], out["embed"]["port"], out["tts"]["port"], out["supervisor_port"]}
    assert len(ports) == 4 and not ports & {8080, 8081, 8091, 8099, 8100}
    assert out["fake_footage"] is True and out["dev_mode"] is False
    Runtime.model_validate(out)


def test_check_names_every_file_added_removed_or_written():
    before = {"data/a": [1, 1], "data/b": [2, 2], "data/c": [3, 3]}
    after = {"data/a": [1, 1], "data/b": [2, 9], "data/d": [4, 4]}
    assert bench.changed(before, after) == ["added data/d", "changed data/b", "removed data/c"]
    assert bench.changed(before, dict(before)) == []


def test_a_folder_without_the_marker_is_never_removed(tmp_path: Path):
    home = tmp_path / "ns"
    (home / "data").mkdir(parents=True)
    with pytest.raises(bench.BenchError, match="not a bench"):
        bench.remove(home)
    assert (home / "data").is_dir()


def test_a_deleted_bench_leaves_the_linked_model_in_the_install(tmp_path: Path):
    src, home = tmp_path / "ns", tmp_path / "bench"
    src.mkdir()
    (src / "m.gguf").write_bytes(b"weights")
    (src / "tool.exe").write_bytes(b"exe")
    bench._link_tree(src, home, copy=(".exe",))
    assert (home / "m.gguf").samefile(src / "m.gguf") and not (home / "tool.exe").samefile(src / "tool.exe")
    bench.shutil.rmtree(home)
    assert (src / "m.gguf").read_bytes() == b"weights"


GOOD = [{"event": "acquired", "data": {"service": s}} for s in ("llama", "embed", "tts", "whisper")]


@pytest.mark.parametrize(("code", "events", "videos", "changed", "word"), [
    (1, GOOD, ["a.mp4"], [], "exit code 1"),
    (0, GOOD[:3], ["a.mp4"], [], "whisper"),
    (0, GOOD, [], [], "no video"),
    (0, GOOD, ["a.mp4"], ["data/ledger.db changed"], "ledger.db"),
])
def test_a_bench_proof_fails_for_each_thing_that_was_not_real(code, events, videos, changed, word):
    faults = bench.faults_of(code, events, videos, changed)
    assert len(faults) == 1 and word in faults[0]


def test_a_bench_proof_passes_when_every_engine_took_its_turn():
    assert bench.faults_of(0, GOOD, ["a.mp4"], []) == []


def test_the_proof_tells_the_given_story(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bench that has told the fixed story refuses it as a repeat: the next proof needs another text."""
    story = tmp_path / "The Night Baker.txt"
    story.write_text("The oven was already hot.", encoding="utf-8")
    home, told = tmp_path / "bench", []
    (home / "logs").mkdir(parents=True)

    def ran(_home: Path, argv: list[str]) -> int:
        told.append((Path(argv[argv.index("--script") + 1]).read_text(encoding="utf-8"), argv[-1]))
        return 1

    monkeypatch.setattr(bench, "run_module", ran)
    monkeypatch.setattr(bench, "check", lambda _home: [])
    monkeypatch.setattr(bench, "marker", lambda _home: {})
    bench.main(["prove", "--home", str(home), "--story", str(story)])
    assert told == [("The oven was already hot.", "The Night Baker")]
