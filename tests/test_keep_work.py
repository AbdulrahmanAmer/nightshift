"""T04: one failed step never throws away finished work, and one failed job never stops the night."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common.errors import NsError, load_errors
from ns_studio import orchestrator as orch
from ns_studio import retry
from ns_studio.stages import register
from tests.helpers import make_ctx, yaml_only_channel


# ---------------------------------------------------------------- 04-02: a passing cause, the stage goes on
def _plan(monkeypatch: pytest.MonkeyPatch, name: str, tenant: str | None, run: Any) -> None:
    """Plan `keep_fmt`: one stage `name` that calls `run(ctx)`, then a stage that just finishes."""

    def stage(n: str, t: str | None, fn: Any) -> Any:
        class S:
            inputs = ()
            outputs = (f"{n}.json",)

            def run(self, ctx: Any) -> None:
                fn(ctx)
                ctx.write_json(f"{n}.json", {})

        S.name, S.tenant = n, t  # type: ignore[attr-defined]
        return S()

    register(stage(name, tenant, run))
    register(stage("keep_after", None, lambda ctx: None))
    monkeypatch.setitem(orch.FORMAT_STAGES, "keep_fmt", [name, "keep_after"])


def test_every_passing_code_is_a_code_of_the_error_table() -> None:
    assert set(retry.PASSING) <= set(load_errors())


def test_a_killed_story_model_is_asked_for_again_and_the_stage_goes_on_with_its_items(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = make_ctx(tmp_home, fmt="keep_fmt")
    made: list[int] = []
    killed = [True]

    def scenes(c: Any) -> None:
        for n in (1, 2, 3):
            if c.file(f"scene{n}.txt").exists():
                continue
            if n == 2 and killed:
                killed.clear()
                raise NsError("NS-E301", "connection refused") from httpx.ConnectError("refused")
            made.append(n)
            c.file(f"scene{n}.txt").write_text("x", encoding="utf-8")

    _plan(monkeypatch, "keep_scenes", "llama", scenes)
    assert orch.run_job(ctx) == ["keep_scenes", "keep_after"]
    assert made == [1, 2, 3], "a finished scene is not written twice"
    ev = [e[0] for e in ctx.services.acquirer.events]  # type: ignore[attr-defined]
    assert ev == ["acquire", "release", "acquire", "release"], "the dead model is asked for again"


def test_a_lasting_cause_is_not_tried_again(tmp_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def refused(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E502", "the key is wrong")

    _plan(monkeypatch, "keep_key", None, refused)
    with pytest.raises(NsError, match="NS-E502"):
        orch.run_job(make_ctx(tmp_home, fmt="keep_fmt"))
    assert len(calls) == 1
    bad = httpx.Response(400, request=httpx.Request("POST", "http://x"))
    err = NsError("NS-E301", "too long")
    err.__cause__ = httpx.HTTPStatusError("400", request=bad.request, response=bad)
    assert not retry.passes(err), "a request the model refuses is refused again"


def test_the_tries_are_bounded_and_wait_longer_each_time(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    waits: list[float] = []
    monkeypatch.setattr(retry, "_sleep", waits.append)

    def down(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E503", "no network")

    _plan(monkeypatch, "keep_net", None, down)
    with pytest.raises(NsError, match="NS-E503"):
        orch.run_job(make_ctx(tmp_home, fmt="keep_fmt"))
    assert len(calls) == 1 + len(retry.WAITS_S) and waits == list(retry.WAITS_S)


def test_a_channel_paused_during_the_wait_is_not_worked_on(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ns_common.paths import Paths
    from ns_studio.channels.crud import edit_channel

    paths = Paths.from_env()
    paths.ensure()
    ch = yaml_only_channel(paths)
    ctx = make_ctx(tmp_home, fmt="keep_fmt", channel=ch)
    calls: list[int] = []

    def down(c: Any) -> None:
        calls.append(1)
        raise NsError("NS-E503", "no network")

    _plan(monkeypatch, "keep_pause", None, down)
    monkeypatch.setattr(retry, "_sleep", lambda _s: edit_channel(paths, ctx.db, ch.slug, {"status": "paused"}))
    with pytest.raises(NsError, match="NS-E330"):
        orch.run_job(ctx)
    assert len(calls) == 1
