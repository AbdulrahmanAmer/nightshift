"""What a stage has finished, item by item (T04): a chapter's footage, a chapter's video, one Short.

A stage that makes several things writes its output file when all of them are there. This file, next to them,
says after each one that it is done and from what it was made (`key`), so a stage that stopped half way goes
on with the first item that is missing. An item is made again when what it is made from changed, or when one
of its files is gone or has another size (a file cut off by a power cut).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from ns_common.atomic import read_text_retry
from ns_studio.context import JobContext


def key_of(*parts: Any) -> str:
    """A hash of everything an item is made from: JSON values, and files (`Path`) by their bytes."""
    hsh = hashlib.sha256()
    for p in parts:
        if isinstance(p, Path):
            hsh.update(p.read_bytes() if p.is_file() else b"-")
        else:
            hsh.update(json.dumps(p, sort_keys=True, default=str).encode())
        hsh.update(b"\0")
    return hsh.hexdigest()


def _size(path: str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return -1


class ItemProgress:
    """The finished items of one stage, saved in the job file `name` after each one."""

    def __init__(self, ctx: JobContext, name: str) -> None:
        self.ctx = ctx
        self.name = name
        try:
            data = json.loads(read_text_retry(ctx.file(name)))
        except (OSError, ValueError):  # none yet, or unreadable: every item is made
            data = {}
        self.items: dict[str, dict[str, Any]] = (
            {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}
        )

    def get(self, item: str, key: str) -> dict[str, Any] | None:
        """What was kept for `item` when it was finished from the same things and its files are whole."""
        entry = self.items.get(item)
        if entry is None or entry.get("key") != key:
            return None
        files = entry.get("files")
        if not isinstance(files, dict) or any(size < 0 or _size(f) != size for f, size in files.items()):
            return None
        self.ctx.log.info("item_kept", f"{item} is finished and is kept", job_id=self.ctx.job_id, item=item)
        return entry

    def put(self, item: str, key: str, files: Sequence[Path] = (), **kept: Any) -> None:
        """`item` is finished: save it with its `files` and what the stage needs of it later (`kept`)."""
        self.items[item] = {"key": key, "files": {str(f): _size(str(f)) for f in files}, **kept}
        self.ctx.write_json(self.name, self.items)
