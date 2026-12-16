"""T11, 06-03 and 10a-01: a designed and a cloned voice are made, heard and removed before a job needs one."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from installer.stage2.runner import RunResult
from installer.stage2.steps.s08_smoke import S08Smoke
from ns_common.errors import NsError
from ns_common.models import Runtime
from ns_common.paths import Paths
from ns_common.spoken import share_said, was_said
from ns_common.tts_timeout import load_rtf
from ns_supervisor import ownvoices, verify
from tests.test_verify_quick_talkers import OneServiceCtl, Service_, make_voice, refuse_voice, smoke_ctx

SAID = " ".join(ownvoices.LINES)


# ---------------------------------------------------------------------------------------- was it said?
def test_what_was_heard_is_compared_with_the_words_not_the_writing():
    assert share_said("It's eleven o'clock.", "its eleven OClock") == 1.0
    assert was_said(SAID, SAID.replace("grey", "gray").replace("umbrella", "umbrellas"))


@pytest.mark.parametrize("heard", [
    "", "Thank you for watching.", ownvoices.LINES[0] + " the" * 13,
    " ".join(SAID.split()[:8]), SAID + " " + SAID,
])  # fmt: skip
def test_silence_babble_a_half_and_a_repeat_are_not_the_sentence(heard: str):
    assert not was_said(SAID, heard)


# ---------------------------------------------------------------------------------------- the check
@pytest.fixture
def home(tmp_path: Path) -> Paths:
    return Paths(tmp_path / "ns")


@pytest.fixture
def svc(home: Paths) -> Iterator[Service_]:
    s = Service_(home.models_tts_voices.parent)  # the service's library is the home's
    yield s
    s.stop()


def rows(home: Paths, svc: Service_, monkeypatch: pytest.MonkeyPatch, hear: Any, **kw: Any) -> dict[str, Any]:
    monkeypatch.setattr(verify, "tts_engine_kind", lambda url: "qwentts")
    ctl = OneServiceCtl(svc.url)
    got = ownvoices.check(home, Runtime.default("gpu"), ctl, hear=hear, **kw)
    assert ctl.events == [("acquire", "tts"), ("release", "tts")]  # the card is free for the listening
    assert not list(home.models_tts_voices.glob("ns-check-*"))  # nothing of the test stays
    return {c.name: c for c in got}


def says_it(paths: Paths, wavs: list[Path]) -> list[str]:
    assert all(w.is_file() for w in wavs)
    return [ownvoices.LINES[k % 2] for k in range(len(wavs))]


def test_each_kind_of_voice_is_made_heard_and_removed(home: Paths, svc: Service_, monkeypatch: Any):
    make_voice(home.models_tts_voices, "ns-check-design", "design")  # left by a killed run
    make_voice(home.models_tts_voices, "Mine", "design")
    got = rows(home, svc, monkeypatch, says_it)
    assert list(got) == ["voices.preset", "voices.design", "voices.clone"]
    assert all(c.passed and "100%" in (c.log or "") for c in got.values()), got
    assert {"Ryan", "ns-check-design", "ns-check-clone"} <= set(svc.engine.spoken)
    assert (home.models_tts_voices / "Mine" / "voice.json").is_file()


def test_a_loud_voice_that_says_something_else_fails(home: Paths, svc: Service_, monkeypatch: Any):
    def babble(paths: Paths, wavs: list[Path]) -> list[str]:
        return [*says_it(paths, wavs)[:4], "la la la", "la la"]

    got = rows(home, svc, monkeypatch, babble)
    assert got["voices.preset"].passed and got["voices.design"].passed
    assert not got["voices.clone"].passed and "did not say its two lines" in got["voices.clone"].log


def test_one_voice_that_dies_does_not_hide_the_others(home: Paths, svc: Service_, monkeypatch: Any):
    refuse_voice(svc, "ns-check-design")
    got = rows(home, svc, monkeypatch, says_it)
    assert not got["voices.design"].passed and "NS-E310" in got["voices.design"].log
    assert got["voices.preset"].passed and got["voices.clone"].passed


def test_a_design_model_that_was_never_downloaded_is_no_failure_but_a_clone_model_is(
    home: Paths, svc: Service_, monkeypatch: Any
):
    gone = {"design": "qwen-design.gguf", "clone": "qwen-base.gguf"}
    monkeypatch.setattr(svc.engine, "missing_model", gone.get)
    got = rows(home, svc, monkeypatch, says_it)
    assert got["voices.design"].passed and got["voices.design"].value == "not installed"
    assert not got["voices.clone"].passed and "voice cloning model" in got["voices.clone"].log


def test_no_speech_recognition_is_said_and_never_passes(home: Paths, svc: Service_, monkeypatch: Any):
    def deaf(paths: Paths, wavs: list[Path]) -> list[str]:
        raise NsError("NS-E202", "speech recognition failed: no model")

    got = rows(home, svc, monkeypatch, deaf)
    assert [c.passed for c in got.values()] == [False] * 3
    assert "its words could not be checked" in got["voices.design"].log


def test_the_speed_of_speaking_is_stored_when_asked(home: Paths, svc: Service_, monkeypatch: Any):
    monkeypatch.setattr(verify, "speaking_rate", lambda stamps: (0.21, 3.0, 9.0))
    rows(home, svc, monkeypatch, says_it)
    assert load_rtf(home) is None
    rows(home, svc, monkeypatch, says_it, measure=True)
    assert load_rtf(home) == 0.21


def test_the_full_run_carries_the_rows(home: Paths, svc: Service_):
    from tests.test_ns_verify import good_deps

    report = verify.run_verify(
        home, Runtime.default("gpu"), OneServiceCtl(svc.url), deps=good_deps(own_voices=ownvoices.check)
    )
    mine = [c for c in report.checks if c.name.startswith("voices.")]
    assert len(mine) == 3 and all(c.passed and "fake voice" in (c.log or "") for c in mine), mine


def test_ns_verify_voices_writes_its_own_report_and_fails_when_a_voice_does(
    home: Paths, svc: Service_, monkeypatch: Any
):
    from ns_common.config import save_runtime
    from ns_supervisor import cli
    from tests.test_verify_quick_talkers import HybridCtl

    home.ensure()
    save_runtime(home, Runtime.default("gpu"))
    monkeypatch.setenv("NIGHTSHIFT_HOME", str(home.home))
    monkeypatch.setattr(cli, "_client", lambda paths: HybridCtl(None, svc.url))  # type: ignore[arg-type]
    monkeypatch.setattr(cli, "start_gate", lambda *a: None)
    monkeypatch.setattr(cli, "ensure_running", lambda *a, **k: None)
    r = CliRunner().invoke(cli.app, ["verify", "--voices"])
    assert r.exit_code == 0, r.output
    doc = json.loads(ownvoices.report_path(home).read_text(encoding="utf-8"))
    assert [c["name"] for c in doc["checks"]] == ["voices.preset", "voices.design", "voices.clone"]
    assert not verify.report_path(home).exists()  # the report setup and the updater read is left alone
    refuse_voice(svc, "ns-check-clone")
    r = CliRunner().invoke(cli.app, ["verify", "--voices"])
    assert r.exit_code == 1 and "[FAIL] voices.clone" in r.output


# ---------------------------------------------------------------------------------------- studio voice heard
def heard(monkeypatch: pytest.MonkeyPatch, home: Path, said: str, *args: str) -> tuple[int, str, list[str]]:
    from ns_studio import cli, jobs

    log: list[str] = []
    ear = SimpleNamespace(
        segments=lambda w, lang: [SimpleNamespace(text=said)], unload=lambda: log.append("unload")
    )
    gate = SimpleNamespace(
        acquire=lambda s, o, **k: log.append(f"acquire {s}"), release=lambda s, o: log.append(f"release {s}")
    )
    env = SimpleNamespace(services=SimpleNamespace(transcriber=ear, acquirer=gate))
    monkeypatch.setattr(jobs, "open_env", lambda fake: env)
    r = CliRunner().invoke(cli.app, ["voice", "heard", str(home / "a.wav"), *args])
    return r.exit_code, r.output, log


def test_studio_voice_heard_judges_the_words_and_frees_the_card(tmp_home: Path, monkeypatch: Any):
    code, out, log = heard(monkeypatch, tmp_home, SAID, "--text", SAID)
    assert code == 0 and "100%" in out and log == ["acquire whisper", "unload", "release whisper"]
    code, out, _ = heard(monkeypatch, tmp_home, "la la la", "--text", SAID)
    assert code == 1 and "NOT said" in out
    code, out, _ = heard(monkeypatch, tmp_home, "hello")
    assert code == 0 and json.loads(out.strip().splitlines()[-1]) == ["hello"]


# ---------------------------------------------------------------------------------------- setup
def voices_answer(checks: list[dict[str, Any]] | None) -> Any:
    def answer(call: Any) -> RunResult:
        if checks is not None:
            f = Path(call.env["NIGHTSHIFT_HOME"]) / "logs" / "verify-voices.json"
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"checks": checks}), encoding="utf-8")
        return RunResult(1, "", "it died")

    return answer


@pytest.mark.parametrize(("checks", "expected"), [
    ([{"passed": True, "log": "x"}, {"passed": False, "log": "the clone voice did not speak"}],
     "the clone voice did not speak"),
    (None, "gave no report (exit 1): it died"),
])  # fmt: skip
def test_setup_tests_own_voices_and_a_failure_is_a_warning(
    tmp_path: Path, svc: Service_, checks: Any, expected: str
):
    ctx = smoke_ctx(tmp_path, svc)
    stale = ownvoices.report_path(ctx.paths)
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text('{"checks": []}', encoding="utf-8")  # an earlier run's good answer is never read
    ctx.runner.results["ns verify --voices"] = voices_answer(checks)
    S08Smoke().run(ctx)
    (warning,) = ctx.flag("voice_warnings")
    assert expected in warning and ctx.flag("smoke") == "passed"
    assert not ctx.flag("tts_fallback", False)  # the voice engine is not changed for it
