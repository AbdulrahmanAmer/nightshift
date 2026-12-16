"""The Shorts a master-first job left out, whoever left them out (T04).

A Short that cannot be made or fails a check is left out and the master and the other Shorts are kept
(NS-W406). Each stage that drops writes its own list, so a stage that runs again changes only its own:
`render/dropped.json` (the Short could not be made), `qc/dropped.json` (a failed check; it also repeats the
first list, for the owner) and `policy_dropped.json` (the final gate). `render/report.json` stays what was
rendered; what is published is `kept_items`.
"""

from __future__ import annotations

import json
from typing import Any

from ns_common.atomic import read_text_retry
from ns_studio.context import JobContext

RENDER_DROPPED = "render/dropped.json"
QC_DROPPED = "qc/dropped.json"
POLICY_DROPPED = "policy_dropped.json"


def read_dropped(ctx: JobContext, name: str) -> dict[str, str]:
    """One stage's list: item -> why (none: empty)."""
    if not ctx.file(name).exists():
        return {}
    data = json.loads(read_text_retry(ctx.file(name)))  # unreadable: an error, never published
    return {str(k): str(v) for k, v in data.items()}


def dropped_items(ctx: JobContext) -> dict[str, str]:
    """Every item left out so far and why."""
    out: dict[str, str] = {}
    for name in (RENDER_DROPPED, QC_DROPPED, POLICY_DROPPED):
        out |= read_dropped(ctx, name)
    return out


def write_dropped(ctx: JobContext, name: str, dropped: dict[str, str]) -> None:
    """Replace one stage's list (none: the list of an earlier pass goes)."""
    if dropped:
        ctx.write_json(name, dropped)
    else:
        ctx.file(name).unlink(missing_ok=True)


def kept_items(ctx: JobContext, rendered: dict[str, Any]) -> dict[str, Any]:
    """The items of a render report that are published: all but the ones left out."""
    out = dropped_items(ctx)
    return {item: info for item, info in rendered.items() if item not in out}


def say_dropped(ctx: JobContext, item: str, reason: str, why: str) -> None:
    """The one log line of a Short that is left out."""
    ctx.log.warn("short_dropped", f"{item} {why} ({reason}) and is left out; the rest is kept",
                 code="NS-W406", job_id=ctx.job_id, item=item, reason=reason)
