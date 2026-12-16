"""T10: a stage that needs the story model for a moment borrows it by the orchestrator's rules (04-06), and
the final gate's question is asked while that model is loaded (05-16). Fakes only: no model, no card."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ns_common.errors import NsError
from ns_common.llm_client import FakeLlm
from ns_studio.context import FIXTURES_LLM, JobContext
from ns_studio.media import master as M
from ns_studio.policy import final_checks as fc
from ns_studio.policy import text_checks
from ns_studio.policy.gate import PolicyFinalStage
from tests.helpers import make_ctx

CALM: dict[str, Any] = {
    "unsafe_categories": [], "standalone": None, "notes": "", "intensity": "low", "real_setting": False,
}


def classifier(ctx: JobContext, *answers: dict[str, Any]) -> FakeLlm:
    llm = FakeLlm(FIXTURES_LLM, overrides={"policy_check": [CALM | a for a in answers]})
    ctx.services.llm = llm
    return llm


def moves(ctx: JobContext) -> list[tuple[str, str]]:
    return [(e[0], e[1]) for e in ctx.services.acquirer.events]  # type: ignore[attr-defined]


@pytest.fixture
def short_master(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> JobContext:
    """A master one chapter too short, in `duration_check` with the voice on the card; every lengthened
    chapter counts as long enough."""
    ctx = make_ctx(tmp_home, fmt="master_first", policy=True)
    ctx.write_json("story.json", {"text": "A quiet house at night."})
    state = {"end": 10.0}
    chapter = type("T", (), {"n": 1, "audio_start": 0.0, "end": property(lambda _s: state["end"])})()
    monkeypatch.setattr(M, "FLOOR_S", 60.0)
    monkeypatch.setattr(M, "timeline_from_manifest", lambda _c: [chapter])
    monkeypatch.setattr(M, "run_voice_master", lambda _c: state.update(end=100.0))

    def expand(c: JobContext, _n: int, _words: int) -> None:
        c.write_json("story.json", {"text": "A quiet house at night. The door opened."})

    monkeypatch.setattr(M, "load_expand_chapter", lambda: expand)
    ctx.services.acquirer.acquire("tts", f"studio:{ctx.job_id}")
    return ctx


# ------------------------------------------------------------------------------------------------ 04-06
def test_after_a_failed_lengthening_the_first_error_comes_out_and_no_model_is_loaded(
    short_master: JobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, acq = short_master, short_master.services.acquirer
    real = acq.acquire

    def acquire(service: Any, owner: str, **kw: Any) -> Any:
        if service == "tts":
            raise NsError("NS-E208", "no room for the voice")
        return real(service, owner, **kw)

    def broken(_c: JobContext, _n: int, _w: int) -> None:
        raise NsError("NS-E303", "the chapter could not be lengthened")

    monkeypatch.setattr(acq, "acquire", acquire)
    monkeypatch.setattr(M, "load_expand_chapter", lambda: broken)
    with pytest.raises(NsError) as err:
        M.DurationCheckStage().run(ctx)
    assert err.value.code == "NS-E303", f"the second failure hid the first: {err.value}"
    assert acq.held == {}, "a lease was left"  # type: ignore[attr-defined]


class Night:
    """Answers `before_wait` like `nightclock.Night`: a time limit, or an error when the time is over."""

    limit_s = 3600

    def __init__(self, *answers: int | Exception) -> None:
        self.answers, self.asked = list(answers), []

    def before_wait(self, _ctx: Any, rest: list[str], service: str, _cap: int) -> int:
        self.asked.append((service, rest[0]))
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def test_in_the_night_both_waits_have_the_nights_limit_and_a_line(
    short_master: JobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, acq = short_master, short_master.services.acquirer
    night = ctx.deadline = Night(700, 500)  # type: ignore[assignment]
    limits: list[tuple[str, Any, Any]] = []
    real = acq.acquire

    def acquire(service: Any, owner: str, **kw: Any) -> Any:
        limits.append((service, kw.get("model_alias"), kw.get("timeout_s")))
        return real(service, owner, **kw)

    monkeypatch.setattr(acq, "acquire", acquire)
    M.DurationCheckStage().run(ctx)
    assert limits == [("llama", "story", 700), ("tts", None, 500)]
    assert night.asked == [("llama", "duration_check"), ("tts", "duration_check")]
    files = ctx.paths.home.rglob("*.jsonl")
    lines = [json.loads(x) for f in files for x in f.read_text("utf-8").splitlines()]
    waits = [(x["service"], x["stage"], x["timeout_s"]) for x in lines if x.get("kind") == "acquire"]
    assert waits == [("llama", "duration_check", 700), ("tts", "duration_check", 500)]


def test_a_night_out_of_time_gives_nothing_back_and_loads_nothing(short_master: JobContext) -> None:
    ctx = short_master
    ctx.deadline = Night(NsError("NS-W211", "the night is over"))  # type: ignore[assignment]
    with pytest.raises(NsError) as err:
        M.DurationCheckStage().run(ctx)
    assert err.value.code == "NS-W211" and moves(ctx) == [("acquire", "tts")]


# ------------------------------------------------------------------------------------------------ 05-16
@pytest.fixture
def written(tmp_home: Path) -> JobContext:
    ctx = make_ctx(tmp_home, policy=True)
    ctx.write_json("story.json", {"text": "A quiet house at night."})
    seo = {"title": "Quiet", "description": "A zebra night", "tags": [], "hashtags": []}
    ctx.write_json("seo.json", [seo])
    return ctx


def test_the_final_gate_needs_no_model_for_a_text_judged_at_the_text_gate(written: JobContext) -> None:
    classifier(written, {}, {})
    assert text_checks.UnsafeTopics().run(written).passed
    later = classifier(written)
    assert fc.FinalUnsafeTopics().run(written).passed
    assert PolicyFinalStage.tenant is None and later.calls == [] and moves(written) == []


@pytest.mark.parametrize("changed", ["story", "metadata", "audience"])
def test_the_final_gate_judges_any_other_text_with_the_model_borrowed(
    written: JobContext, changed: str
) -> None:
    classifier(written, {}, {})
    assert text_checks.UnsafeTopics().run(written).passed
    if changed == "story":
        written.write_json("story.json", {"text": "A quiet house at night. Then worse."})
    elif changed == "metadata":
        written.write_json("seo.json", [{"title": "Loud", "description": "", "tags": [], "hashtags": []}])
    else:
        written.channel = written.channel.model_copy(update={"audience": "mature"})
    later = classifier(written, {"unsafe_categories": ["minors"]}, {})
    assert not fc.FinalUnsafeTopics().run(written).passed
    assert moves(written) == [("acquire", "llama"), ("release", "llama")]
    assert fc.FinalUnsafeTopics().run(written).passed, "a flagged answer was kept"
    assert len(later.calls) == 2


def test_unsafe_metadata_stops_the_job_at_the_text_gate(written: JobContext) -> None:
    llm = classifier(written, {}, {"unsafe_categories": ["minors"]})
    res = text_checks.UnsafeTopics().run(written)
    assert not res.passed and "minors" in res.detail
    assert "zebra" in llm.calls[1]["user"]


def test_a_lengthened_chapter_is_judged_before_the_story_model_goes(short_master: JobContext) -> None:
    ctx = short_master
    ctx.write_json("policy_text.json", {"stage": "text", "passed": True, "checks": {}, "advice": {}})
    llm = classifier(ctx, {})
    M.DurationCheckStage().run(ctx)
    assert len(llm.calls) == 1 and "The door opened." in llm.calls[0]["user"]
    before, later = moves(ctx), classifier(ctx)
    assert fc.FinalUnsafeTopics().run(ctx).passed
    assert later.calls == [] and moves(ctx) == before


def test_an_unsafe_lengthened_story_stops_before_it_is_spoken(short_master: JobContext) -> None:
    ctx = short_master
    ctx.write_json("policy_text.json", {"stage": "text", "passed": True, "checks": {}, "advice": {}})
    classifier(ctx, {"unsafe_categories": ["minors"]})
    with pytest.raises(NsError) as err:
        M.DurationCheckStage().run(ctx)
    assert err.value.code == "NS-E601" and ctx.services.acquirer.held == {}  # type: ignore[attr-defined]
