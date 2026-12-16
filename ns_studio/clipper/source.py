"""C8 Clipper: source import and audio extraction (spec 19.2 C1, C2)."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ns_common import ffmpeg
from ns_common.atomic import copy_atomic, write_text_atomic
from ns_common.db import Db, open_studio_db
from ns_common.errors import NsError
from ns_common.languages import speech_model_hears
from ns_common.logging import NsLogger
from ns_common.paths import Paths
from ns_studio.clipper import download_cleanup
from ns_studio.media.diskfull import run_ffmpeg
from ns_studio.notifications import db_note

MAX_DURATION_S = 4 * 3600.0
SIDECAR_SUFFIX = ".transcript.json"
#: How long the home keeps its copy of a video after the last job that made clips from it: the time to cut it
#: again with another layout. The file it came from is never touched.
KEEP_SOURCE_S = 7 * 86400.0


@dataclass
class SourceInfo:
    """Facts about an imported source video (`source.json`)."""

    source_id: str
    path: str
    original_name: str
    title: str
    duration_s: float
    fps: float
    width: int
    height: int
    audio_streams: int
    sha256: str
    rights_confirmed: bool
    imported_at: str
    sidecar: str | None = None
    origin: str | None = None  # the file path or URL the job was given


def clipper_dir(paths: Paths, source_id: str) -> Path:
    """`<home>/imports/clipper/<source_id>` (created by `import_source`)."""
    return paths.home / "imports" / "clipper" / source_id


def sha256_file(path: Path) -> str:
    """SHA-256 of a file, read in 1 MiB blocks."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _fps(rate: str) -> float:
    try:
        num, _, den = rate.partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe_source(video: Path) -> dict[str, Any]:
    """ffprobe facts; raises NS-E405 for unreadable files, no video or audio stream, or more than 4 h."""
    if not video.is_file():
        raise NsError("NS-E405", f"file not found: {video}")
    try:
        info = ffmpeg.probe(video)
    except NsError as e:
        raise NsError("NS-E405", f"cannot read {video.name}: {e.detail}") from e
    streams: list[dict[str, Any]] = info.get("streams", [])
    vids = [s for s in streams if s.get("codec_type") == "video"]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    if not vids:
        raise NsError("NS-E405", "no video stream", path=str(video))
    if not auds:
        raise NsError("NS-E405", "no audio stream", path=str(video))
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, ValueError) as e:
        raise NsError("NS-E405", "unknown duration", path=str(video)) from e
    if duration <= 0:
        raise NsError("NS-E405", "empty video", path=str(video))
    if duration > MAX_DURATION_S:
        raise NsError("NS-E405", f"{duration / 3600:.1f} h is longer than 4 h", path=str(video))
    v = vids[0]
    width, height = int(v["width"]), int(v["height"])
    rotation = stream_rotation(v)
    if rotation in (90, 270):  # a phone clip: coded 1920x1080 but shown 1080x1920 (FFmpeg autorotates)
        width, height = height, width
    return {
        "duration_s": duration,
        "fps": _fps(str(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1")),
        "width": width,
        "height": height,
        "rotation": rotation,
        "audio_streams": len(auds),
        "language": str((auds[0].get("tags") or {}).get("language") or ""),  # of `extract_audio`'s stream
    }


def require_heard(model: str, language: str | None, whose: str) -> None:
    """NS-E405 when speech model `model` cannot transcribe `language`: its transcript would be nonsense, found
    out an hour later. `whose` says where the language comes from ("this channel is set to")."""
    if not speech_model_hears(model, language):
        raise NsError("NS-E405", f"{whose} {language}, and the installed speech model ({model}) only "
                                 "understands English")


def stream_rotation(stream: dict[str, Any]) -> int:
    """Clockwise display rotation of a video stream in degrees (0, 90, 180 or 270).

    Read from the `Display Matrix` side data (`rotation` is counter-clockwise in FFprobe, so -90 means a
    quarter turn clockwise) or from the older `rotate` tag.
    """
    raw: Any = None
    for side in stream.get("side_data_list") or []:
        if isinstance(side, dict) and "rotation" in side:
            raw = -float(side["rotation"])  # FFprobe: counter-clockwise; we want clockwise
            break
    if raw is None:
        tag = (stream.get("tags") or {}).get("rotate")
        raw = float(tag) if tag not in (None, "") else 0.0
    return int(round(raw / 90.0)) * 90 % 360


def bring(video: Path, dest: Path) -> None:
    """Put `video` at `dest`: a second name for the same file on the same drive, which takes no room, else a
    copy that appears whole (half a copy from a full drive or a power cut was taken for the video)."""
    try:
        os.link(video, dest)
    except OSError:
        copy_atomic(video, dest)


def restore_source(info: dict[str, Any]) -> None:
    """Bring back the home's copy of a video that was let go, from the file it came from; NS-E405 when that
    file is gone or another one now."""
    origin, dest = Path(str(info.get("origin") or "")), Path(str(info["path"]))
    if origin.is_file() and sha256_file(origin) == info["sha256"]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        bring(origin, dest)
        return
    raise NsError(
        "NS-E405",
        f"the copy of {info.get('original_name')} was removed {KEEP_SOURCE_S / 86400:.0f} days after its "
        "clips were made, and the original is not where it was: add the video again",
        path=str(origin),
    )


def mark_used(paths: Paths, source_id: str) -> None:
    """A job works on this video now: its copy is kept for `KEEP_SOURCE_S` from here. The date of the
    folder's `source.json` is the mark."""
    with contextlib.suppress(OSError):
        os.utime(clipper_dir(paths, source_id) / "source.json")


def has_original(paths: Paths, video: Path, info: dict[str, Any]) -> bool:
    """True when the file `video` was copied from is still on this PC, outside the imports, and the same."""
    origin = Path(str(info.get("origin") or ""))
    imports = (paths.home / "imports" / "clipper").resolve()
    if not origin.is_file() or origin.resolve().is_relative_to(imports):
        return False
    return origin.stat().st_size == video.stat().st_size and sha256_file(origin) == info.get("sha256")


def release_old_sources(paths: Paths, log: NsLogger | None = None) -> list[str]:
    """Delete the home's copies of videos whose clips are made and that no job used for `KEEP_SOURCE_S`, where
    the same video still lies where it came from. Returns the source ids. An upload or a link has no other
    copy here and stays; so does the video of a failed job and everything outside `imports/clipper`. The
    transcript and the facts beside the copy stay too."""
    if not paths.db_path.exists():
        return []
    gone: list[str] = []
    db = open_studio_db(paths, log, note=db_note(paths))  # checked once a process
    try:
        rows = db.query("SELECT source_id, path FROM sources WHERE status = 'done'")
    except sqlite3.Error:  # no such table yet: nothing was ever imported
        rows = []
    finally:
        db.close()
    for row in rows:
        video, folder = Path(str(row["path"])), clipper_dir(paths, str(row["source_id"]))
        try:
            if video.parent != folder or not video.is_file():
                continue
            facts = folder / "source.json"
            if time.time() - facts.stat().st_mtime < KEEP_SOURCE_S:
                continue
            if not has_original(paths, video, json.loads(facts.read_text(encoding="utf-8"))):
                continue
            # asked again right before the delete: a job that starts on the same video marks it first
            if time.time() - facts.stat().st_mtime < KEEP_SOURCE_S:
                continue
            size = video.stat().st_size
            video.unlink()
        except (OSError, ValueError) as e:
            if log is not None:
                log.warn("clip_source_kept", str(e)[:200], source_id=row["source_id"])
            continue
        gone.append(str(row["source_id"]))
        if log is not None:
            log.info("clip_source_released", source_id=row["source_id"], bytes=size)
    return gone


def import_source(
    paths: Paths,
    db: Db | None,
    video: Path,
    *,
    channel: str | None = None,
    rights_confirmed: bool = False,
    template: str | None = None,
    title: str | None = None,
    original_name: str | None = None,
    origin: str | None = None,
) -> SourceInfo:
    """Link or copy `video` into `imports/clipper/<source_id>/source.<ext>` and record it.

    The source id is derived from the content hash, so importing the same file twice is a no-op. A
    `<name>.transcript.json` next to the video travels along as `source.transcript.json`. Writes
    `source.json` and (when `db` is given) the `sources` row.
    """
    facts = probe_source(video)
    digest = sha256_file(video)
    source_id = f"src-{digest[:10]}"
    dest_dir = clipper_dir(paths, source_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"source{video.suffix.lower()}"
    mark_used(paths, source_id)
    if not dest.exists():
        bring(video, dest)
    sidecar_src = video.parent / f"{video.stem}{SIDECAR_SUFFIX}"
    sidecar: str | None = None
    if sidecar_src.is_file():
        sidecar_dest = dest_dir / f"source{SIDECAR_SUFFIX}"
        # an adopted upload already sits in its hash folder with its sidecar: copying a file onto itself is
        # WinError 32 on Windows (Python's CopyFile2 fast path), so the sidecar is only recorded then
        if sidecar_src.resolve() != sidecar_dest.resolve():
            shutil.copy2(sidecar_src, sidecar_dest)
        sidecar = str(sidecar_dest)
    info = SourceInfo(
        source_id=source_id,
        path=str(dest),
        original_name=original_name or video.name,
        title=title or video.stem,
        duration_s=facts["duration_s"],
        fps=facts["fps"],
        width=facts["width"],
        height=facts["height"],
        audio_streams=facts["audio_streams"],
        sha256=digest,
        rights_confirmed=rights_confirmed,
        imported_at=datetime.now(UTC).isoformat(timespec="seconds"),
        sidecar=sidecar,
        origin=origin or str(video),
    )
    write_text_atomic(dest_dir / "source.json", json.dumps(asdict(info), indent=2) + "\n")
    if db is not None:
        db.execute(
            "INSERT INTO sources(source_id, channel, path, duration_s, sha256, imported_at, template, status,"
            " rights_confirmed, title)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(source_id) DO UPDATE SET channel=excluded.channel, path=excluded.path,"
            " duration_s=excluded.duration_s, template=excluded.template,"
            " rights_confirmed=excluded.rights_confirmed, title=excluded.title",
            (source_id, channel, info.path, info.duration_s, digest, info.imported_at, template, "imported",
             int(rights_confirmed), info.title),
        )
    return info


def set_source_status(db: Db, source_id: str, status: str, template: str | None = None) -> None:
    """Update the `sources` row after a stage (status such as `transcribed`, `done`)."""
    if template is None:
        db.execute("UPDATE sources SET status=? WHERE source_id=?", (status, source_id))
    else:
        db.execute("UPDATE sources SET status=?, template=? WHERE source_id=?", (status, template, source_id))


def extract_audio(video: Path, out_wav: Path) -> Path:
    """16 kHz mono PCM WAV of the first audio stream."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg(
        [
            "-i", str(video), "-vn", "-map", "0:a:0", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", str(out_wav),
        ],
        folder=out_wav.parent,
        out=out_wav,
    )
    return out_wav


# ---------- download from a URL (yt-dlp) ----------
#: Error code "download failed" (contracts/errors.json).
DOWNLOAD_FAILED = "NS-E409"
YTDLP_FORMAT = "bv*[height<=1080]+ba/b"
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_PERCENT = re.compile(r"\[download\]\s+([0-9]+(?:\.[0-9]+)?)%")
_SKIP_SUFFIXES = (".json", ".part", ".ytdl", ".temp", ".tmp", ".txt", ".jpg", ".webp", ".png")


def is_url(text: str) -> bool:
    """True for an http(s) link (what `studio clip` treats as a downloadable source)."""
    return bool(_URL.match(text.strip()))


def ytdlp_path(paths: Paths) -> Path:
    """The pinned yt-dlp binary: `<home>/bin/yt-dlp/yt-dlp.exe`."""
    return paths.home / "bin" / "yt-dlp" / "yt-dlp.exe"


def ytdlp_args(exe: Path, url: str, dest_dir: Path) -> list[str]:
    """yt-dlp command line: best video up to 1080p plus audio, merged to mp4, one video, line progress."""
    return [
        str(exe),
        "-f", YTDLP_FORMAT,
        "--merge-output-format", "mp4",
        "-o", str(dest_dir / "source.%(ext)s"),
        "--no-playlist",
        "--newline",
        "--write-info-json",
        "--",
        url,
    ]


def find_download(dest_dir: Path) -> Path | None:
    """The downloaded video: `source.mp4`, else the largest `source.*` that is not a side file."""
    mp4 = dest_dir / "source.mp4"
    if mp4.is_file():
        return mp4
    files = [
        p for p in dest_dir.glob("source.*") if p.is_file() and not p.name.lower().endswith(_SKIP_SUFFIXES)
    ]
    return max(files, key=lambda p: p.stat().st_size, default=None)


def _download_fact(dest_dir: Path, key: str) -> str | None:
    """One text of `source.info.json` (written by `--write-info-json`), or None."""
    try:
        data = json.loads((dest_dir / "source.info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get(key) if isinstance(data, dict) else None
    return value.strip() or None if isinstance(value, str) else None


def read_download_title(dest_dir: Path) -> str | None:
    """The title of a downloaded video."""
    return _download_fact(dest_dir, "title")


def read_download_language(dest_dir: Path) -> str | None:
    """The language the site says a downloaded video is spoken in."""
    return _download_fact(dest_dir, "language")


class CancelToken:
    """Handle to stop a running `import_url` from another thread: `cancel()` kills yt-dlp.

    The dashboard keeps one per download job; the studio-side loop also checks `cancelled` on every
    progress line, so a job that is cancelled between two lines stops at the next one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Any = None
        self.cancelled = False

    def attach(self, proc: Any) -> None:
        """Bind the yt-dlp process; a token cancelled before the start kills it at once."""
        with self._lock:
            self._proc = proc
            if self.cancelled:
                _kill(proc)

    def cancel(self) -> None:
        """Mark the download cancelled and kill the process if it is running."""
        with self._lock:
            self.cancelled = True
            if self._proc is not None:
                _kill(self._proc)


def _kill(proc: Any) -> None:
    """Kill `proc` with its whole tree (yt-dlp's worker, FFmpeg) and reap it; never raises."""
    download_cleanup.kill_process_tree(proc)


def import_url(
    url: str,
    dest_dir: Path,
    progress_cb: Callable[[float], None] | None = None,
    *,
    exe: Path | None = None,
    cancel_token: CancelToken | None = None,
    log: NsLogger | None = None,
) -> Path:
    """Download `url` with the pinned yt-dlp into `dest_dir` and return the video file.

    `progress_cb` gets the percentage (0-100) of every `[download] ...%` line and may raise to stop the
    download. `cancel_token.cancel()` (from any thread) stops it too. Either way the yt-dlp process tree is
    killed and reaped, then the half-written folder is removed with retries (a file the tree still holds open
    cannot be deleted on Windows), so a retry of the same link does not race an orphan. A folder that still
    cannot be removed is logged through `log` (default: the studio log).
    The title is left in `dest_dir/source.info.json` (see `read_download_title`). Raises the
    download-failed error (CR-C8-10) when the link is not http(s), yt-dlp is missing, exits non-zero,
    was cancelled, or leaves no video behind.
    """
    if not is_url(url):
        raise NsError(DOWNLOAD_FAILED, "not an http(s) link")
    binary = exe or ytdlp_path(Paths.from_env())
    if not binary.is_file():
        raise NsError(DOWNLOAD_FAILED, f"yt-dlp not found at {binary}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.Popen(
            ytdlp_args(binary, url.strip(), dest_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as e:
        raise NsError(DOWNLOAD_FAILED, f"cannot start yt-dlp: {e}") from e
    if cancel_token is not None:
        cancel_token.attach(proc)
    tail: deque[str] = deque(maxlen=12)
    try:
        if proc.stdout is not None:
            for raw in proc.stdout:
                line = raw.rstrip()
                if not line:
                    continue
                tail.append(line)
                m = _PERCENT.search(line)
                if m and progress_cb is not None:
                    progress_cb(float(m.group(1)))
                if cancel_token is not None and cancel_token.cancelled:
                    break
        code = proc.wait()
    except BaseException:  # the progress callback raised (Cancel), or the thread is being torn down
        download_cleanup.discard_download(dest_dir, proc, log=log, kill=_kill)
        raise
    finally:
        if proc.stdout is not None and hasattr(proc.stdout, "close"):
            proc.stdout.close()
    if cancel_token is not None and cancel_token.cancelled:
        download_cleanup.discard_download(dest_dir, proc, log=log, kill=_kill)
        raise NsError(DOWNLOAD_FAILED, "cancelled")
    if code != 0:
        raise NsError(DOWNLOAD_FAILED, f"yt-dlp exit {code}: " + " | ".join(tail))
    video = find_download(dest_dir)
    if video is None:
        raise NsError(DOWNLOAD_FAILED, "yt-dlp finished but no video file was written")
    return video
