"""The story loop on a real model (2026-12-16, the GPU bench): a rewrite never replaces a better version, the
rewriter knows the story it rewrites, the critic scores steadily, and a cut text is refused."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ns_common.errors import NsError
from ns_common.llm_client import FakeLlm, LlmClient
from ns_studio.context import FIXTURES_LLM
from ns_studio.stages import REGISTRY
from tests.helpers import make_ctx


def scored(n: float, fix: str) -> dict:
    keys = ("hook", "clarity", "pacing", "payoff", "cliffhangers", "originality", "voice_fit")
    return {"scores": {k: n for k in keys}, "fixes": [fix], "verdict": "revise"}


class Writer(FakeLlm):
    """The critic answers from a list; every rewrite is the story with its number behind it."""

    def __init__(self, critiques: list[dict]):
        super().__init__(FIXTURES_LLM, overrides={"critic": critiques})
        self.temperatures: list[float] = []
        self.rewritten = 0

    def complete_json(self, **kw):
        if kw["prompt_name"] == "critic":
            self.temperatures.append(kw.get("temperature", 0.8))
        return super().complete_json(**kw)

    def complete_text(self, **kw):
        if kw["prompt_name"] != "revise":
            return super().complete_text(**kw)
        self.rewritten += 1
        self.calls.append({"prompt_name": "revise", "system": kw["system"], "user": kw["user"]})
        return f"REWRITE{self.rewritten} of the story."


def written(tmp_home: Path, critiques: list[dict]):
    ctx = make_ctx(tmp_home)
    for stage in ("ideas", "plan", "draft"):
        REGISTRY[stage].run(ctx)
    ctx.services.llm = Writer(critiques)
    with pytest.raises(NsError) as e:
        REGISTRY["critic_revise"].run(ctx)
    assert e.value.code == "NS-E304"
    return ctx, [c for c in ctx.services.llm.calls if c["prompt_name"] == "revise"], str(e.value)


def test_a_worse_rewrite_is_dropped_and_the_better_version_is_rewritten_again(tmp_home: Path):
    ctx, rewrites, said = written(tmp_home, [scored(7, "fix A"), scored(4, "fix B"), scored(5, "fix C")])
    draft = ctx.read_json("story.json")["text"]
    assert len(rewrites) == 2
    assert all(draft in r["user"] and "fix A" in r["user"] for r in rewrites)
    assert "REWRITE1" not in rewrites[1]["user"] and "fix B" not in rewrites[1]["user"]
    assert "avg 7.0" in said                                    # the best it reached, not the last


def test_a_better_rewrite_is_the_one_rewritten_next(tmp_home: Path):
    _, rewrites, _ = written(tmp_home, [scored(4, "fix A"), scored(7, "fix B"), scored(5, "fix C")])
    assert "REWRITE1" in rewrites[1]["user"] and "fix B" in rewrites[1]["user"]


def test_the_rewriter_is_told_the_premise_the_plan_the_ending_and_the_voice(tmp_home: Path):
    ctx, rewrites, _ = written(tmp_home, [scored(5, "fix A")] * 3)
    idea, plan = ctx.read_json("idea.json"), ctx.read_json("plan.json")
    for words in (idea["premise"], idea["twist"], plan["beats"][0]["summary"], plan["ending_line_idea"],
                  ctx.channel.voice_notes):
        assert words.strip() in rewrites[0]["user"], words


def test_the_critic_scores_coolly_even_when_a_job_is_written_again(tmp_home: Path):
    ctx, _, _ = written(tmp_home, [scored(5, "fix A")] * 3)
    assert ctx.services.llm.temperatures and max(ctx.services.llm.temperatures) <= 0.2


def test_a_text_cut_at_the_token_limit_is_refused(tmp_home: Path):
    def answer(request: httpx.Request) -> httpx.Response:
        body = {"choices": [{"finish_reason": "length", "message": {"content": "He opened the door and"}}]}
        return httpx.Response(200, content=json.dumps(body))

    llm = LlmClient("http://model", "story", client=httpx.Client(transport=httpx.MockTransport(answer)))
    with pytest.raises(NsError) as e:
        llm.complete_text(prompt_name="story_draft", system="s", user="u", max_tokens=50)
    assert e.value.code == "NS-E302" and "50 tokens" in str(e.value)
