"""Resumable, verified downloads for the installer (component C1, spec 21.7).

Every download: HEAD for the size, stream to ``<file>.part`` with HTTP ``Range`` resume, SHA256 verify
(``NS-E109``), atomic rename, capped exponential backoff between attempts, two files at a time.
``models_source`` folder mode copies files whose name and SHA256 match instead of downloading them, and so
does the ``files`` folder beside INSTALL.cmd for every pinned file, programs included (``run_plan``).

Crash and rerun rules (the installer may be closed or killed at any moment, then INSTALL.cmd run again):

* a verified file (``.ok`` marker whose size and mtime still match) is skipped with two stat calls and no
  network traffic; a marker whose file was deleted or changed is ignored;
* a ``.part`` is resumed from its size on disk (``Range``); one longer than the server's size, one the server
  answers with 416, or one the server will not resume (200 instead of 206) restarts from zero;
* a finished file whose marker was lost (crash between rename and marker) is hashed locally and adopted, not
  downloaded again;
* a wrong hash removes the ``.part`` and tries once more, then ``NS-E109``;
* a full disk is ``NS-E104`` with the free space, never a retry loop;
* a download site that answers 5xx, 408, 425 or 429 (GitHub's 504 incident) is waited out for
  ``SITE_WINDOW_S`` (ten minutes of continuous outage: a fetch that gets bytes onto the disk starts the window
  anew) with backoff 2, 4, 8 ... 60 s or ``Retry-After``, whichever is larger; every wait is reported (host,
  status, time left) and the end is ``NS-E105`` naming the host and status, saying it is the site's side and
  that a later try continues. 404, 403 and other 4xx, a wrong size and a wrong hash stop at once;
* network trouble (no data for 60 s, a dropped or refused connection) has a window too (card download-outage,
  N1): a file is given up only when BOTH its attempts (three by default) are used AND the trouble has lasted
  ``NETWORK_WINDOW_S`` (ten minutes) without progress. Progress is ``PROGRESS_MIN_BYTES`` (1 MiB) more on disk
  than at the previous failure; it starts the window and the attempts anew, a trickle below it starts nothing.
  The give-up is ``NS-E105`` with ``side="network"`` saying for how long no data came;
* in a plan (``run_plan``), once one file used its network window up, the files that start later in that pass
  get one try and no window (N2); after the pass, the files the network stopped are tried again in another
  pass once the network answers (at most ``PASS_WAIT_S`` of waiting), and passes go on while the pass before
  got a file further (N3). Every wait, every file given up for now and every pass is said and logged (N4);
* Stop and Pause keep the ``.part`` and hold no file handle or connection while waiting.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import socket
import threading
import time
import zipfile
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx

from installer.stage2.devmode import STUB_BYTES
from installer.stage2.errors import make_error
from installer.stage2.web.filesdir import KIT_HINT, copy_checked, find, label, take, url_leaf
from ns_common import story_model
from ns_common.avblock import is_blocked_error
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import HfFile, LlmCustom, LlmFile, Manifest
from ns_common.paths import Paths
from ns_common.sizes import size_text

HF = "https://huggingface.co"
CHUNK = 1 << 20                  # hashing and copying
STALL_TIMEOUT_S = 60.0           # no bytes for this long aborts the attempt (network error, retried)
PROGRESS_BYTES = 1 << 16         # progress is reported every 64 KiB ...
PROGRESS_INTERVAL_S = 0.25       # ... or every 250 ms, whichever comes first (while bytes are arriving)
DEFAULT_RETRIES = 3              # attempts per file (network trouble also needs its window used up, N1)
MAX_RETRIES = 5                  # a caller can ask for more, never gets more
NETWORK_WINDOW_S = 600.0         # network trouble is waited out for about this long without progress (N1)
PROGRESS_MIN_BYTES = 1 << 20     # more on disk than at the previous failure: the window and attempts restart
PASS_WAIT_S = 600.0              # before another pass the network is waited for at most this long (N3)
BACKOFF_CAP_S = 30.0             # wait before attempt n+1 is min(2 ** n, this)
HASH_ATTEMPTS = 2                # a wrong hash is downloaded once more from scratch, then NS-E109
OFFLINE_WAIT_S = 120.0           # after a network error wait up to this long for the internet first
OFFLINE_PROBE_TIMEOUT_S = 5.0    # one reachability probe
MAX_OFFLINE_WAITS = 12           # waits that ended with the network back (per file) that are not attempts
SITE_WINDOW_S = 600.0            # a download site's 5xx or 429 is waited out for about this long (D-13)
SITE_BACKOFF_CAP_S = 60.0        # outage wait n is min(2 ** n, this), or Retry-After if longer
RETRY_AFTER_CAP_S = 300.0        # a Retry-After longer than this is shortened to it
SITE_SLICE_S = 5.0               # a long wait is slept in slices so Stop is seen within this long
ProgressFn = Callable[[int, int | None], None]
RetryFn = Callable[[int, str, float], None]
Tier = Literal["small", "balanced", "best"]

# Whisper (CTranslate2) side files next to model.bin. The manifest pins only model.bin.
WHISPER_REQUIRED = ("config.json", "tokenizer.json")
WHISPER_OPTIONAL = ("preprocessor_config.json", "vocabulary.json", "vocabulary.txt")


@dataclass(frozen=True)
class DownloadItem:
    """One file to fetch. ``kind="zip"`` items are extracted into ``extract_to`` and ``expect`` is checked."""

    name: str
    url: str
    dest: Path
    sha256: str | None = None
    size: int | None = None
    kind: Literal["file", "zip", "nupkg"] = "file"
    extract_to: Path | None = None
    expect: tuple[str, ...] = ()
    optional: bool = False
    # kind="nupkg": (file name written into ``extract_to``, candidate archive paths in preference order).
    members: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # A dev install (docs/DEV_MODE.md) writes a small placeholder file instead of fetching ``url``.
    stub: bool = False


@dataclass
class PlanResult:
    """What ``run_plan`` did, by item name."""

    downloaded: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    missing_optional: list[str] = field(default_factory=list)
    failed: dict[str, NsError] = field(default_factory=dict)


class Reporter(Protocol):
    """Receives progress for the overall and per-file bars (rich implementation lives in ``ui``)."""

    def start(self, name: str, total: int | None) -> None:
        """A file started."""

    def update(self, name: str, done: int, total: int | None) -> None:
        """Bytes done so far for a file."""

    def finish(self, name: str, outcome: str) -> None:
        """A file ended with outcome downloaded, copied, skipped, missing or failed."""

    # Optional: ``retrying(name, attempt, reason, wait_s)`` is called before a retry wait (reason stall,
    # network, offline or hash) and once with reason ``later`` (wait 0) when the network stopped a file for
    # this pass and it is tried again after the other files. A reporter without it simply is not told.
    # Optional: ``check_stop()`` raises when Stop was pressed; called between the slices of the wait before
    # another pass, where no file reports progress.
    # Optional: ``site_wait(name, host, status, wait_s, left_s)`` is called before each wait for a download
    # site that answers 5xx or 429; a reporter without it gets ``retrying(name, n, "site", wait_s)``.


# --------------------------------------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class SiteWait:
    """One wait for a download site that answers 5xx or 429: who, what it said, how long, window left."""

    host: str
    status: int
    wait_s: float
    left_s: float
    tries: int                      # outage retries so far, this one included


SiteWaitFn = Callable[[SiteWait], None]


def is_site_side(status: int) -> bool:
    """True for the answers that are the download site's own trouble and pass by themselves: 5xx, 408 (request
    timeout), 425 (too early) and 429 (rate limit)."""
    return status >= 500 or status in (408, 425, 429)


def retry_after_seconds(value: str | None, *, now: datetime | None = None) -> float | None:
    """A ``Retry-After`` header (seconds or an HTTP date) in seconds; None if absent or unreadable."""
    text = (value or "").strip()
    if not text:
        return None
    if text.isdigit():
        return float(text)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def left_text(left_s: float) -> str:
    """Time left of the window: ``7 min left`` (rounded up) or ``30 s left``."""
    if left_s >= 60:
        return f"{int(-(-left_s // 60))} min left"
    return f"{int(max(left_s, 0))} s left"


def site_wait_text(host: str, status: int, wait_s: float, left_s: float) -> str:
    """The wait line: ``github.com answers 504 (their side). Trying again in 40 s, 7 min left``."""
    return f"{host} answers {status} (their side). Trying again in {int(wait_s)} s, {left_text(left_s)}"


def site_error(url: str, status: int, phrase: str, waited_s: float) -> NsError:
    """NS-E105 after the whole window: names the host and the status, says whose side it is and what to do."""
    host = urlsplit(url).hostname or url
    answer = f"{status} {phrase}".strip()
    # a file that came after the window was used up never waited: it says so instead of "for 0 min"
    how_long = f"for {round(waited_s / 60)} min" if waited_s >= 60 else "and was still not answering"
    detail = (
        f"{host} answered {answer} {how_long}. That is the download site's side, not this PC. "
        "Try again later: what is already downloaded is kept and the download continues where it stopped."
    )
    return make_error("NS-E105", detail, status=status, host=host, side="site", waited_s=round(waited_s))


def refused_error(url: str, status: int, phrase: str) -> NsError:
    """NS-E105 for a 4xx other than a rate limit: the site refused this file, waiting will not change it."""
    host = urlsplit(url).hostname or url
    answer = f"{status} {phrase}".strip()
    detail = f"{host} answered {answer} for {url}"
    return make_error("NS-E105", detail, status=status, host=host, side="request")


def span_text(seconds: float) -> str:
    """A span of time in plain words: ``10 min`` (rounded) or ``45 s``."""
    return f"{round(seconds / 60)} min" if seconds >= 60 else f"{int(seconds)} s"


def network_error(url: str, waited_s: float, cause: NsError | None) -> NsError:
    """NS-E105 when network trouble outlasted the window (N1): says for how long no data came and that what is
    downloaded is kept. ``waited_s`` 0 is a file that had one try because another one already used the window
    up (N2). Names no INSTALL.cmd: ``ns models get`` and the dashboard raise it too."""
    host = urlsplit(url).hostname or url
    how = f"No data came from {host}" + (f" for {span_text(waited_s)}" if waited_s >= 1 else "")
    why = f" ({cause.detail})" if cause is not None and cause.detail else ""
    detail = (
        f"{how}{why}. The internet connection dropped or carries no data. What is already downloaded is "
        "kept and a later try continues where it stopped."
    )
    return make_error("NS-E105", detail, host=host, side="network", waited_s=round(waited_s))


RETRY_TEXTS = {
    "stall": "No data came for a while. Trying again in {wait} s",
    "network": "The connection dropped. Trying again in {wait} s",
    "offline": "No internet right now. Checking again in {wait} s",
    "hash": "The file failed its check. Downloading it again in {wait} s",
    "site": "The download site is in trouble. Trying again in {wait} s",
    "later": "The internet stopped this file. The other files go on, and this one is tried again at the end",
}


def retry_text(reason: str, wait_s: float) -> str:
    """The plain line for a wait before a retry (console, plain lines and the log)."""
    text = RETRY_TEXTS.get(reason, "The download stopped. Trying again in {wait} s")
    return text.format(wait=int(wait_s))


def hf_url(repo: str, revision: str, file: str) -> str:
    """Hugging Face file URL: https://huggingface.co/<repo>/resolve/<revision>/<file>."""
    return f"{HF}/{repo}/resolve/{revision}/{file}"


