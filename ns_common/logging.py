from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ns_common import homeguard
from ns_common.paths import Paths

Level = Literal["DEBUG", "INFO", "WARN", "ERROR"]


class NsLogger:
    def __init__(
        self,
        component: str,
        logs_dir: Path,
        *,
        echo: bool | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.component = component
        self.logs_dir = logs_dir
        self.echo = (os.environ.get("NS_LOG_STDERR") == "1") if echo is None else echo
        self.clock = clock or (lambda: datetime.now(UTC))
        # Card version-mismatch-writes: a reading command that looks at an install of ANOTHER version
        # (`homeguard.enter` marked its home) writes nothing there: no logs folder, no line. Its words to the
        # owner are on the terminal; the logs of that install stay what its own programs wrote.
        self.mute = homeguard.reading(self.logs_dir.parent)
        self._write_failed = False  # the last write failed (said once on stderr, until a write works again)
        if not self.mute:
            self.logs_dir.mkdir(parents=True, exist_ok=True)

    def file_for(self, when: datetime) -> Path:
        return self.logs_dir / f"{self.component}-{when:%Y%m%d}.jsonl"

    def log(self, level: Level, event: str, msg: str = "", **data: Any) -> None:
        now = self.clock()
        rec = {
            "ts": now.isoformat(),
            "level": level,
            "component": self.component,
            "event": event,
            "msg": msg,
            "data": data,
        }
        line = json.dumps(rec, ensure_ascii=False, default=str)
        if not self.mute:
            self._append(self.file_for(now), line)
        if self.echo:
            extra = json.dumps(data, default=str)
            print(f"[{level}] {self.component} {event} {msg} {extra}", file=sys.stderr)

    def _append(self, target: Path, line: str) -> None:
        """Add a line to the day's file. A file that cannot be written (another program holds it, the disk is
        full) loses this line and does not stop the caller: a log line is never a reason for a job to fail. The
        first failure is said on stderr, once, until a write works again."""
        try:
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as e:
            if not self._write_failed and sys.stderr is not None:
                print(f"[WARN] {self.component} could not write {target}: {e}", file=sys.stderr)
            self._write_failed = True
        else:
            self._write_failed = False

    def debug(self, event: str, msg: str = "", **data: Any) -> None:
        self.log("DEBUG", event, msg, **data)

    def info(self, event: str, msg: str = "", **data: Any) -> None:
        self.log("INFO", event, msg, **data)

    def warn(self, event: str, msg: str = "", **data: Any) -> None:
        self.log("WARN", event, msg, **data)

    def error(self, event: str, msg: str = "", **data: Any) -> None:
        self.log("ERROR", event, msg, **data)

    @contextmanager
    def timed(self, event: str, **data: Any) -> Iterator[None]:
        t0 = time.perf_counter()
        self.info(f"{event}_start", **data)
        try:
            yield
        finally:
            self.info(f"{event}_end", duration_s=round(time.perf_counter() - t0, 3), **data)


def get_logger(component: str, paths: Paths) -> NsLogger:
    return NsLogger(component, paths.logs)
