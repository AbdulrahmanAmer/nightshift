"""Every time limit around the graphics card, in one place (T10): the lease and its heartbeat, the wait for a
busy card, and the longest a hand-over takes once the wait is over. The engine, the studio and the Dashboard
read them here; what follows from another limit is calculated from it, so no two can contradict each other.

A voice batch or a chapter may run far longer than `LEASE_S`: the studio and the Assistant beat from a thread
of their own while the work runs, and only silence ends a lease. Standard library only.
"""

from __future__ import annotations

from typing import Final

#: How often a holder says it is alive.
BEAT_S: Final = 30.0
#: A holder that beat this recently is alive: the Dashboard's Release is refused (two missed beats allowed).
ALIVE_S: Final = 3 * BEAT_S
#: A holder silent for this long is gone: the engine takes the card back.
LEASE_S: Final = 20 * BEAT_S
#: The longest anyone waits for a card somebody else holds (spec section 22).
WAIT_CAP_S: Final = 7200
#: One process of ours is asked to stop this long before it is ended.
STOP_S: Final = 10.0
#: The card is read again this long until the memory of a stopped process has come back.
SETTLE_S: Final = 10.0
#: A model process must answer this long after its start.
LOAD_S: Final = 120.0
#: After a failed start the model files are checked for at most this long (`ns_supervisor.modelcheck`).
FILE_CHECK_S: Final = 240.0
#: The longest hand-over: the other tenants stop (two at most), the memory comes back, the model loads; when
#: it spilled it is stopped and loaded once more; a failed start checks the files. One beat of slack.
HANDOVER_S: Final = 2 * STOP_S + 2 * (SETTLE_S + LOAD_S) + 2 * STOP_S + FILE_CHECK_S + BEAT_S


def answer_s(wait_s: float) -> float:
    """How long a caller listens for the engine's answer to an acquire that may wait `wait_s`: longer than the
    engine can take, so it never gives up on a hand-over that is still under way (and then holds nothing while
    the engine holds the card for it)."""
    return wait_s + HANDOVER_S