def sha256_file(path: Path, chunk: int = CHUNK, *, progress: ProgressFn | None = None) -> str:
    """Hex SHA256 of a file; ``progress(bytes read, total)`` after each chunk when given. The file is opened
    for reading only (Python shares read and write on Windows, so a model an engine has open is read too)."""
    h = hashlib.sha256()
    total = path.stat().st_size if progress is not None else None
    done = 0
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                return h.hexdigest()
            h.update(block)
            if progress is not None:
                done += len(block)
                progress(done, total)


def _part(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part")


def _marker(dest: Path) -> Path:
    return dest.with_name(dest.name + ".ok")


def write_marker(dest: Path, digest: str | None, *, hashed: bool = True) -> None:
    """Record that ``dest`` was verified (size + mtime), so reruns skip it without rehashing.

    ``hashed_at`` (UTC) says when its SHA256 was last read and matched: only when ``digest`` was really
    computed from the file (``hashed``; a simulated fetch writes the pin it was given). A marker of 0.1.14 has
    none and reads as never checked by hash (card model-file-damaged)."""
    st = dest.stat()
    data: dict[str, Any] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}
    if digest is not None and hashed:
        # compared with a Repair's start (`model_repair.begin`) at the same precision: a file hashed in the
        # second the Repair began is not taken for one hashed by it
        data["hashed_at"] = datetime.now(UTC).isoformat(timespec="microseconds")
    _marker(dest).write_text(json.dumps(data), encoding="utf-8")


def hashed_at(dest: Path) -> str | None:
    """When the marker says ``dest`` was last hashed, while the marker still matches the file; else None."""
    if not marker_matches(dest):
        return None
    try:
        value = json.loads(_marker(dest).read_text(encoding="utf-8")).get("hashed_at")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def marker_digest(dest: Path) -> str | None:
    """The SHA256 the marker recorded for ``dest``, while the marker still matches the file; else None.

    Every release writes the digest it compared (0.1.15-rc5 and older write no ``hashed_at``), so this is how
    a model check tells a file setup verified on a home made by an older release (block G review 1, B2)."""
    if not marker_matches(dest):
        return None
    try:
        value = json.loads(_marker(dest).read_text(encoding="utf-8")).get("sha256")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value else None


def is_verified(dest: Path, sha256: str | None) -> bool:
    """True when ``dest`` exists and its marker matches size, mtime and the expected hash.

    Two small reads and a stat, no hashing and no network: a rerun checks thousands of files in well under a
    second each. A marker whose file is gone, or whose size or mtime moved on, counts for nothing.
    """
    try:
        st = dest.stat()
        marker = json.loads(_marker(dest).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(marker, dict):
        return False
    if marker.get("size") != st.st_size or marker.get("mtime_ns") != st.st_mtime_ns:
        return False
    if sha256 is not None and (marker.get("sha256") or "").lower() != sha256.lower():
        return False
    return True


def marker_matches(dest: Path) -> bool:
    """True when ``dest`` has a marker whose size and mtime still match (the hash is not compared)."""
    return is_verified(dest, None)


def is_disk_full(e: OSError) -> bool:
    """True for ENOSPC and the Windows disk-full codes (ERROR_DISK_FULL 112, ERROR_HANDLE_DISK_FULL 39)."""
    return e.errno == errno.ENOSPC or getattr(e, "winerror", None) in (39, 112)


def disk_full_error(dest: Path, cause: OSError | None = None) -> NsError:
    """NS-E104 for a write that ran out of space, with the free space left at the destination."""
    probe = Path(dest).parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free: int | None = shutil.disk_usage(probe).free
    except OSError:
        free = None
    where = f"{human_bytes(free)} free at {probe}" if free is not None else f"at {probe}"
    return make_error(
        "NS-E104",
        f"{Path(dest).name}: the disk is full ({where}); free some space and run INSTALL.cmd again",
        free_bytes=free, path=str(probe),
    )


def human_bytes(n: float) -> str:
    """Readable size such as ``9.0 GB`` in Windows units: the one formatter, ``ns_common.sizes``."""
    return size_text(n)


def eta_text(total_bytes: int, mbit_per_s: float = 50.0) -> str:
    """Rough download time at an assumed line speed, for the pre-download message."""
    seconds = total_bytes * 8 / (mbit_per_s * 1_000_000)
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds / 3600:.1f} hours"


