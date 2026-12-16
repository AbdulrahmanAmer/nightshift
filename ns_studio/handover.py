"""A stage that needs another GPU tenant than its own for a moment (T10, 04-06): the one way to borrow it.

The orchestrator takes the card for a group of stages; a stage that finds out at work that it needs the story
model (a chapter to lengthen after the voice was measured, a final check nobody could answer earlier) borrows
it here, by the orchestrator's own rules: the night's time decision before every wait, the ledger line of it,
and one error, the first. After an error nothing is taken back: the job ends or tries the stage again, and
loading a model for that would only hold the card.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ns_common.acquire import Service
from ns_common.card_times import WAIT_CAP_S
from ns_studio.context import JobContext
from ns_studio.orchestrator import _timed, stage_names
from ns_studio.stages import StageState


def _wait(ctx: JobContext, service: Service, stage: str) -> dict[str, int]:
    """The `timeout_s` of a wait for the card inside `stage` ({} outside the nightly). In the nightly
    `Night.before_wait` answers, or raises `OutOfTime` before anything is given back or waited for."""
    if ctx.deadline is None:
        return {}
    done = {n for n, e in StageState.load(ctx.job_dir).entries.items() if e.get("status") == "done"}
    names = stage_names(str(ctx.fmt), ctx.job_dir, ctx.policy)
    rest = [n for n in names[names.index(stage):] if n == stage or n not in done]
    timeout = ctx.deadline.before_wait(ctx, rest, service, WAIT_CAP_S)
    return {} if timeout is None else {"timeout_s": timeout}


def _take(ctx: JobContext, service: Service, stage: str, wait: dict[str, int]) -> None:
    alias = "story" if service == "llama" else None
    with _timed(ctx, service, stage, wait):
        ctx.services.acquirer.acquire(service, f"studio:{ctx.job_id}", model_alias=alias, **wait)


@contextmanager
def borrowed(
    ctx: JobContext, service: Service, stage: str, *, holding: Service | None = None
) -> Iterator[None]:
    """Hold `service` for the block inside `stage`. `holding`: the tenant the stage has now; it is given back
    first and taken again after a block that worked."""
    acquirer, owner = ctx.services.acquirer, f"studio:{ctx.job_id}"
    wait = _wait(ctx, service, stage)
    if holding is not None:
        acquirer.release(holding, owner)
    _take(ctx, service, stage, wait)
    try:
        yield
    finally:
        acquirer.release(service, owner)
    if holding is not None:
        _take(ctx, holding, stage, _wait(ctx, holding, stage))
