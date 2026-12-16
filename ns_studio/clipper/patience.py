"""What one failed model call costs a clip job: that one moment or window, not the job (02-02).

A stage that asks the model once per moment or window tells three cases apart. An answer that cannot be used
(cut off, not JSON, refused as too long) loses only what was asked about. An engine that is down or restarting
stops the stage: the orchestrator waits and tries it again (`ns_studio.retry`), and it goes on from the
answers it saved. And one question that brings the engine down every time is given up on the third try, so it
cannot hold the rest.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from ns_common.errors import NsError
from ns_studio.context import JobContext
from ns_studio.media.progress import key_of
from ns_studio.text.llm_retry import transient
from ns_studio.text.prompts import rendered

STOPS = "stops"  # cache entry: question -> how often it stopped the stage
MAX_STOPS = 2  # the question is given up the next time
MAX_TIMEOUTS = 2  # in a row: ten minutes each, so the engine hangs, not the question


def question_key(ctx: JobContext, name: str, **vars: Any) -> str:
    """The cache key of one question: the exact text the model is sent, and which model it is."""
    model = Path(ctx.runtime.llama.model_path).name
    return f"{name}:{key_of(*rendered(ctx, name, **vars), model)}"


class Patience:
    """Decides, per failed call of one stage run, between giving up the question and stopping the stage.
    `cache` is the stage's saved answers (a JSON object the stage writes when it ends, however it ends)."""

    def __init__(self, cache: dict[str, Any]) -> None:
        stops = cache.setdefault(STOPS, {})
        self.stops: dict[str, int] = stops if isinstance(stops, dict) else {}
        self.timeouts = 0
        self.last: NsError | None = None

    def answered(self) -> None:
        """A call was answered: the engine works."""
        self.timeouts = 0

    def lose(self, key: str, err: NsError) -> str:
        """Why the question `key` is given up after `err`; raises `err` when the stage must stop instead."""
        if err.code == "NS-E302":
            self.timeouts = 0
        elif err.code != "NS-E301":
            raise err
        elif transient(err):
            if self.stops.get(key, 0) < MAX_STOPS:
                self.stops[key] = self.stops.get(key, 0) + 1
                raise err
        elif isinstance(err.__cause__, httpx.TimeoutException):
            self.timeouts += 1
            if self.timeouts >= MAX_TIMEOUTS:
                raise err
        self.last = err
        return f"the model gave no usable answer ({err.code}: {err.detail[:120]})"
