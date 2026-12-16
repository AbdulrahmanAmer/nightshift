"""The final gate's one question for the story model, asked while the model is loaded (T10, 05-16).

Spec 18.3 wants the unsafe-topic classifier at both gates. The final one reads the script and the metadata as
they will be published, and both are finished long before: after the text gate only a lengthened chapter
changes them. So the same question is asked at the text gate (and again after a lengthened chapter), and a
"pass" is kept with a digest of everything it was asked about. The final gate uses the kept answer when its
own question is the same, to the letter; any other text is judged there, with the model borrowed for it.
A flagged answer is never kept: it stops the job at once, before the voice and the render.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ns_common.errors import NsError
from ns_studio.context import JobContext
from ns_studio.handover import borrowed
from ns_studio.policy import judge as judges
from ns_studio.policy.judge import JudgeFn, record_notes, verdict_failed
from ns_studio.policy.meta import collect_items, story_text, unsafe_categories

KEPT_FILE = "policy_final_answer.json"


def question(ctx: JobContext) -> dict[str, Any] | None:
    """The variables of the classifier over the script and the metadata as they are now; None without any."""
    meta = [f"[{it.name}] " + " | ".join(t for t in it.texts() if t) for it in collect_items(ctx)]
    metadata = "Metadata:\n" + "\n".join(meta) if meta else ""
    text = "\n\n".join(p for p in (story_text(ctx), metadata) if p)
    if not text.strip():
        return None
    return {"story": text, "categories": list(unsafe_categories()), "audience": ctx.channel.audience}


def _digest(asked: dict[str, Any]) -> str:
    """Everything the answer depends on: the variables and the prompt."""
    prompt = judges.PROMPT_FILE.read_bytes() if judges.PROMPT_FILE.exists() else b""
    return hashlib.sha256(json.dumps(asked, sort_keys=True, default=str).encode() + prompt).hexdigest()


def _keep(ctx: JobContext, asked: dict[str, Any], answer: dict[str, Any]) -> None:
    if not verdict_failed(answer):
        ctx.write_json(KEPT_FILE, {"asked": _digest(asked), "answer": answer})


def _kept(ctx: JobContext, asked: dict[str, Any]) -> dict[str, Any] | None:
    try:
        data = ctx.read_json(KEPT_FILE)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("asked") != _digest(asked):
        return None
    answer = data.get("answer")
    return answer if isinstance(answer, dict) else None


def flagged(answer: dict[str, Any]) -> str:
    cats = ", ".join(str(f.get("category", "?")) for f in answer.get("flags", [])) or "unspecified"
    return f"flagged: {cats}; {answer.get('reason', '')}".strip()


def ask_early(ctx: JobContext, judge: JudgeFn | None = None) -> dict[str, Any] | None:
    """Ask the final gate's question now (the caller holds the story model) and keep a "pass"; the answer, or
    None when there is nothing to judge."""
    asked = question(ctx)
    if asked is None:
        return None
    answer = (judge or judges.default_judge)(ctx, "unsafe_topics", **asked)
    record_notes(ctx, answer, merge=True)
    _keep(ctx, asked, answer)
    return answer


def settle(ctx: JobContext) -> None:
    """`ask_early` after the script changed behind the text gate; NS-E601 when it is flagged."""
    answer = ask_early(ctx)
    if answer is not None and verdict_failed(answer):
        raise NsError("NS-E601", f"unsafe_topics: {flagged(answer)}", check="unsafe_topics")


def final_judge(ctx: JobContext, mode: str, **asked: Any) -> dict[str, Any]:
    """The final gate's `JudgeFn`: the kept answer to this very question, else the model, borrowed for it."""
    answer = _kept(ctx, asked)
    if answer is not None:
        ctx.log.info("final_wording_kept", job_id=ctx.job_id)
        return answer
    with borrowed(ctx, "llama", "policy_final"):
        answer = judges.default_judge(ctx, mode, **asked)
    _keep(ctx, asked, answer)
    return answer