def _new_client() -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, read=STALL_TIMEOUT_S))


# --------------------------------------------------------------------------------------------------------
# single file
# --------------------------------------------------------------------------------------------------------
def blocked_error(path: Path | str, what: str) -> NsError:
    """NS-E113 (antivirus or policy blocked a file) for ``path``, with the allow-list hint of the error code.

    Windows answers a quarantined file with WinError 225, and a scanner that deletes a program a moment
    after it was written leaves a file that is simply gone. Neither is a network problem or a damaged file.
    """
    return make_error("NS-E113", f"{Path(path).name} {what}", path=str(path))


def removed_after_unpack(item: DownloadItem) -> list[str]:
    """The files of an unpacked zip item that are gone although its ``.done`` flag says it was unpacked."""
    target = item.extract_to
    if target is None or not (target / f".ns-{item.name}.done").exists():
        return []
    return [e for e in item.expect if not (target / e).exists()]


def head_info(http: httpx.Client, url: str) -> tuple[int, int | None]:
    """HEAD ``url``: ``(status, size in bytes)``; the size is None when the server does not say.

    Hugging Face answers a ``resolve`` URL with a redirect whose ``x-linked-size`` header is the real file
    size, so redirects are not followed when that header is there. Raises ``httpx.HTTPError`` when the site
    cannot be reached. ``s03`` and the custom-model check of the setup window share this logic.
    """
    r = http.head(url, follow_redirects=False)
    if r.is_redirect:
        linked = r.headers.get("x-linked-size", "")
        if linked.isdigit():
            return 200, int(linked)
        r = http.head(url, follow_redirects=True)
    length = r.headers.get("content-length", "")
    return r.status_code, int(length) if length.isdigit() else None


def _content_range_start(value: str) -> int | None:
    """The first byte of a ``Content-Range: bytes S-E/T`` header; None when absent or unreadable."""
    try:
        return int(value.split("=")[-1].split()[-1].split("-")[0])
    except (ValueError, IndexError):
        return None


