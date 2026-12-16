"""Which failures pass by themselves, and the bounded wait before a stage is tried again (T04).

The ONE place that tells a passing cause (the network, an engine that restarts, a card in use) from a lasting
one (a wrong key, a story that breaks a rule, a bug), by its code in `contracts/errors.json`. Two readers:
`orchestrator.run_job` tries the stage again after a pause (`Tries`), and the nightly leaves a job that still
stopped on such a cause for the next night (`passes`, `daily._keep_for_next_night`). A stage tried again keeps
what it saved (drafts, voice files, footage, finished videos), so it goes on at the item that failed.
"""

from __future__ import annotations

import time

import httpx

from ns_common.errors import NsError
from ns_studio.context import JobContext
from ns_studio.text.llm_retry import transient

#: Codes whose cause passes by itself, and whether the stage waits and tries again. False: the engine has
#: already waited for the card as long as this run may (`acquire`), so only a later run helps.
PASSING: dict[str, bool] = {
    "NS-E201": False,  # the card is in use by another task
    "NS-E202": True,  # an engine service is down or restarting
    "NS-E203": True,  # a service did not answer in time after its start
    "NS-E208": False,  # other programs hold the card's memory
    "NS-E301": True,  # the story model gave no answer
    "NS-E310": True,  # the voice service gave no answer
    "NS-E316": True,  # the embed service gave no answer
    "NS-E503": True,  # no network, or the site is failing
    "NS-E504": True,  # the footage site's limit
}
#: The pauses before the second, third and fourth try of a stage: about 7 minutes in all. The footage
#: sources' own retries come on top of it.
WAITS_S: tuple[float, ...] = (30.0, 120.0, 270.0)
_sleep = time.sleep


def passes(err: BaseException) -> bool:
    """True when the cause of `err` is one that passes by itself: the job is worth continuing later."""
    if not isinstance(err, NsError) or err.code not in PASSING:
        return False
    cause = err.__cause__
    if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code < 500:
        return False  # the service is up and refuses this request: it would refuse it again
    return not isinstance(cause, ImportError)  # a part that is not installed


class Tries:
    """The tries of one stage: `again(err)` waits and says True, or False when the error must be raised."""

    def __init__(self, ctx: JobContext, stage: str) -> None:
        self.ctx = ctx
        self.stage = stage
        self.made = 0

    @staticmethod
    def worth(err: NsError) -> bool:
        """Whether a pause can help `err`. An NS-E301 that was a timeout is not tried again at once (it held
        the card for ten minutes already, `llm_retry.transient`)."""
        return passes(err) and PASSING[err.code] and (err.code != "NS-E301" or transient(err))

    def again(self, err: NsError) -> bool:
        """Wait and say True when the stage is to be tried again after `err`. Bounded by `WAITS_S`; every
        wait and the giving up are logged."""
        if not self.worth(err):
            return False
        if self.made >= len(WAITS_S):
            self.ctx.log.error("stage_retries_spent", err.detail[:300], code=err.code, stage=self.stage,
                               tries=self.made + 1, job_id=self.ctx.job_id)
            return False
        wait = WAITS_S[self.made]
        self.made += 1
        self.ctx.log.warn("stage_retry", err.detail[:300], code=err.code, stage=self.stage, retry=self.made,
                          of=len(WAITS_S), wait_s=wait, job_id=self.ctx.job_id)
        _sleep(wait)
        return True
