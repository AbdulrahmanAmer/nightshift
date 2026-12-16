"""T10: the hand-over of the graphics card inside the engine: one at a time (08a-07), true numbers of what the
voice and speech recognition hold while they work (06-01, 06-10), two tenants together only when their measured
needs fit (06-02, 06-09)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ns_common.errors import NsError
from tests.test_supervisor_core import make, running, until


# -------------------------------------------------------------------------------- one hand-over at a time
def test_two_requests_of_one_owner_never_put_two_models_on_the_card(tmp_path: Path) -> None:
    """08a-07. The steps that interleave: request A (llama) is past "stop the others" and reads the card
    (slowed here on purpose) while request B of the same owner (tts) finds no llama process to stop and
    starts the voice; A then starts llama beside it."""
    sup, _table, _ = make(tmp_path)
    real = sup._vram_room
    reading = asyncio.Event()
    go_on = asyncio.Event()

    async def slow(rt: Any, options: Any, owner: Any) -> Any:
        if rt.name == "llama":
            reading.set()
            await asyncio.wait_for(go_on.wait(), 20)
        return await real(rt, options, owner)

    sup._vram_room = slow  # type: ignore[method-assign]
    seen: set[frozenset[str]] = set()

    def alive() -> frozenset[str]:
        return frozenset(n for n in ("llama", "tts") if (p := sup.services[n].proc) is not None and p.alive())

    async def watch() -> None:
        while True:
            seen.add(alive())
            await asyncio.sleep(0.005)

    async def main() -> None:
        async with running(sup):
            w = asyncio.create_task(watch())
            a = asyncio.create_task(sup.acquire("llama", "studio:j1"))
            await asyncio.wait_for(reading.wait(), 20)
            b = asyncio.create_task(sup.acquire("tts", "studio:j1"))
            await asyncio.sleep(0.3)
            go_on.set()
            first, second = await asyncio.gather(a, b, return_exceptions=True)
            w.cancel()
            assert frozenset({"llama", "tts"}) not in seen, "both models ran at once"
            assert isinstance(first, NsError) and first.code == "NS-E202", first
            assert isinstance(second, dict), second
            assert (sup.lock.state.owner, sup.lock.state.service) == ("studio:j1", "tts")
            assert alive() == {"tts"}

    asyncio.run(main())