def _fetch_once(
    http: httpx.Client,
    url: str,
    dest: Path,
    sha256: str | None,
    *,
    resume: bool,
    progress: ProgressFn | None,
    size: int | None,
    chunk: int,
    gate: threading.Event | None = None,
    stall_timeout: float = STALL_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = _part(dest)
    total = size
    try:
        status, head_size = head_info(http, url)
        if status == 404:
            raise make_error("NS-E105", f"{url}: HTTP 404", status=404)
        if status < 400 and head_size:
            total = head_size
    except httpx.HTTPError:
        pass  # the GET below decides whether the site is really unreachable

    # A finished file whose marker was lost (a crash between the rename and the marker): hash it here, on the
    # local disk, instead of downloading gigabytes again. Without a pinned hash the size has to match.
    if dest.is_file() and not part.exists():
        mine = dest.stat().st_size
        if (sha256 is not None and sha256_file(dest) == sha256.lower()) or (
            sha256 is None and total is not None and mine == total
        ):
            if progress:
                progress(mine, mine)
            write_marker(dest, sha256.lower() if sha256 else None)
            return

    if not resume and part.exists():
        part.unlink()
    have = part.stat().st_size if part.exists() else 0
    if total is not None and have > total:
        part.unlink()
        have = 0

    if progress:
        progress(have, total)
    # No bytes for ``stall_timeout`` seconds raises httpx.ReadTimeout: the attempt is a network error.
    timeout = httpx.Timeout(30.0, read=stall_timeout)
    while total is None or have < total:
        paused = False
        headers = {"Range": f"bytes={have}-"} if have else {}
        with http.stream("GET", url, headers=headers, timeout=timeout) as r:
            if r.status_code == 404:
                raise make_error("NS-E105", f"{url}: HTTP 404", status=404)
            if r.status_code == 416:
                if have and r.headers.get("content-range", "").endswith(f"/{have}"):
                    break                       # "bytes */N" with N = our size: the .part is the whole file
                part.unlink(missing_ok=True)
                if not have:
                    raise OSError("the server answered 416 to a request without a range")
                have = 0                        # the range is out of bounds: start again, no retry is used
                if progress:
                    progress(0, total)
                continue
            r.raise_for_status()
            if have and (
                r.status_code != 206
                or _content_range_start(r.headers.get("content-range", "")) not in (None, have)
            ):
                have = 0  # the server ignored Range (or sent another part) and is sending the whole file
                if progress:
                    progress(0, total)
            if total is None and r.headers.get("content-length"):
                total = have + int(r.headers["content-length"])
            done = have
            last_t, last_done = clock(), done
            with part.open("ab" if have else "wb") as fh:
                for block in r.iter_bytes():
                    fh.write(block)
                    done += len(block)
                    if gate is not None and not gate.is_set():
                        paused = True       # Pause: stop after this block, close the file and the connection
                        break
                    if progress:
                        now = clock()
                        if done - last_done >= chunk or now - last_t >= PROGRESS_INTERVAL_S:
                            progress(done, total)
                            last_t, last_done = now, done
        have = part.stat().st_size
        if not paused or gate is None:
            break
        if progress:
            progress(have, total)
        gate.wait()                         # Resume: reconnect with Range from the bytes on disk

    got = part.stat().st_size
    if total is not None and got != total:
        raise OSError(f"incomplete download: {got} of {total} bytes")
    if progress:
        progress(got, total)
    digest = sha256_file(part)
    if sha256 is not None and digest != sha256.lower():
        part.unlink(missing_ok=True)
        raise make_error("NS-E109", f"{dest.name}: expected {sha256[:12]}..., got {digest[:12]}...")
    os.replace(part, dest)
    try:
        write_marker(dest, digest)
    except FileNotFoundError as e:      # the scanner took the file between the rename and the marker
        raise blocked_error(dest, "disappeared right after it was downloaded") from e
    if not dest.is_file():
        raise blocked_error(dest, "disappeared right after it was downloaded")


def network_is_up(url: str, timeout: float = OFFLINE_PROBE_TIMEOUT_S) -> bool:
    """True when a TCP connection to the host of ``url`` can be opened (DNS, route and the site's port)."""
    parts = urlsplit(url)
    host = parts.hostname or "huggingface.co"
    try:
        socket.create_connection((host, parts.port or 443), timeout=timeout).close()
    except OSError:
        return False
    return True


def wait_for_network(
    url: str, *, sleep: Callable[[float], None], probe: Callable[[str], bool] = network_is_up,
    limit: float = OFFLINE_WAIT_S, on_wait: Callable[[float], None] | None = None,
) -> str:
    """Probe the network after a failed transfer, with backoff (2, 4, 8 ... 30 s) for up to ``limit`` seconds.

    Returns ``"up"`` when it was reachable at the first probe (the failure was the site's, so the attempt
    counts), ``"back"`` when it came back while waiting (a PC that slept and woke: the attempt does not
    count) and ``"down"`` when it is still gone after ``limit`` seconds. The time waited is summed from the
    waits themselves, so a fake ``sleep`` makes the loop instant.
    """
    if probe(url):
        return "up"
    waited, step = 0.0, 2.0
    while waited < limit:
        wait = min(step, BACKOFF_CAP_S, limit - waited)
        if on_wait is not None:
            on_wait(wait)
        sleep(wait)
        waited += wait
        step *= 2
        if probe(url):
            return "back"
    return "down"


def _wait_checked(
    sleep: Callable[[float], None], wait: float, progress: ProgressFn | None, dest: Path, size: int | None
) -> None:
    """Sleep ``wait`` seconds; a long wait is cut into slices of ``SITE_SLICE_S`` and ``progress`` is called
    between them, so Stop (it raises from the progress hook) is seen within a few seconds."""
    if wait <= SITE_SLICE_S or progress is None:
        sleep(wait)
        return
    part = _part(dest)
    remaining = wait
    while remaining > 0:
        step = min(SITE_SLICE_S, remaining)
        sleep(step)
        remaining -= step
        progress(part.stat().st_size if part.exists() else 0, size)


def download(
    url: str,
    dest: Path,
    sha256: str | None,
    *,
    resume: bool = True,
    progress: ProgressFn | None = None,
    client: httpx.Client | None = None,
    size: int | None = None,
    retries: int = DEFAULT_RETRIES,
    sleep: Callable[[float], None] = time.sleep,
    chunk: int = PROGRESS_BYTES,
    gate: threading.Event | None = None,
    stall_timeout: float = STALL_TIMEOUT_S,
    on_retry: RetryFn | None = None,
    clock: Callable[[], float] = time.monotonic,
    on_site_wait: SiteWaitFn | None = None,
    site_window_s: float = SITE_WINDOW_S,
    network_window_s: float = NETWORK_WINDOW_S,
) -> Path:
    """Download ``url`` to ``dest`` with resume, SHA256 check and atomic rename.

    Raises NS-E109 when the hash is wrong twice (the first wrong file is removed and fetched again from zero),
    NS-E105 when the network trouble outlasts its window (below; 404 is not retried) and NS-E104 when the
    disk is full (not retried: the ``.part`` stays for the next run).

    Network trouble (reasons ``network`` and ``stall``) gives the file up only when BOTH hold: ``retries``
    attempts were used (at most ``MAX_RETRIES``) and the trouble has lasted ``network_window_s`` (ten minutes)
    without progress. Progress is ``PROGRESS_MIN_BYTES`` more on disk than at the previous failure: it starts
    the window and the attempts anew. The window is measured by ``clock`` and by the waits themselves (backoff
    and offline waits), whichever is larger; a pause before a try does not count (a pause that lands in a
    backoff or offline wait lets that one wait count, at most 120 s). The error is NS-E105 with
    ``side="network"``. ``network_window_s`` 0 or less: one try, no wait (a plan whose line is already known
    to be dead, N2).

    ``gate`` is the setup window's pause switch (set = running, cleared = paused). It is checked after every
    block that arrives (64 KiB at most), so Pause takes effect inside the file: the file and the connection
    are closed and, on Resume, the connection is reopened with ``Range`` from the bytes on disk. It is also
    waited on before every attempt, and an attempt that failed while it was cleared does not count, so a long
    pause cannot use up the retries.

    ``progress`` is called every ``chunk`` bytes (64 KiB) or every 250 ms, whichever comes first, and once at
    the end. A transfer that delivers no bytes for ``stall_timeout`` seconds (60 by default) is aborted and
    counts as a network error: the next attempt follows after the backoff (2, 4, 8 ... capped at 30 s) and
    resumes with ``Range``. ``on_retry`` is told ``(attempt, reason, wait seconds)`` before each wait; reason
    is ``stall``, ``network``, ``offline`` (the network probe says down: waiting for it) or ``hash``. Stopping
    (an exception from ``progress``) keeps the ``.part``.

    A download site that answers 5xx or 429 is not an attempt: it is waited out for ``site_window_s`` (ten
    minutes) with the backoff 2, 4, 8 ... 60 s, or the site's ``Retry-After`` when that is longer (at most
    ``RETRY_AFTER_CAP_S``). ``on_site_wait`` is told a ``SiteWait`` before each wait. The window is measured
    by ``clock`` and by the waits themselves, whichever is larger, so a fake ``sleep`` makes it instant. When
    it is used up the error is NS-E105 naming the host and the status, saying it is the site's side and that a
    later try continues. A fetch that put bytes on the disk ends the outage: the next 5xx starts a window of
    its own. 408 and 425 count as the site's side too. Any other 4xx (403, 410 ...) is NS-E105 at once,
    without a wait.
    """
    dest = Path(dest)
    if is_verified(dest, sha256):
        if progress:
            n = dest.stat().st_size
            progress(n, n)
        return dest
    retries = max(1, min(int(retries), MAX_RETRIES))
    http = client or _new_client()
    last: NsError | None = None
    reason = "network"
    attempt = 0
    hash_failures = 0
    offline_waits = 0
    site_status, site_phrase, site_retry_after = 0, "", None
    site_started: float | None = None
    site_waited, site_tries = 0.0, 0
    part = _part(dest)
    last_size = part.stat().st_size if part.exists() else 0
    # the network window (N1): when the trouble began (None: no trouble since the last progress), what was
    # waited since, and the size on disk at the previous network failure (the progress baseline)
    net_started: float | None = None
    net_waited = 0.0
    net_base = last_size

    def offline_wait(wait_s: float) -> None:
        nonlocal net_waited
        net_waited += wait_s                # the offline wait's time counts into the window
        if on_retry is not None:
            on_retry(attempt, "offline", wait_s)

    try:
        while True:
            if gate is not None and not gate.is_set():
                held = clock()
                gate.wait()
                if net_started is not None:
                    net_started += clock() - held   # paused is not network trouble: the window waits too
            try:
                _fetch_once(
                    http, url, dest, sha256, resume=resume, progress=progress, size=size, chunk=chunk,
                    gate=gate, stall_timeout=stall_timeout, clock=clock,
                )
                return dest
            except NsError as e:
                if e.code != "NS-E109":
                    raise
                last, reason = e, "hash"
                hash_failures += 1
                if hash_failures >= HASH_ATTEMPTS:
                    raise
            except httpx.ReadTimeout:
                last = make_error("NS-E105", f"{url}: no data for {stall_timeout:g} s")
                reason = "stall"
            except OSError as e:
                if is_blocked_error(e):
                    raise blocked_error(dest, f"was blocked while it was downloaded ({e})") from e
                if is_disk_full(e):
                    raise disk_full_error(dest, e) from e
                last, reason = make_error("NS-E105", f"{url}: {e}"), "network"
            except httpx.HTTPStatusError as e:
                code = e.response.status_code
                if not is_site_side(code):
                    raise refused_error(url, code, e.response.reason_phrase) from e
                site_status, site_phrase = code, e.response.reason_phrase
                site_retry_after = retry_after_seconds(e.response.headers.get("retry-after"))
                last, reason = site_error(url, code, site_phrase, site_waited), "site"
            except httpx.HTTPError as e:
                last, reason = make_error("NS-E105", f"{url}: {e}"), "network"
            size_now = part.stat().st_size if part.exists() else 0
            if size_now > last_size:
                # the last fetch got bytes onto the disk: the site was answering, so a 5xx that follows is a
                # new outage with a window of its own (the ten minutes mean continuous trouble)
                site_started, site_waited, site_tries = None, 0.0, 0
            last_size = size_now
            if gate is not None and not gate.is_set():
                continue  # failed while paused: not a real attempt
            if reason == "site":
                # the site itself is in trouble (the network is fine): wait it out, no attempt is used
                site_started = clock() if site_started is None else site_started
                left = site_window_s - max(clock() - site_started, site_waited)
                if left <= 0:
                    raise site_error(url, site_status, site_phrase, site_window_s)
                site_tries += 1
                wait = min(float(2**site_tries), SITE_BACKOFF_CAP_S)
                if site_retry_after is not None:
                    wait = max(wait, min(site_retry_after, RETRY_AFTER_CAP_S))
                wait = min(wait, left)
                if on_site_wait is not None:
                    host = urlsplit(url).hostname or url
                    on_site_wait(SiteWait(host, site_status, wait, left - wait, site_tries))
                _wait_checked(sleep, wait, progress, dest, size)
                site_waited += wait
                continue
            if reason in ("network", "stall"):
                if size_now - net_base >= PROGRESS_MIN_BYTES:
                    # the file got further since the previous failure: a new outage, a new window and attempts
                    net_started, net_waited, attempt = None, 0.0, 0
                net_base = size_now
                if net_started is None:
                    net_started = clock()
                if network_window_s <= 0:
                    raise network_error(url, 0.0, last)     # N2: the line is known dead, one try only
                if offline_waits < MAX_OFFLINE_WAITS:
                    # a PC that woke from sleep has no network for a while: wait for it, do not burn the tries
                    online = wait_for_network(url, sleep=sleep, probe=network_is_up, on_wait=offline_wait)
                    if online == "back":
                        offline_waits += 1
                        continue
                attempt += 1
                trouble = max(clock() - net_started, net_waited)
                if attempt >= retries and trouble >= network_window_s:
                    raise network_error(url, trouble, last)
                wait = min(float(2**attempt), BACKOFF_CAP_S)
                if on_retry is not None:
                    on_retry(attempt, reason, wait)
                sleep(wait)
                net_waited += wait
                continue
            # a wrong hash (the second one raised above): an attempt, as before
            attempt += 1
            if attempt >= retries:
                assert last is not None
                raise last
            wait = min(float(2**attempt), BACKOFF_CAP_S)
            if on_retry is not None:
                on_retry(attempt, reason, wait)
            sleep(wait)
    finally:
        if client is None:
            http.close()


def _find_in_source(root: Path, name: str, max_depth: int = 4) -> list[Path]:
    return find(root, name, max_depth)


def copy_from_source(
    models_source: Path | str, dest: Path, sha256: str | None, *, progress: ProgressFn | None = None,
    size: int | None = None,
) -> bool:
    """Copy ``dest.name`` from a pre-downloaded folder when its SHA256 matches. True when copied.

    A file with no pinned hash matches on name alone, and on its size when that is known (``size``). A
    mismatching candidate is ignored (the caller then
    downloads the file), never copied. The copy itself is ``filesdir.copy_checked``: to ``<file>.copy``,
    hashed while it is written, renamed after the check, removed when Stop is pressed mid-copy.
    """
    root = Path(models_source)
    dest = Path(dest)
    if not root.is_dir():
        return False
    for src in _find_in_source(root, dest.name):
        try:
            digest = copy_checked(src, dest, sha256, progress, size)
        except OSError as e:
            if is_disk_full(e):
                raise disk_full_error(dest, e) from e
            raise
        if digest is not None:
            write_marker(dest, digest)
            return True
    return False


def extract_zip(zip_path: Path, target: Path) -> list[str]:
    """Extract ``zip_path`` into ``target`` refusing paths that escape it (zip-slip). Returns member names."""
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        for member in names:
            out = (root / member).resolve()
            if out != root and root not in out.parents:
                raise make_error("NS-E109", f"unsafe path in archive: {member}")
        zf.extractall(root)
    return names


def extract_members(archive: Path, target: Path, members: Iterable[tuple[str, tuple[str, ...]]]) -> list[str]:
    """Write only the named files of a zip/nupkg into ``target`` (flat). Returns the file names written.

    ``members`` is ``(file name, candidate archive paths)``; the first candidate present wins (archive paths
    compare case-insensitively). A missing file is NS-E109. Nothing else in the archive is touched.
    """
    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    with zipfile.ZipFile(archive) as zf:
        index = {n.lower(): n for n in zf.namelist()}
        for name, candidates in members:
            found = next((index[c.lower()] for c in candidates if c.lower() in index), None)
            if found is None:
                raise make_error("NS-E109", f"{archive.name}: lacks {' or '.join(candidates)}")
            (target / name).write_bytes(zf.read(found))
            written.append(name)
    return written


def pinned_sha256(value: str | None) -> str | None:
    """The pin's hash when it is a real 64-digit SHA256, else None (``TBD-release`` and friends)."""
    if value is not None and len(value) == 64 and all(c in "0123456789abcdefABCDEF" for c in value):
        return value.lower()
    return None


# NuGet package Microsoft.Web.WebView2: managed assemblies and the native loader the frameless host needs.
WEBVIEW2_MEMBERS: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (name, tuple(f"{folder}/{name}" for folder in folders))
    for name, folders in (
        ("Microsoft.Web.WebView2.Core.dll", ("lib/net462", "lib/net45")),
        ("Microsoft.Web.WebView2.Wpf.dll", ("lib/net462", "lib/net45")),
        ("WebView2Loader.dll", ("runtimes/win-x64/native",)),
    )
)

