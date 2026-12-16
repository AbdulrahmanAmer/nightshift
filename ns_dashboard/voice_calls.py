"""One call to the voice service from a dashboard job, with Cancel that really stops it (T11, 09-07).

The call runs on a thread of its own while the worker's thread looks at the job's Cancel flag. These steps can
interleave with a Cancel, and each has its answer:

- the graphics card is still being asked for: nothing runs yet. The thread sees `stop` as soon as it gets
  the card and gives it back without a request;
- the request is on its way, so a cancel finds nothing running in the service: the cancel is sent again until
  the thread has ended;
- the voice was stored and its test line is being spoken: `made` is dropped again by the caller (`undo`),
  before the card is given back, so no other job can have made the same voice meanwhile;
- everything is done: the Cancel came too late, and the finished result is the truth;
- the service answers neither: after `GIVE_UP_S` the job ends as cancelled and the thread cleans up alone.

A cancel is only ever sent while this call holds the card (`_gate`): the service stops whatever it runs, so
one sent later could stop the narration of another job.
"""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx

from ns_common.acquire import Acquirer
from ns_common.tts_client import TtsClient
from ns_dashboard.jobs import JobCancelled, JobControl

POLL_S = 0.25
GIVE_UP_S = 15.0
ACQUIRE_S = 600  # the worker has waited for the card by now (`jobs.make_gpu_gate`): this is the cold start


class VoiceCall:
    """The steps of one call; `run` is what the job calls, the rest is for the work it runs."""

    def __init__(
        self, acquirer: Acquirer, ctl: JobControl | None, *, http: httpx.Client | None = None,
        owner: str = "dashboard:voice",
    ) -> None:
        self.acquirer = acquirer
        self.ctl = ctl
        self.http = http
        self.owner = f"{owner}-{uuid.uuid4().hex[:12]}"  # two calls in one second are two owners
        self.stop = threading.Event()
        self._gate = threading.Lock()
        self._url: str | None = None

    def check(self) -> None:
        """Raise `JobCancelled` once Cancel was pressed."""
        if self.stop.is_set() or (self.ctl is not None and self.ctl.cancelled()):
            raise JobCancelled(self.owner)

    def step(self, fraction: float, message: str) -> None:
        """Say on the job's card what happens now."""
        self.check()
        if self.ctl is not None:
            self.ctl.progress(fraction, message)

    @contextlib.contextmanager
    def service(self, undo: Callable[[], None] | None = None) -> Iterator[str]:
        """Hold the voice service; gives its address. `undo` runs on any failure, before the card is freed."""
        self.step(0.1, "Loading the voice engine")
        url = self.acquirer.acquire("tts", self.owner, timeout_s=ACQUIRE_S).base_url
        try:
            self.check()
            with self._gate:
                self._url = url
            yield url
            self.check()
        except BaseException:
            if undo is not None:
                undo()
            raise
        finally:
            with self._gate:  # a cancel that is being sent ends first; none is sent after this
                self._url = None
            self.acquirer.release("tts", self.owner)

    def _cancel_service(self) -> None:
        with self._gate:
            if self._url is None:
                return
            if self.http is not None:
                TtsClient(self._url, client=self.http).cancel_batch()
                return
            client = TtsClient(self._url, timeout_s=5)
            try:
                client.cancel_batch()
            finally:
                client.client.close()

    def run[T](self, work: Callable[[], T]) -> T:
        """`work()`, or `JobCancelled` soon after the owner pressed Cancel."""
        if self.ctl is None:
            return work()
        out: dict[str, Any] = {}

        def go() -> None:
            try:
                out["value"] = work()
            except BaseException as e:  # noqa: BLE001 - handed to the worker's thread below
                out["error"] = e

        t = threading.Thread(target=go, name="ns-voice-call", daemon=True)
        t.start()
        while t.is_alive() and not self.ctl.cancelled():
            t.join(POLL_S)
        if t.is_alive():
            self.stop.set()
            end = time.monotonic() + GIVE_UP_S
            while t.is_alive() and time.monotonic() < end:
                self._cancel_service()
                t.join(POLL_S)
        if "value" in out:
            return out["value"]
        if self.stop.is_set() or "error" not in out:
            raise JobCancelled(self.owner)
        raise out["error"]
