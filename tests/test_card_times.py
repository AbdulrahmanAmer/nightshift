"""T10: the graphics card's time limits come from one place and cannot contradict each other (06-13, 07-12),
and a hand-over nobody got an answer about leaves no lease."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import httpx
import pytest

from ns_common import tts_timeout
from ns_common.errors import NsError
from ns_common.models import Runtime
from ns_common.paths import Paths
from ns_studio.acquirer import StudioAcquirer
from ns_supervisor import modelcheck, vram
from ns_supervisor.client import SupervisorClient
from ns_supervisor.core import SupervisorConfig

ROOT = Path(__file__).resolve().parents[1]


def longest_hand_over() -> float:
    """What one acquire can take in the engine once the card is free, from the engine's own limits: two
    tenants stop, the memory settles, the model loads, spills, stops, settles and loads again, and the failed
    start checks the model files."""
    c = SupervisorConfig()
    return 3 * c.term_grace_s + 2 * (vram.SETTLE_S + c.health_timeout_s) + modelcheck.BOUND_S


def test_a_caller_listens_longer_than_the_engine_can_take() -> None:
    seen: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"endpoint": "http://127.0.0.1:1", "model_alias": None})

    from ns_dashboard.supervisor_link import HttpAcquirer

    for client in (SupervisorClient("http://x", client=httpx.Client(transport=httpx.MockTransport(answer))),
                   HttpAcquirer("http://x", client=httpx.Client(transport=httpx.MockTransport(answer)))):
        client.acquire("llama", "studio:a", timeout_s=100)
    assert len(seen) == 2
    assert min(seen) > 100 + longest_hand_over(), (
        "the caller gives up while the engine still loads the model: the engine then holds the card for "
        "a run that failed"
    )


def test_the_lease_outlives_missed_beats_and_the_numbers_live_in_one_place() -> None:
    from ns_common import card_times
    from ns_dashboard.assistant import llm
    from ns_studio import acquirer

    c = SupervisorConfig()
    assert c.lease_expiry_s == card_times.LEASE_S and c.release_alive_s == card_times.ALIVE_S
    assert acquirer.BEAT_S is card_times.BEAT_S and llm.BEAT_S is card_times.BEAT_S
    assert 2 * card_times.BEAT_S < c.release_alive_s < c.lease_expiry_s
    # a voice batch may take longer than the lease: what keeps the lease is the beat, which has a thread of
    # its own (`StudioAcquirer._beat_loop`), so no batch limit has to stay under it
    assert tts_timeout.TTS_TIMEOUT_CAP_S > c.lease_expiry_s
    for name in ("ns_studio/acquirer.py", "ns_dashboard/assistant/llm.py"):
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        targets = [t for n in tree.body if isinstance(n, ast.Assign) for t in n.targets]
        own = [t.id for t in targets if isinstance(t, ast.Name)]
        assert not {"BEAT_S", "WAIT_CAP_S"} & set(own), name


class Deaf:
    """An engine that grants the card and whose answer never reaches the caller."""

    def __init__(self) -> None:
        self.holder: str | None = None
        self.beats = 0

    def acquire(self, service: str, owner: str, **_kw: Any) -> Any:
        self.holder = owner
        raise NsError("NS-E202", "supervisor unreachable at http://x: timed out")

    def release(self, service: str, owner: str) -> None:
        self.holder = None

    def release_owner(self, owner: str) -> bool:
        freed, self.holder = self.holder == owner, None
        return freed

    def warmup(self, service: str) -> str:
        return "stopped"


def test_an_acquire_without_an_answer_leaves_no_lease(tmp_path: Path) -> None:
    engine = Deaf()
    acq = StudioAcquirer(Runtime.default("gpu"), Paths(tmp_path), client=engine, ensure=lambda c: None)
    with pytest.raises(NsError, match="NS-E202"):
        acq.acquire("llama", "studio:j1")
    assert engine.holder is None, "the engine keeps the card for a run that was told it did not get it"


def test_the_dashboard_names_its_process_at_every_acquire(monkeypatch: pytest.MonkeyPatch) -> None:
    """A voice sample's owner never beats: without a pid its lease stayed for good when the Dashboard died."""
    import os

    from ns_dashboard.supervisor_link import make_acquirer

    bodies: list[Any] = []
    acq: Any = make_acquirer("http://x")
    monkeypatch.setattr(acq, "_call", lambda *a, body=None, **k: bodies.append(body) or {"endpoint": "e"})
    acq.acquire("tts", "dashboard:preview-1", timeout_s=5)
    assert bodies[0].get("pid") == os.getpid()


def test_the_job_gate_lets_a_job_past_its_own_leftover_lease() -> None:
    from types import SimpleNamespace

    from ns_dashboard.jobs import make_gpu_gate

    def ctl(**params: Any) -> Any:
        return SimpleNamespace(params=params, check_cancel=lambda: None, waiting=lambda m, **_: None)

    gate = make_gpu_gate(lambda: {"gpu_owner": "studio:j1"}, sleeper=lambda s: None, poll_s=10, max_wait_s=30)
    gate(ctl(resume_job_id="j1"))
    with pytest.raises(NsError, match="NS-E201"):  # anybody else's lease is still waited for
        gate(ctl(resume_job_id="j2"))