# The release bundle ships the same three DLLs in <app>/bin/webview2 (make_bundle.ps1 -WebView2Dir), so the
# first setup window already uses the frameless host. installer/webview2_files.json holds their SHA256 and the
# package version they came from (the release workflow checks them against the pinned nupkg).
WEBVIEW2_FILES_JSON = Path(__file__).resolve().parents[1] / "webview2_files.json"


def bundled_webview2(manifest: Manifest, app_path: Path, *, files_json: Path | None = None) -> Path | None:
    """``<app>/bin/webview2`` when it holds exactly the pinned DLLs (version and SHA256 match), else None."""
    pin = manifest.bins.get("webview2")
    if pin is None or pinned_sha256(pin.sha256) is None:
        return None
    try:
        spec = json.loads((files_json or WEBVIEW2_FILES_JSON).read_text(encoding="utf-8"))
        wanted = {name: str(entry["sha256"]).lower() for name, entry in spec["files"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if spec.get("version") != pin.version or set(wanted) != {name for name, _ in WEBVIEW2_MEMBERS}:
        return None
    folder = Path(app_path) / "bin" / "webview2"
    try:
        if any(sha256_file(folder / name) != digest for name, digest in wanted.items()):
            return None
    except OSError:
        return None
    return folder


def adopt_bundled_webview2(
    manifest: Manifest, app_path: Path, home: Path, *, files_json: Path | None = None
) -> bool:
    """Step s02: use the bundle's DLLs instead of downloading the nupkg.

    Copies them to ``<home>/bin/webview2`` and writes the same done flag an unpacked nupkg gets, so the plan
    reports the item as skipped. Returns False (nothing changed) when the bundle has no matching DLLs, and the
    nupkg is downloaded as before.
    """
    item = webview2_item(manifest, home)
    source = bundled_webview2(manifest, app_path, files_json=files_json)
    if item is None or source is None or item.extract_to is None:
        return False
    if is_done(item):
        return True
    target = item.extract_to
    target.mkdir(parents=True, exist_ok=True)
    for name in item.expect:
        (target / name).write_bytes((source / name).read_bytes())
    (target / f".ns-{item.name}.done").write_text("ok", encoding="utf-8")
    return True



# --------------------------------------------------------------------------------------------------------
# plans
# --------------------------------------------------------------------------------------------------------
def _hf_item(f: HfFile, dest_dir: Path, revision: str | None = None) -> DownloadItem:
    """A manifest file as a download item, fetched from its pinned commit (``main`` if it names none)."""
    name = Path(f.file).name
    return DownloadItem(
        name=name, url=hf_url(f.repo, revision or f.revision or "main", f.file), dest=dest_dir / name,
        sha256=f.sha256, size=f.bytes,
    )


def language_items(entry: LlmFile, dest_dir: Path) -> list[DownloadItem]:
    """The story model's file, and its projector when it reads pictures (``story_model.projector_name``)."""
    items = [_hf_item(entry, dest_dir)]
    name = story_model.projector_name(entry)
    if entry.projector is not None and name is not None:
        items.append(replace(_hf_item(entry.projector, dest_dir), name=name, dest=dest_dir / name))
    return items


def custom_item(custom: LlmCustom, dest_dir: Path) -> DownloadItem:
    """The user-named GGUF: downloaded from the repository's main branch, with no pinned SHA256 (NS-W113)."""
    name = Path(custom.file).name
    return DownloadItem(
        name=name, url=hf_url(custom.repo, "main", custom.file), dest=dest_dir / name, sha256=None,
        size=custom.size,
    )


def plan_bins(
    manifest: Manifest,
    profile: str,
    home: Path,
    *,
    include_code: bool = False,
    llama_pair: str | None = None,
) -> list[DownloadItem]:
    """Binaries for s02: llama.cpp build + cudart (or the CPU build), OpenCode when chosen, yt-dlp.exe."""
    paths = Paths(Path(home))
    dl = paths.home / "bin" / "_downloads"
    keys: list[tuple[str, tuple[str, ...]]]
    if profile == "cpu-dev":
        keys = [("llama_cpu", ("llama-server.exe",))]
    elif llama_pair == "cuda13":
        keys = [("llama_cuda13", ("llama-server.exe",)), ("cudart13", ())]
    else:
        keys = [("llama_cuda", ("llama-server.exe",)), ("cudart", ())]
    items: list[DownloadItem] = []
    for key, expect in keys:
        pin = manifest.bins.get(key)
        if pin is None:
            continue
        items.append(
            DownloadItem(
                name=key, url=pin.url, dest=dl / Path(pin.url).name, sha256=pin.sha256, kind="zip",
                extract_to=paths.bin_llama, expect=expect,
            )
        )
    if include_code and (pin := manifest.bins.get("opencode")) is not None:
        items.append(
            DownloadItem(
                name="opencode", url=pin.url, dest=dl / Path(pin.url).name, sha256=pin.sha256, kind="zip",
                extract_to=paths.bin_opencode, expect=("opencode.exe",),
            )
        )
    if (pin := manifest.bins.get("yt_dlp")) is not None:
        # One exe, not a zip: the Clipper's URL sources run bin\yt-dlp\yt-dlp.exe (CR-C8-10).
        items.append(
            DownloadItem(
                name="yt_dlp", url=pin.url, dest=paths.home / "bin" / "yt-dlp" / "yt-dlp.exe",
                sha256=pin.sha256,
            )
        )
    if (item := webview2_item(manifest, paths.home)) is not None:
        items.append(item)
    return items


def webview2_item(manifest: Manifest, home: Path) -> DownloadItem | None:
    """The WebView2 NuGet package, unpacked to ``bin\\webview2`` (three DLLs only).

    None when ``bins.webview2`` is absent or its sha256 is not pinned yet (``TBD-release``): the installer
    then skips it and the dashboard launcher uses the Edge/Chrome ``--app=`` window instead.
    """
    pin = manifest.bins.get("webview2")
    if pin is None or pinned_sha256(pin.sha256) is None:
        return None
    root = Path(home) / "bin"
    return DownloadItem(
        name="webview2", url=pin.url,
        dest=root / "_downloads" / f"microsoft.web.webview2.{pin.version}.nupkg",
        sha256=pin.sha256, kind="nupkg", extract_to=root / "webview2",
        expect=tuple(name for name, _ in WEBVIEW2_MEMBERS), members=WEBVIEW2_MEMBERS,
    )


def qwentts_item(manifest: Manifest, home: Path) -> DownloadItem | None:
    """The pinned qwentts.cpp zip, or None when the manifest pins no binary (bins.qwentts is null)."""
    pin = manifest.bins.get("qwentts")
    if pin is None:
        return None
    return release_zip_item("qwentts", pin.url, pin.sha256, Path(home))


#: Programs in the qwentts.cpp release zip (build-qwentts.yml packages them flat; there is no qwentts.exe).
QWENTTS_EXES = ("qwen-tts.exe", "qwen-codec.exe")


def release_zip_item(name: str, url: str, sha256: str | None, home: Path) -> DownloadItem:
    """A qwentts zip item (pinned or from the GitHub Releases fallback URL) extracted to bin\\qwentts."""
    root = Path(home) / "bin"
    return DownloadItem(
        name=name, url=url, dest=root / "_downloads" / f"{name}.zip", sha256=sha256, kind="zip",
        extract_to=root / "qwentts", expect=QWENTTS_EXES,
    )


def plan_models(
    manifest: Manifest,
    profile: str,
    tier: str,
    home: Path,
    *,
    include_voicedesign: bool = False,
    custom: LlmCustom | None = None,
    dev: bool = False,
    include_voice: bool = True,
) -> list[DownloadItem]:
    """Model files for s03: the LLM (the tier's, or the custom GGUF), embed, TTS GGUFs, whisper, YuNet.

    ``dev`` (docs/DEV_MODE.md): every model becomes a stub of a few KB with no hash to check, the optional
    whisper side files are left out, and YuNet (a 230 KB face finder the Clipper reads) is the real file.
    ``include_voice=False`` (the ``fake_voice`` engine test) leaves out every voice model.
    """
    paths = Paths(Path(home))
    pm = manifest.profiles[profile]
    items = [custom_item(custom, paths.models_llm)] if custom else language_items(
        story_model.entry(pm, profile, tier), paths.models_llm)
    items.append(_hf_item(pm.embed, paths.models_embed))
    if include_voice:
        items += [_hf_item(f, paths.models_tts) for f in pm.tts]
        if include_voicedesign:
            items += [_hf_item(f, paths.models_tts) for f in pm.tts_optional]

    wdir = paths.models_whisper / pm.whisper_model
    repo = pm.whisper_repo
    pinned = dict(repo.files_sha256)
    for fname in (*pinned, *[f for f in WHISPER_REQUIRED if f not in pinned]):
        items.append(
            DownloadItem(
                name=f"whisper/{fname}", url=hf_url(repo.repo, repo.revision, fname), dest=wdir / fname,
                sha256=pinned.get(fname),
            )
        )
    for fname in WHISPER_OPTIONAL:
        items.append(
            DownloadItem(
                name=f"whisper/{fname}", url=hf_url(repo.repo, repo.revision, fname), dest=wdir / fname,
                optional=True,
            )
        )
    yunet = manifest.bins.get("yunet")
    if yunet is not None:
        items.append(
            DownloadItem(
                name="yunet", url=yunet.url, dest=paths.home / "models" / "cv" / "yunet.onnx",
                sha256=yunet.sha256,
            )
        )
    if dev:
        items = [
            i if i.name == "yunet" else replace(i, sha256=None, size=STUB_BYTES, stub=True)
            for i in items if not i.optional
        ]
    return items


def plan_from_manifest(
    manifest: Manifest,
    profile: str,
    tier: str,
    home: Path,
    *,
    include_code: bool = False,
    llama_pair: str | None = None,
    include_voicedesign: bool = False,
    custom: LlmCustom | None = None,
    dev: bool = False,
) -> list[DownloadItem]:
    """Everything s02 and s03 download for ``profile`` and LLM ``tier`` (spec 21.2, 21.3)."""
    return plan_bins(manifest, profile, home, include_code=include_code, llama_pair=llama_pair) + plan_models(
        manifest, profile, tier, home, include_voicedesign=include_voicedesign, custom=custom, dev=dev
    )


def plan_from_hf_tree(
    repo: str, revision: str, dest_dir: Path, client: httpx.Client
) -> list[DownloadItem]:
    """List a Hugging Face repo through the tree API (SHA256 from the LFS oid) as download items."""
    url = f"{HF}/api/models/{repo}/tree/{revision}"
    try:
        r = client.get(url, params={"recursive": "true"})
        r.raise_for_status()
        entries = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise make_error("NS-E105", f"{url}: {e}") from e
    items: list[DownloadItem] = []
    for e in entries:
        if e.get("type") != "file" or e["path"] in (".gitattributes", "README.md"):
            continue
        lfs = e.get("lfs") or {}
        items.append(
            DownloadItem(
                name=f"{repo}/{e['path']}",
                url=hf_url(repo, revision, e["path"]),
                dest=Path(dest_dir) / e["path"],
                sha256=lfs.get("oid"),
                size=int(lfs.get("size") or e.get("size") or 0) or None,
            )
        )
    return items


def total_bytes(items: Iterable[DownloadItem]) -> int:
    """Sum of the known sizes."""
    return sum(i.size or 0 for i in items)


def is_done(item: DownloadItem) -> bool:
    """True when the item is already in place (verified file, or zip extracted with its files present)."""
    if item.kind in ("zip", "nupkg"):
        target = item.extract_to
        if target is None:
            return False
        flag = target / f".ns-{item.name}.done"
        return flag.exists() and all((target / e).exists() for e in item.expect)
    return is_verified(item.dest, item.sha256)


def pending(items: Iterable[DownloadItem]) -> list[DownloadItem]:
    """Items that still need work."""
    return [i for i in items if not is_done(i)]


# --------------------------------------------------------------------------------------------------------
# running a plan
# --------------------------------------------------------------------------------------------------------
class _NullReporter:
    def start(self, name: str, total: int | None) -> None:
        return None

    def update(self, name: str, done: int, total: int | None) -> None:
        return None

    def finish(self, name: str, outcome: str) -> None:
        return None


def _extract_item(item: DownloadItem) -> None:
    assert item.extract_to is not None
    if item.kind == "nupkg":
        names = extract_members(item.dest, item.extract_to, item.members)
    else:
        names = extract_zip(item.dest, item.extract_to)
    missing = [e for e in item.expect if not (item.extract_to / e).exists()]
    written = {n.replace("\\", "/").lower() for n in names}
    gone = [e for e in missing if e.lower() in written]
    if gone:           # the archive has it, the disk does not: a scanner removed it right after unpacking
        raise blocked_error(item.extract_to / gone[0], f"was removed right after unpacking {item.name}")
    if missing:
        raise make_error("NS-E109", f"{item.name}: archive lacks {', '.join(missing)}")
    (item.extract_to / f".ns-{item.name}.done").write_text("ok", encoding="utf-8")
    item.dest.unlink(missing_ok=True)
    _marker(item.dest).unlink(missing_ok=True)


def run_plan(
    items: list[DownloadItem],
    *,
    client: httpx.Client | None = None,
    concurrency: int = 2,
    models_source: Path | str | None = None,
    reporter: Reporter | None = None,
    sleep: Callable[[float], None] = time.sleep,
    retries: int = 3,
    fetch: Callable[..., Any] | None = None,
    gate: threading.Event | None = None,
    log: NsLogger | None = None,
    site_window_s: float = SITE_WINDOW_S,
    sources: Sequence[Path | str] = (),
    say: Callable[[str], None] | None = None,
    kit_hint: bool = False,
    network_window_s: float = NETWORK_WINDOW_S,
    pass_wait_s: float = PASS_WAIT_S,
) -> PlanResult:
    """Fetch every item (copy from a source folder when possible), two at a time, then extract zips.

    Per item, in this order: what the install already holds (``is_done``, a verified file); each folder of
    ``sources`` (the ``files`` folder beside INSTALL.cmd); ``models_source``; the item's URL. From a folder
    of ``sources`` a file is taken only against a real pinned SHA256, whatever its kind, and an archive is
    then unpacked exactly like a downloaded one; a file that does not match is skipped and told once to
    ``say`` and ``log``, and the one that was taken is told once too. ``models_source`` keeps its old rule
    for plain files (a file with no pin matches on its name) and gives an archive only against a pin. An
    archive with no pin (the voice engine's ``latest`` probe) never comes from a folder.

    ``kit_hint``: the plan is pinned programs, so an NS-E105 of a pinned item also says how to get the file
    from a files folder (``filesdir.KIT_HINT``).

    All items are attempted even if one fails; a failure is raised afterwards so a rerun resumes. A failure
    that is not the network's (hash, 4xx, site window, disk, blocked) wins over a network one.
    ``fetch`` replaces ``download`` (simulate mode and tests). ``gate`` is the pause switch.

    A site that answers 5xx or 429 is waited out for ``site_window_s`` (see ``download``): each wait goes
    to the reporter's ``site_wait`` (or its ``retrying`` with reason ``site``) and to ``log``. Once a host has
    used its window up, the files still to come from it fail at their first 5xx without waiting again, so a
    plan of five files does not wait fifty minutes.

    Network trouble (card download-outage): each file has its own ``network_window_s`` (``download``). Once
    one file used it up in a pass, the files that start later in that pass get one try and no window (N2). A
    file the network stopped is told at once (``retrying`` with reason ``later``, ``download_file_failed``)
    and its ``finish`` waits for the end of the run. After the pass the network is waited for
    (``network_is_up`` on the first such file's host, at most ``pass_wait_s``, in slices of ``SITE_SLICE_S``
    with the pause gate and the reporter's ``check_stop`` between them), then those files only are tried
    again. Passes go on while the pass before got a file further (finished, or ``PROGRESS_MIN_BYTES`` more on
    disk); otherwise the run ends with NS-E105 saying how many files are still to come. Every wait
    (``download_retry``), file given up (``download_file_failed``) and pass (``download_pass``) goes to
    ``log`` whatever the reporter can do.
    """
    rep: Reporter = reporter or _NullReporter()
    result = PlanResult()
    lock = threading.Lock()
    http = client or _new_client()
    do_fetch = fetch or download
    extra: dict[str, Any] = {"gate": gate} if gate is not None else {}
    dead_hosts: set[str] = set()            # hosts whose window is used up (guarded by ``lock``)
    # per pass (guarded by ``lock``): the pass number, and whether a file used its network window up in it
    run: dict[str, Any] = {"pass": 1, "line_dead": False}
    retrying = getattr(rep, "retrying", None)

    def plan_line(event: str, line: str, *, warn: bool = False, **data: Any) -> None:
        """A line about the whole plan: to the log and to ``say`` (the console or the window)."""
        if log is not None:
            (log.warn if warn else log.info)(event, line, **data)
        if say is not None:
            say(line)

    def outcome(item: DownloadItem, kind: str) -> None:
        with lock:
            getattr(result, kind).append(item.name)
        rep.finish(item.name, kind)

    def work(item: DownloadItem) -> None:
        rep.start(item.name, item.size)
        if is_done(item):
            outcome(item, "skipped")
            return

        # The downloader owns the pause switch (it closes the file and the connection before it waits), so it
        # reports through ``update_nowait`` when the reporter has one: the call must not block on the gate,
        # or a Pause that lands between the downloader's check and the report would park with the file open.
        # A replaced fetch (simulation) and the copy from ``models_source`` keep the blocking ``update``.
        report = getattr(rep, "update_nowait", None) if gate is not None and fetch is None else None
        report = report or rep.update

        def progress(done: int, total: int | None) -> None:
            report(item.name, done, total)

        def on_retry(attempt: int, reason: str, wait_s: float) -> None:
            # every wait is logged whatever the reporter can do (N4); the reporter says it if it can
            if log is not None:
                log.warn("download_retry", f"{item.name}: {retry_text(reason, wait_s)}", file=item.name,
                         attempt=attempt, reason=reason, wait_s=wait_s, pass_no=run["pass"])
            if retrying is not None:
                retrying(item.name, attempt, reason, wait_s)

        def on_site_wait(w: SiteWait) -> None:
            line = site_wait_text(w.host, w.status, w.wait_s, w.left_s)
            if log is not None:
                log.warn("download_site_down", line, file=item.name, host=w.host, status=w.status,
                         wait_s=w.wait_s, left_s=w.left_s)
            site_wait = getattr(rep, "site_wait", None)
            if site_wait is not None:
                site_wait(item.name, w.host, w.status, w.wait_s, w.left_s)
            elif retrying is not None:
                retrying(item.name, w.tries, "site", w.wait_s)

        host = urlsplit(item.url).hostname or ""
        pinned = pinned_sha256(item.sha256)

        def copy_progress(done: int, total: int | None) -> None:
            rep.update(item.name, done, total)

        def tell(event: str, line: str, *, warn: bool = False) -> None:
            if log is not None:
                (log.warn if warn else log.info)(event, line, file=item.name)
            if say is not None:
                say(line)

        def from_folder() -> bool:
            """Take the item from the first folder that has it; nothing unchecked (see the docstring)."""
            if is_verified(item.dest, item.sha256):
                return False                    # the install's own copy comes first (today's resume)
            for root in [Path(s) for s in sources if s] if pinned else []:
                src = take(
                    root, (url_leaf(item.url), item.dest.name), pinned, item.dest,
                    lambda line: tell("files_folder_skip", line, warn=True), progress=copy_progress,
                    fatal=is_disk_full,
                )
                if src is not None:
                    write_marker(item.dest, pinned)
                    tell("files_folder_taken", f"{item.name}: taken from {label(root, src)} (SHA256 checked)")
                    return True
            if models_source and (item.kind == "file" or pinned):
                return copy_from_source(
                    models_source, item.dest, item.sha256, progress=copy_progress, size=item.size)
            return False

        try:
            try:
                copied = from_folder()
            except OSError as e:
                if is_disk_full(e):
                    raise disk_full_error(item.dest, e) from e
                raise
            if copied:
                _part(item.dest).unlink(missing_ok=True)    # a half download of the same file is void now
                if item.kind in ("zip", "nupkg"):
                    _extract_item(item)
                outcome(item, "copied")
                return
            with lock:
                window = 0.0 if host in dead_hosts else site_window_s
                # N2: once a file of this pass used its network window up, a file starting now gets one try
                net_window = 0.0 if run["line_dead"] else network_window_s
            # only a changed window is passed, so a replaced ``fetch`` that predates it still works
            net_kw: dict[str, Any] = (
                {"network_window_s": net_window} if net_window != NETWORK_WINDOW_S else {}
            )
            do_fetch(
                item.url, item.dest, item.sha256, progress=progress, client=http, size=item.size,
                retries=retries, sleep=sleep, on_retry=on_retry, on_site_wait=on_site_wait,
                site_window_s=window, **net_kw, **extra,
            )
            if item.kind in ("zip", "nupkg"):
                _extract_item(item)
            outcome(item, "downloaded")
        except NsError as e:
            if item.optional and e.data.get("status") == 404:
                outcome(item, "missing_optional")
                return
            network = is_network_failure(e)
            with lock:
                if e.code == "NS-E105" and e.data.get("side") == "site":
                    dead_hosts.add(host)
                if network:
                    run["line_dead"] = True
                if kit_hint and pinned and e.code == "NS-E105":
                    e = make_error("NS-E105", f"{e.detail} {KIT_HINT}", **e.data)      # the way out
                result.failed[item.name] = e
            if network:
                # given up for now (N4): said and logged at once; ``finish`` comes when the run ends
                if log is not None:
                    log.warn("download_file_failed", f"{item.name}: {retry_text('later', 0)}", file=item.name,
                             code=e.code, side="network", detail=e.detail, again=True, pass_no=run["pass"])
                if retrying is not None:
                    retrying(item.name, 0, "later", 0.0)
                return
            if log is not None:
                log.warn("download_file_failed", f"{item.name}: {e.code} {e.detail}", file=item.name,
                         code=e.code, side=e.data.get("side"), detail=e.detail, again=False,
                         pass_no=run["pass"])
            rep.finish(item.name, "failed")
        except OSError as e:        # unpacking or saving: a scanner (WinError 225) is NS-E113
            err = (
                blocked_error(item.dest, f"was blocked while it was unpacked ({e})")
                if is_blocked_error(e) else make_error("NS-E105", f"{item.name}: {e}")
            )
            with lock:
                result.failed[item.name] = err
            if log is not None:
                log.warn("download_file_failed", f"{item.name}: {err.code} {err.detail}", file=item.name,
                         code=err.code, detail=err.detail, again=False, pass_no=run["pass"])
            rep.finish(item.name, "failed")

    def run_pass(batch: list[DownloadItem]) -> None:
        with lock:
            run["line_dead"] = False                    # the flag of N2 is per pass
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            list(pool.map(work, batch))

    def stopped_by_network() -> list[DownloadItem]:
        with lock:
            return [i for i in items if i.name in result.failed and is_network_failure(result.failed[i.name])]

    check_stop = getattr(rep, "check_stop", None)

    def hold() -> None:
        """Between the slices of the wait before a pass: Pause waits here (holding nothing), Stop raises."""
        while gate is not None and not gate.is_set():
            gate.wait(SITE_SLICE_S)
            if check_stop is not None:
                check_stop()
        if check_stop is not None:
            check_stop()

    def network_back(url: str, count: int) -> bool:
        """Wait for the network before another pass: True when the probe answers within ``pass_wait_s``."""
        hold()
        if network_is_up(url):
            return True
        plan_line("download_pass", f"The internet is not answering. Waiting up to {span_text(pass_wait_s)} "
                  f"for it, then {count} file(s) are tried again.", warn=True, state="waiting",
                  pass_no=run["pass"] + 1, wait_s=pass_wait_s)
        waited, step = 0.0, 2.0
        while waited < pass_wait_s:
            wait = min(step, BACKOFF_CAP_S, pass_wait_s - waited)
            remaining = wait
            while remaining > 0:                        # in slices, so Stop is seen within SITE_SLICE_S
                piece = min(SITE_SLICE_S, remaining)
                sleep(piece)
                remaining -= piece
                hold()
            waited += wait
            step *= 2
            if network_is_up(url):
                return True
        return False

    def part_size(item: DownloadItem) -> int:
        part = _part(item.dest)
        return part.stat().st_size if part.exists() else 0

    outage = False                                      # a file was stopped by the network in this run
    ended = ""                                          # why the passes ended without every file
    try:
        run_pass(items)
        gained = True                                   # the first pass always earns a second one
        while True:
            again = stopped_by_network()
            if not again:
                break
            outage = True
            if not gained:
                ended = "the last pass got no file further"
                break
            if not network_back(again[0].url, len(again)):
                ended = f"the internet did not answer for {span_text(pass_wait_s)}"
                break
            before = {i.name: part_size(i) for i in again}
            with lock:
                run["pass"] += 1
                for i in again:
                    result.failed.pop(i.name, None)
            plan_line("download_pass", f"Trying again: {len(again)} file(s) the internet outage interrupted",
                      state="start", pass_no=run["pass"], files=[i.name for i in again])
            run_pass(again)
            with lock:
                gained = any(
                    i.name not in result.failed or part_size(i) - before[i.name] >= PROGRESS_MIN_BYTES
                    for i in again
                )
    finally:
        if client is None:
            http.close()
    still = stopped_by_network()
    for i in still:
        rep.finish(i.name, "failed")                    # the finish held back since the file was given up
    if outage and not still:
        plan_line("download_pass", f"Every file the internet outage interrupted is here now "
                  f"(pass {run['pass']}).", state="end", pass_no=run["pass"])
    if still:
        plan_line("download_pass", f"Downloads stopped: {len(still)} file(s) still to come, because {ended}.",
                  warn=True, state="end", pass_no=run["pass"], files=[i.name for i in still])
    if result.failed:
        others = [e for e in result.failed.values() if not is_network_failure(e)]
        if others:
            raise others[0]                             # a hash, a refusal, a site or a disk wins (N3)
        first = result.failed[still[0].name]
        count = f"{len(still)} file{'s are' if len(still) != 1 else ' is'} still to come"
        raise make_error("NS-E105", f"{count}. {first.detail}", **first.data)
    return result


def is_network_failure(e: NsError) -> bool:
    """True for the give-up of network trouble (N1): NS-E105 with ``side="network"``."""
    return e.code == "NS-E105" and e.data.get("side") == "network"
