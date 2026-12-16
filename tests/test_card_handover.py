"""T10: the hand-over of the graphics card inside the engine: one at a time (08a-07), true numbers of what
the voice and speech recognition hold while they work (06-01, 06-10), two tenants together only when their
measured needs fit (06-02, 06-09)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from ns_common.errors import NsError
from ns_supervisor import gpu, vram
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


# ------------------------------------------------------------------------- what the tenants hold at work
TOTAL = 16000
DESK = 800


class Card(gpu.FakeSmi):
    """The simulated card, its memory following the processes that run: the desktop, what each tenant's
    process holds (`held`), what the test says is held for work (`work`) or by other programs (`others`)."""

    def __init__(self, sup: Any, **held: int) -> None:
        super().__init__(sup.paths, tenants=sup._gpu_tenants)
        self.held, self.work, self.others = held, 0, 0
        self.most = 0
        sup.smi = gpu.SmiSource(self)

    def card(self) -> gpu.Card:
        c = gpu.Card(total_mb=TOTAL, base_mb=DESK + self.work + self.others, services=self.held)
        self.most = max(self.most, self.used_mb(c, self.processes(c)))
        return c


def needs(sup: Any) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((sup.paths.home / "run" / "vram-need.json").read_text(encoding="utf-8"))
    except OSError:
        return {}
    return {e["service"]: e for e in data["entries"]}


def remember(sup: Any, **measured: int) -> None:
    """Needs an earlier run measured, written by the engine's own functions."""
    for name, mb in measured.items():
        d = sup.whisper.definition if name == "whisper" else sup.resolver(name, "story")
        keep = vram.record_work if name in ("tts", "whisper") else vram.record
        keep(sup.paths, d, mb, None, datetime.now())


async def batch(card: Card, mb: int, seconds: float = 0.5) -> None:
    card.work = mb
    await asyncio.sleep(seconds)
    card.work = 0
    await asyncio.sleep(0.15)


@pytest.mark.parametrize(("service", "holds"), [("tts", 4400), ("whisper", 2300)])
def test_the_need_is_what_the_tenant_holds_while_it_works(tmp_path: Path, service: str, holds: int) -> None:
    """06-01, 06-10: the voice's process holds 9 MB when it is ready; its batch takes 4.4 GB."""
    sup, _table, _ = make(tmp_path, vram_work_poll_s=0.02, idle_unload_s=60)
    card = Card(sup, tts=9)

    async def main() -> None:
        async with running(sup):
            await sup.acquire(service, "studio:j1")
            assert service not in needs(sup), "recorded before it has worked"
            await batch(card, holds)
            card.others = 600  # a program opened while it worked and stays: not its need
            await batch(card, holds)
            await sup.release(service, "studio:j1")
            assert await until(lambda: service in needs(sup), 5), "nothing was measured"
            kept = needs(sup)[service]
            # (the studio's own context stays after speech recognition and looks like the other program: a
            # need up to that much too high is on the safe side)
            extra = vram.HOLDER_CONTEXT_MB if service == "whisper" else 0
            assert "mb" not in kept and holds <= kept["work_mb"][0] <= holds + extra, kept
            # the room check now protects the batch before it starts, with the service ready or not
            card.others = TOTAL - DESK - holds
            with pytest.raises(NsError, match="NS-E208"):
                await sup.acquire(service, "studio:j1")
            assert sup.lock.state.owner is None, "a refused hand-over left its lease"

    asyncio.run(main())


def test_no_work_is_no_measurement_and_an_old_entry_is_not_believed(tmp_path: Path) -> None:
    sup, _table, _ = make(tmp_path, vram_work_poll_s=0.02, idle_unload_s=60)
    card = Card(sup, tts=9)
    d = sup.resolver("tts", None)
    vram.record(sup.paths, d, 9, None, datetime.now())  # what every version up to rc8 wrote
    assert not vram.need(sup.paths, d).measured

    async def main() -> None:
        async with running(sup):
            await sup.acquire("tts", "studio:j1")
            await asyncio.sleep(0.3)
            card.others = 3000  # a game starts and stays; the voice never spoke
            await asyncio.sleep(0.3)
            await sup.release("tts", "studio:j1")
            assert sup._work_task is not None
            await sup._work_task

    asyncio.run(main())
    assert not vram.need(sup.paths, d).measured, needs(sup)


# ---------------------------------------------------------------------------------- two on the card at once
def test_a_small_story_model_stays_beside_the_voice_when_both_were_measured(tmp_path: Path) -> None:
    """06-02, 06-09: no reload between the story, the voice, speech recognition and the story again."""
    sup, _table, _ = make(tmp_path, vram_work_poll_s=0.02, idle_unload_s=60)
    card = Card(sup, llama=7000, tts=9)
    remember(sup, llama=7000, tts=4400, whisper=2300)

    async def main() -> None:
        async with running(sup):
            await sup.acquire("llama", "studio:j1")
            first = sup.services["llama"].proc
            await sup.release("llama", "studio:j1")
            for service, mb in (("tts", 4400), ("whisper", 2300)):
                await sup.acquire(service, "studio:j1")
                await batch(card, mb, 0.1)
                await sup.release(service, "studio:j1")
            await sup.acquire("llama", "studio:j1")
            assert first is not None and first.alive(), "it was reloaded"
            assert sup.services["llama"].proc is first

    asyncio.run(main())
    assert card.most <= TOTAL - vram.MARGIN_MB


@pytest.mark.parametrize("why", ["the present model", "the voice only estimated", "another program"])
def test_otherwise_the_card_has_one_tenant(tmp_path: Path, why: str) -> None:
    sup, _table, _ = make(tmp_path, vram_work_poll_s=0.02, idle_unload_s=60)
    story = 14300 if why == "the present model" else 7000
    card = Card(sup, llama=story, tts=9)
    remember(sup, llama=story)
    if why != "the voice only estimated":
        remember(sup, tts=4400)

    async def main() -> None:
        async with running(sup):
            await sup.acquire("llama", "studio:j1")
            await sup.release("llama", "studio:j1")
            if why == "another program":
                card.others = TOTAL - DESK - 7000 - 4400 - vram.MARGIN_MB + 1  # one MB too few
            await sup.acquire("tts", "studio:j1")
            assert sup.services["llama"].proc is None, "two models on the card without room for both"

    asyncio.run(main())
