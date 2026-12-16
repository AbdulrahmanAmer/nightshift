"""Library page operations: idea bank, stories, footage cache and formats (component C9, spec 20.2)."""
# Dense descriptor tables and long signatures: wrapping them hurts readability.
# ruff: noqa: E501

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from ns_common.atomic import write_bytes_atomic, write_chunks_atomic, write_text_atomic
from ns_common.devmode import fake_footage
from ns_common.errors import NsError, describe
from ns_common.secrets_names import SHORT_NAMES
from ns_dashboard import formats, updater
from ns_dashboard.common import now_iso
from ns_dashboard.errors import AdapterUnavailable, ApiError, room_refusal
from ns_dashboard.state import AppState
from ns_dashboard.svc_channels import ChannelsService
from ns_studio import removal
from ns_studio.footage_keys import NO_FOOTAGE_KEY

#: The names `ns models get` takes: the VoiceDesign talker, the story LLM and this version's language model.
MODEL_NAMES = ("voicedesign", "story_llm", "language")
IDEA_STATUSES = ("new", "approved", "used", "rejected")
IDEA_SOURCES = ("owner", "assistant", "generated")
STATUS_ALIASES = {"dropped": "rejected"}  # the UI says "Dropped"; the shared schema says "rejected"

if TYPE_CHECKING:
    from collections.abc import Callable

    from ns_common.models import Channel
    from ns_common.paths import Paths
    from ns_studio.media.clip_sources import ClipCandidate, ClipSource, Orientation

FOOTAGE_SOURCES = ("auto", "pixabay", "pexels")
FOOTAGE_ORIENTATIONS = ("landscape", "portrait")
FOOTAGE_MAX = 5  # clips per request: a chat request must not become a bulk download
# the codes the clip sources use (clips._API_ERRORS, `ns_common.stock_answer`)
_FOOTAGE_API_ERRORS = ("NS-E501", "NS-E502", "NS-E503", "NS-E504", "NS-E505")
_SAFE_CLIP_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")  # becomes a file name in the cache
#: The update package the release carries (`Nightshift-Update-0.1.8.zip`; releases up to 0.1.1 named it `nightshift-app-...`).
UPDATE_ZIP_RE = re.compile(r"^(?:Nightshift-Update|nightshift-app)-\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?\.zip$", re.IGNORECASE)
MAX_UPDATE_BYTES = 200 * 1024 * 1024  # the Update zip is a few MB; the bundle check allows 25 MB


_REMOVAL_STATUS = {"not_found": 404, "in_use": 409, "busy": 409, "invalid": 422, "failed": 500}


def removal_error(e: removal.RemovalError) -> ApiError:
    """A refused or failed removal as the API's error: 404 not there, 409 in use or held open, 422 bad name."""
    return ApiError(_REMOVAL_STATUS.get(e.reason, 500), f"remove_{e.reason}", e.message, hint=e.hint or None)


def _save_upload(
    fh: BinaryIO, dest: Path, limit: int, too_big: str, *, verify: Callable[[Path], None] | None = None
) -> int:
    """Write `fh` to `dest` in 1 MB blocks (through a temp file, so `dest` shows only when all of it arrived).

    More than `limit` bytes raises 413 and nothing is saved: a same-named earlier upload is kept as it was.
    `verify(temp file)` runs on the finished temporary file before it is moved under `dest`; what it raises
    (a digest that does not match) is raised here and nothing is saved. Without it, an empty upload also
    saves nothing and an earlier file of that name is removed."""
    size = 0

    def blocks() -> Iterator[bytes]:
        nonlocal size
        while block := fh.read(1024 * 1024):
            size += len(block)
            if size > limit:
                raise ApiError(413, "file_too_large", too_big)
            yield block

    write_chunks_atomic(dest, blocks(), verify=verify)  # a bad upload never shows under its name
    if size == 0:
        dest.unlink(missing_ok=True)
    return size


def _real_footage_sources(keys: dict[str, str], paths: Paths) -> list[ClipSource]:
    """Keyed Pixabay/Pexels sources for the names in `keys`, in that order (same construction as `build_services`)."""
    from ns_studio.media.clip_sources import PexelsSource, PixabaySource

    out: list[ClipSource] = []
    if "pixabay" in keys:
        out.append(PixabaySource(keys["pixabay"], paths.cache_search))
    if "pexels" in keys:
        out.append(PexelsSource(keys["pexels"], paths.cache_search))
    return out


def _stored_keywords(raw: str | None, fallback: str) -> list[str]:
    """The keyword list of a `clips` row (JSON text), or `[fallback]` when it is empty or unreadable."""
    try:
        found = json.loads(raw) if raw else []
    except ValueError:
        found = []
    return [str(k) for k in found] if isinstance(found, list) and found else [fallback]


def _footage_item(cand: ClipCandidate, path: Path, keywords: list[str], *, new: bool) -> dict[str, Any]:
    """One clip as the Assistant and the API report it: the absolute path first."""
    return {
        "path": str(path.absolute()), "source": cand.source, "clip_id": cand.id, "page_url": cand.page_url,
        "license": cand.license, "size": f"{cand.width}x{cand.height}", "width": cand.width,
        "height": cand.height, "duration": cand.duration, "keywords": keywords, "new": new,
    }


def like(q: str) -> str:
    """`%q%` with the LIKE wildcards in `q` escaped with a backslash (use with ESCAPE)."""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def _keywords_of(stored: str | None) -> list[str]:
    """The footage words saved with an idea (a JSON list; NULL or damaged text means none)."""
    try:
        loaded = json.loads(stored or "[]")
    except json.JSONDecodeError:
        return []
    return [str(k).strip() for k in loaded if str(k).strip()] if isinstance(loaded, list) else []


def _idea(row: sqlite3.Row) -> dict[str, Any]:
    status = row["status"] or "new"
    if status == "new" and row["used"]:
        status = "used"
    return {
        "idea_id": row["idea_id"],
        "channel": row["channel"],
        "title": row["title"] or row["premise"][:60],
        "premise": row["premise"],
        "twist": row["twist"],
        "status": status,
        "source": row["source"] or "generated",
        "setting": row["setting"] or "",
        "protagonist": row["protagonist"] or "",
        "keywords": _keywords_of(row["keywords"]),
        "why_chapters": row["why_chapters"] or "",
        "job_id": row["job_id"],
        "created_at": row["created_at"],
    }


def story_status(statuses: list[str]) -> str:
    """One word for a story from the states of its videos: pending, approved, posted, rejected or none."""
    if not statuses:
        return "none"
    if "pending" in statuses:
        return "pending"
    if "uploaded" in statuses:
        return "posted"
    if "approved" in statuses:
        return "approved"
    return "rejected"


class LibraryService:
    """Reads and writes what Nightshift remembers."""

    def __init__(self, state: AppState, channels: ChannelsService) -> None:
        self.s = state
        self.channels = channels
        #: Builds the keyed clip sources from `{name: key}`; tests replace it with stubs (no network).
        self.footage_sources: Callable[[dict[str, str], Paths], list[ClipSource]] | None = None

    # --- ideas ---
    def list_ideas(self, channel: str | None = None, status: str | None = None, q: str | None = None,
                   limit: int = 200) -> list[dict[str, Any]]:
        """Idea bank entries, newest first."""
        status = STATUS_ALIASES.get(status or "", status)
        if status and status not in IDEA_STATUSES:
            raise ApiError(422, "bad_filter", f"Unknown idea status '{status}'.")
        where, args = [], []
        if channel:
            where.append("channel = ?")
            args.append(channel)
        if status == "used":
            where.append("(status = 'used' OR (status = 'new' AND used = 1))")
        elif status == "new":
            where.append("status = 'new' AND used = 0")
        elif status:
            where.append("status = ?")
            args.append(status)
        if q:
            where.append("(premise LIKE ? ESCAPE '\\' OR twist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')")
            args += [like(q)] * 3
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.s.db.query(
            f"SELECT * FROM ideas{clause} ORDER BY idea_id DESC LIMIT ?", [*args, max(1, min(limit, 500))]
        )
        return [_idea(r) for r in rows]

    def check_idea(self, body: dict[str, Any]) -> None:
        """Refuse `add_idea` for what is wrong with the idea without saving it (the Assistant's card gate)."""
        self._idea_fields(body)

    def _idea_fields(self, body: dict[str, Any]) -> tuple[Channel, str, str, str]:
        """The channel, premise, status and source of a new idea; ApiError for anything `add_idea` would refuse."""
        keywords = body.get("keywords")
        if keywords is not None and (
            not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords)
        ):
            raise ApiError(422, "invalid_idea", "'keywords' is a list of words to search footage with.")
        slug = str(body.get("channel") or "")
        ch = self.channels.load(slug)
        premise = str(body.get("premise") or "").strip()
        if len(premise) < 10 or len(premise) > 600:
            raise ApiError(422, "invalid_idea", "The premise should be one to three sentences (10 to 600 characters).")
        status = str(body.get("status") or "new")
        if status not in ("new", "approved"):
            raise ApiError(422, "invalid_idea", "A new idea starts as 'new' or 'approved'.")
        source = str(body.get("source") or "owner")
        if source not in IDEA_SOURCES:
            raise ApiError(422, "invalid_idea", f"'source' must be one of {', '.join(IDEA_SOURCES)}.")
        return ch, premise, status, source

    def add_idea(self, body: dict[str, Any]) -> dict[str, Any]:
        """Add an idea typed by the owner (or the Assistant) for a channel."""
        ch, premise, status, source = self._idea_fields(body)
        slug = ch.slug
        title = str(body.get("title") or "").strip()[:100] or premise[:60]
        now = now_iso()
        keywords = [k.strip() for k in body.get("keywords") or [] if k.strip()][:8]
        with self.s.db.tx() as db:
            db.execute(
                "INSERT OR IGNORE INTO channels(slug, display_name, created_at, status) VALUES (?, ?, ?, ?)",
                (ch.slug, ch.display_name, ch.created_at or now, ch.status),
            )
            db.execute(
                "INSERT INTO ideas(channel, premise, twist, created_at, used, status, title, source,"
                " setting, protagonist, keywords, why_chapters, updated_at)"
                " VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
                (slug, premise, str(body.get("twist") or "").strip(), now, status, title, source,
                 str(body.get("setting") or "").strip(), str(body.get("protagonist") or "").strip(),
                 json.dumps(keywords), str(body.get("why_chapters") or "").strip(), now),
            )
            new_id = db.one("SELECT last_insert_rowid() AS id")
        assert new_id is not None
        self.s.log.info("idea_added", idea_id=new_id["id"], channel=slug, source=source)
        return self.get_idea(int(new_id["id"]))

    def get_idea(self, idea_id: int) -> dict[str, Any]:
        """One idea or 404."""
        row = self.s.db.one("SELECT * FROM ideas WHERE idea_id = ?", (idea_id,))
        if row is None:
            raise ApiError(404, "not_found", "That idea was not found.")
        return _idea(row)

    def check_idea_status(self, idea_id: int, status: str | None) -> str:
        """The status `set_idea_status` would store, or the ApiError it would raise (nothing is changed)."""
        status = STATUS_ALIASES.get(status or "", status)
        if status not in IDEA_STATUSES:
            raise ApiError(422, "invalid_idea", f"Status must be one of {', '.join(IDEA_STATUSES)}.")
        self.get_idea(idea_id)
        return str(status)

    def set_idea_status(self, idea_id: int, status: str | None) -> dict[str, Any]:
        """new | approved | used | rejected (`dropped` is accepted); approved ideas are drawn first."""
        status = self.check_idea_status(idea_id, status)
        self.s.db.execute(
            "UPDATE ideas SET status = ?, used = ?, updated_at = ? WHERE idea_id = ?",
            (status, 1 if status == "used" else 0, now_iso(), idea_id),
        )
        return self.get_idea(idea_id)

    # --- stories ---
    def stories(self, q: str | None = None, channel: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Written stories with their outputs and where they were posted."""
        clause, args = self._stories_filter(q, channel)
        rows = self.s.db.query(
            "SELECT job_id, channel, format, working_title, opening_line, word_count, critic_avg, revisions,"
            f" created_at FROM stories{clause} ORDER BY created_at DESC LIMIT ?",
            [*args, max(1, min(limit, 200))],
        )
        out = [dict(r) | {"outputs": []} for r in rows]
        by_job = {s["job_id"]: s for s in out}
        if by_job:
            marks = ",".join("?" for _ in by_job)
            outs = self.s.db.query(
                "SELECT o.job_id, o.output_id, o.kind, o.k, o.status, u.video_url FROM outputs o"
                f" LEFT JOIN uploads u ON u.output_id = o.output_id WHERE o.job_id IN ({marks})"
                " ORDER BY o.output_id",
                list(by_job),
            )
            for o in outs:
                by_job[o["job_id"]]["outputs"].append(
                    {k: o[k] for k in ("output_id", "kind", "k", "status", "video_url")}
                )
        for s in out:  # what the Stories tab shows: a title, a word count and one status for the whole story
            s["title"] = s["working_title"] or s["opening_line"]
            s["words"] = s["word_count"]
            s["status"] = story_status([o["status"] for o in s["outputs"]])
        return out

    def count_stories(self, q: str | None = None, channel: str | None = None) -> int:
        """How many stories `stories` finds without its limit (the answer's `X-Total-Count`)."""
        clause, args = self._stories_filter(q, channel)
        row = self.s.db.one(f"SELECT COUNT(*) AS n FROM stories{clause}", args)
        return int(row["n"]) if row else 0

    @staticmethod
    def _stories_filter(q: str | None, channel: str | None) -> tuple[str, list[Any]]:
        where: list[str] = []
        args: list[Any] = []
        if q:
            where.append(
                "(working_title LIKE ? ESCAPE '\\' OR opening_line LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\')"
            )
            args += [like(q)] * 3
        if channel:
            where.append("channel = ?")
            args.append(channel)
        return (" WHERE " + " AND ".join(where)) if where else "", args

    # --- footage ---
    def footage(self, q: str | None = None, limit: int = 60) -> list[dict[str, Any]]:
        """Cached stock clips by keyword, licence and last use."""
        clause, args = self._footage_filter(q)
        rows = self.s.db.query(
            "SELECT c.*, (SELECT MAX(used_at) FROM clip_usage u WHERE u.source = c.source"
            " AND u.clip_id = c.clip_id) AS last_used,"
            " (SELECT COUNT(*) FROM clip_usage n WHERE n.source = c.source AND n.clip_id = c.clip_id) AS uses"
            f" FROM clips c{clause} ORDER BY c.fetched_at DESC LIMIT ?",
            [*args, max(1, min(limit, 200))],
        )
        out = []
        for r in rows:
            try:
                kw = json.loads(r["keywords"]) if r["keywords"] else []
            except ValueError:
                kw = []
            out.append(
                {
                    "source": r["source"], "clip_id": r["clip_id"], "url": r["url"], "license": r["license"],
                    "width": r["width"], "height": r["height"], "duration": r["duration"],
                    "local_path": r["local_path"], "keywords": kw, "fetched_at": r["fetched_at"],
                    "last_used": r["last_used"], "uses": int(r["uses"]),
                }
            )
        return out

    def count_footage(self, q: str | None = None) -> int:
        """How many clips `footage` finds without its limit (the answer's `X-Total-Count`)."""
        clause, args = self._footage_filter(q)
        row = self.s.db.one(f"SELECT COUNT(*) AS n FROM clips c{clause}", args)
        return int(row["n"]) if row else 0

    @staticmethod
    def _footage_filter(q: str | None) -> tuple[str, list[Any]]:
        where: list[str] = []
        args: list[Any] = []
        if q:
            where.append(
                "(c.keywords LIKE ? ESCAPE '\\' OR c.clip_id LIKE ? ESCAPE '\\' OR c.source LIKE ? ESCAPE '\\')"
            )
            args += [like(q)] * 3
        return (" WHERE " + " AND ".join(where)) if where else "", args

    def check_footage(self, q: str | None, orientation: str | None, count: Any, source: str | None) -> None:
        """Refuse `fetch_footage` for what is wrong with it (words, shape, source, missing key) before any download."""
        self._footage_access(self._footage_request(q, orientation, count, source)[3])

    @staticmethod
    def _footage_request(q: str | None, orientation: str | None, count: Any, source: str | None) -> tuple[str, str, int, str]:
        """The cleaned search words, orientation, clip count and source of a footage request; ApiError if invalid."""
        query = str(q or "").strip()
        if not query or len(query) > 100:
            raise ApiError(422, "invalid_options", "Give a search word or phrase for the footage (up to 100 characters).")
        orient = str(orientation or "landscape").lower()
        if orient not in FOOTAGE_ORIENTATIONS:
            raise ApiError(422, "invalid_options", "Orientation must be landscape or portrait.")
        which = str(source or "auto").lower()
        if which not in FOOTAGE_SOURCES:
            raise ApiError(422, "invalid_options", f"Source must be one of {', '.join(FOOTAGE_SOURCES)}.")
        try:
            want = int(count if count is not None else 1)
        except (TypeError, ValueError):
            raise ApiError(422, "invalid_options", "count must be a whole number from 1 to 5.") from None
        want = max(1, min(want, FOOTAGE_MAX))

        return query, orient, want, which

    def _footage_access(self, which: str) -> tuple[dict[str, str], list[ClipSource]]:
        """The usable keys and the fake source (dev installs) for `which`; ApiError when nothing can be searched."""
        keys = self._footage_keys()
        order = ("pixabay", "pexels") if which == "auto" else (which,)
        usable = {name: keys[name] for name in order if keys.get(name)}
        if not usable and fake_footage(self.s.paths):
            # a dev install or a fake_footage engine test (docs/DEV_MODE.md) fetches from the same synthetic
            # source its jobs use, so the Footage page and the Assistant's fetch_footage can be tried without
            # a key; a stored key wins
            from ns_studio.media.clip_sources import FakeClipSource

            usable = {"fake": "dev"}
            sources: list[ClipSource] = [FakeClipSource(self.s.paths.cache_clips / "fake")]
        else:
            sources = []
        if not usable:
            if which == "pexels":
                raise ApiError(409, "NS-E501", "No Pexels key. Add a Pexels key (free) in Settings > Stock footage keys",
                               hint="Keys are entered by the owner in Settings, not in chat.")
            raise ApiError(409, "NS-E502", NO_FOOTAGE_KEY,
                           hint="Keys are entered by the owner in Settings, not in chat. A Pexels key works too.")
        return usable, sources

    def fetch_footage(
        self, q: str | None, orientation: str | None = "landscape", count: Any = 1, source: str | None = "auto"
    ) -> dict[str, Any]:
        """Download up to `count` (1 to 5) stock clips for `q` into the footage cache and say where they are.

        A network download, not GPU work: no lease, no studio job. The files and `clips` rows are the ones the
        studio's `ClipCache` writes, so later jobs reuse them and Library > Footage lists them. Clips that are
        already cached are not downloaded again (they only fill the answer when fewer new ones were found).
        """
        from ns_studio.media.clips import ClipCache, Searcher, normalize_keyword

        query, orient, want, which = self._footage_request(q, orientation, count, source)
        usable, sources = self._footage_access(which)
        if not sources:
            sources = (self.footage_sources or _real_footage_sources)(usable, self.s.paths)

        searcher = Searcher(sources, per_page=80, log=self.s.log)
        wanted: Orientation = "portrait" if orient == "portrait" else "landscape"
        found = [c for c in searcher.search(query, wanted) if c.orientation == wanted]
        if not found and searcher.errors:
            raise searcher.errors[0]
        found.sort(key=lambda c: min(c.width, c.height) < 1080)  # stable: Full HD first, search order otherwise
        keyword = normalize_keyword(query) or query.lower()
        cache = ClipCache(self.s.db.db, self.s.paths, sources, log=self.s.log)
        by_name = {s.name: s for s in sources}
        fresh: list[dict[str, Any]] = []
        reused: list[dict[str, Any]] = []
        errors: list[NsError] = []
        for cand in found:
            if len(fresh) >= want:
                break
            if not _SAFE_CLIP_ID.fullmatch(cand.id):
                continue
            dest = cache.path_for(cand.source, cand.id)
            row = self.s.db.one("SELECT local_path, keywords FROM clips WHERE source = ? AND clip_id = ?", (cand.source, cand.id))
            if row is not None and row["local_path"] and Path(row["local_path"]).is_file():
                if len(reused) < want:
                    reused.append(_footage_item(cand, Path(row["local_path"]), _stored_keywords(row["keywords"], keyword), new=False))
                continue
            try:
                by_name[cand.source].download(cand, dest)
            except NsError as e:
                if e.code not in _FOOTAGE_API_ERRORS:
                    raise
                errors.append(e)
                continue
            with self.s.db.lock:  # the row is a quick write; the download above ran without the lock
                cache.record(cand, dest, [keyword])
            fresh.append(_footage_item(cand, dest, [keyword], new=True))
        if not fresh and errors:
            raise errors[0]
        clips = [*fresh, *reused[: max(0, want - len(fresh))]]
        self.s.log.info("footage_fetched", q=query, orientation=orient, source=which, new=len(fresh), reused=len(clips) - len(fresh))
        out: dict[str, Any] = {
            "paths": [c["path"] for c in clips], "folder": str(self.s.paths.cache_clips), "query": query,
            "orientation": orient, "requested": want, "downloaded": len(fresh), "clips": clips,
        }
        if not clips:
            out["note"] = f"No {orient} clips found for '{query}'. Try other words."
        elif len(fresh) < want:
            out["note"] = f"Only {len(fresh)} new clip(s) found for '{query}'; the rest were already in the cache."
        return out

    def _footage_keys(self) -> dict[str, str]:
        """The stock-footage keys that are stored, by short name (`pexels`, `pixabay`); never logged."""
        out: dict[str, str] = {}
        for full, short in SHORT_NAMES.items():
            try:
                value = self.s.adapters.keyring.get(full)
            except AdapterUnavailable:
                value = None
            if value:
                out[short] = value
        return out

    def delete_footage(self, source: str, clip_id: str) -> dict[str, Any]:
        """Remove a cached stock clip: its rows and its file (only a file inside the Nightshift home) are moved
        aside with a record (`removed\\footage`), not deleted (`ns_studio.removal`)."""
        try:
            out = removal.remove_footage(self.s.paths, self.s.db, source, clip_id)
        except removal.RemovalError as e:
            raise removal_error(e) from e
        self.s.log.info("footage_deleted", source=source, clip_id=clip_id, file_removed=out["file_removed"])
        return {
            "ok": True, "source": source, "clip_id": clip_id, "file_removed": out["file_removed"],
            "record": out["record"],
        }

    def remove_idea(self, idea_id: int) -> dict[str, Any]:
        """Remove an idea from the idea bank (its row goes into a record under `removed\\ideas`)."""
        try:
            out = removal.remove_idea(self.s.paths, self.s.db, idea_id)
        except removal.RemovalError as e:
            raise removal_error(e) from e
        self.s.log.info("idea_removed", idea_id=idea_id, record=out["record"])
        return {"ok": True, "idea_id": idea_id, "record": out["record"]}

    def remove_story(self, job_id: str) -> dict[str, Any]:
        """Remove a story with its videos, rows, files and ledger lines (moved to `removed\\stories`)."""
        try:
            out = removal.remove_story(self.s.paths, self.s.db, job_id)
        except removal.RemovalError as e:
            raise removal_error(e) from e
        self.s.log.info("story_removed", job_id=job_id, videos=out["videos"], record=out["record"])
        return {"ok": True, "job_id": job_id, "videos": out["videos"], "record": out["record"]}

    # --- formats ---
    def list_formats(self) -> list[dict[str, Any]]:
        """Shipped and user formats, each with the channels that may use it (an empty `formats_allowed` is all)."""
        found = formats.list_formats(self.s.paths)
        chans = self.channels.load_all()
        for f in found:
            f["channels"] = [c.slug for c in chans if not c.formats_allowed or f["id"] in c.formats_allowed]
        return found

    def create_format(self, body: dict[str, Any]) -> dict[str, Any]:
        """New format or a duplicate of an existing one."""
        return formats.create_format(self.s.paths, body)

    def check_format(self, fid: str | None, body: dict[str, Any]) -> None:
        """Refuse `create_format` (no `fid`) or `update_format` for what is wrong with it, writing nothing."""
        if fid is None:
            formats.check_create_format(self.s.paths, body)
        else:
            formats.check_update_format(self.s.paths, fid, body)

    def update_format(self, fid: str, body: dict[str, Any]) -> dict[str, Any]:
        """Replace or patch a format."""
        return formats.update_format(self.s.paths, fid, body)

    # --- update ---
    def update_check(self) -> dict[str, Any]:
        """Is a newer version on GitHub? (structured result of `ns update --check`)"""
        return self.s.adapters.update.check()

    def models_get(self, name: str | None) -> dict[str, Any]:
        """Start downloading a model that is fetched on demand (the voice design model, the story model).

        Answers 501 until `ns models get` exists, so the page can say so instead of pretending.
        """
        if name not in MODEL_NAMES:
            raise ApiError(422, "unknown_model", f"Choose one of: {', '.join(MODEL_NAMES)}.")
        reason = self.s.adapters.update.model_unavailable(name)
        if reason is not None:  # before "Downloading" is set and before any thread starts: nothing is written
            defn = describe("NS-E122")
            raise ApiError(409, "NS-E122", f"{defn.message} {reason}", hint=defn.hint)
        if not self.s.adapters.update.models_available():
            raise ApiError(
                501, "models_unavailable", "Downloading models from here is not available yet.",
                hint="Run the installer's model step again with the option ticked.",
            )
        current = self.s.model_downloads.get(name)
        if current and current["state"] == "running":
            return {"name": name, **current}
        self.s.model_downloads[name] = {"state": "running", "message": "Downloading"}

        def work() -> None:
            try:
                def progress(line: str) -> None:
                    self.s.model_downloads[name] = {"state": "running", "message": line[-200:]}

                code, line = self.s.adapters.update.get_model(name, progress)
                self.s.model_downloads[name] = {"state": "done" if code == 0 else "failed", "message": line}
            except Exception as e:  # a failing download must not leave the page waiting forever
                self.s.model_downloads[name] = {"state": "failed", "message": str(e)}

        started = {"name": name, **self.s.model_downloads[name]}
        threading.Thread(target=work, name=f"ns-model-{name}", daemon=True).start()
        return started

    def models_state(self) -> dict[str, dict[str, str]]:
        """Downloads started in this session: name -> {state, message}; and `language` with the state `owed`
        while this install still uses the former version's language model (the page then offers the new one)."""
        found = {k: dict(v) for k, v in self.s.model_downloads.items()}
        if "language" not in found:
            owed = self.s.adapters.update.model_owed()
            if owed:
                found["language"] = {"state": "owed", "message": owed}
        return found

    def update_state(self) -> dict[str, Any]:
        """Progress of the detached updater (`run/update_state.json`): idle, running, done or failed.

        `unsigned_note` is added for as long as the running version trusts no release key (card
        update-signing): the sentence Settings > Updates shows, read from this program's own key list now."""
        state = updater.read_update_state(self.s.paths)
        if not self._checks_signatures():
            from ns_supervisor.update import NO_KEY_SHORT

            state["unsigned_note"] = NO_KEY_SHORT
        return state

    def _checks_signatures(self) -> bool:
        """True when this install trusts a release key, so `ns update` refuses a package without `.sig`."""
        from ns_supervisor import releases

        return bool(releases.trusted_keys())

    def update_apply(self) -> dict[str, Any]:
        """Install the newest version (`ns update --github`, rolls back on failure)."""
        if self.s.draining:
            raise ApiError(503, "shutting_down", "Nightshift is shutting down.")
        self.s.log.warn("update_apply", "update started from the dashboard")
        res = self.s.adapters.update.apply()
        if res.get("state") == "unavailable":
            raise ApiError(501, "update_unavailable", str(res.get("message") or "Updating from GitHub is not available yet."))
        return res

    def update_apply_file(
        self, zip_name: str, zip_fh: BinaryIO, sha_fh: BinaryIO | None, sig_fh: BinaryIO | None = None
    ) -> dict[str, Any]:
        """Install an update from files the owner picked: the zip, its `.sha256` and its `.sig`.

        They are saved under `data/updates/` (as `<zip name>.sha256` and `<zip name>.sig`, where `ns update`
        looks for them) and `ns update <zip>` does the rest: it refuses a zip without a matching digest
        (`NS-E701`) or without the signature of a release key this version trusts (`NS-E707`) before anything
        is stopped, then installs with a rollback. The digest is checked here too, on the finished temporary
        file, so a zip that does not match its checksum file is never put under its name in `data/updates`
        (409, nothing saved); `ns update` checks it again. The `.sig` is asked for only when this version
        trusts a key (400 `no_signature`, nothing saved): before the release key exists a candidate has none.
        """
        if self.s.draining:
            raise ApiError(503, "shutting_down", "Nightshift is shutting down.")
        if self.s.store.running() is not None:
            raise ApiError(
                409, "job_running", "A job is running right now.",
                hint="Wait for it to finish (or cancel it), then install the update.",
            )
        name = Path(zip_name or "").name
        if not UPDATE_ZIP_RE.match(name):
            raise ApiError(
                400, "bad_file_type", "Choose the file named Nightshift-Update-<version>.zip.",
                hint="The Setup zip is for a first install. The Update zip is the other file in the release.",
            )
        if sha_fh is None:
            raise ApiError(
                400, "no_checksum", f"Choose {name}.sha256 as well.",
                hint="Pick both files at once. The update is refused without its checksum file.",
            )
        text = sha_fh.read(4096).decode("utf-8", errors="replace").strip()
        if not text:
            raise ApiError(400, "empty_file", f"{name}.sha256 is empty.")
        want = text.split()[0].lower()
        if len(want) != 64 or any(c not in "0123456789abcdef" for c in want):
            raise ApiError(
                400, "bad_checksum", f"{name}.sha256 does not hold a SHA256 digest.",
                hint="Choose the .sha256 file that belongs to this release, as it was downloaded.",
            )
        signature = sig_fh.read(4096) if sig_fh is not None else None
        if signature is None and self._checks_signatures():
            raise ApiError(
                400, "no_signature", f"Also choose {name}.sig",
                hint="Pick the three files of the release at once (hold Ctrl): the .zip, its .sha256 and its .sig. "
                "Nightshift installs an update only when the release key signed it. Nothing was changed",
            )
        if signature is not None and not signature.strip():
            raise ApiError(400, "empty_file", f"{name}.sig is empty.")
        folder = self.s.paths.data / "updates"
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / name
        side = folder / f"{name}.sha256"

        def check(tmp: Path) -> None:
            """The digest of the finished temporary file, before it is moved under the name `ns update` takes."""
            if tmp.stat().st_size == 0:
                raise ApiError(400, "empty_file", "That file is empty.")
            with tmp.open("rb") as f:
                got = hashlib.file_digest(f, "sha256").hexdigest()
            if got != want:
                raise ApiError(
                    409, "update_refused",
                    f"NS-E701: SHA256 mismatch for {name}: expected {want[:12]}, got {got[:12]}; "
                    "the file was not saved.",
                    hint="Download the Update zip and its .sha256 again, both from the same release.",
                )

        _save_upload(zip_fh, dest, MAX_UPDATE_BYTES, "That file is larger than 200 MB, so it is not an update.", verify=check)
        write_text_atomic(side, f"{want}  {name}\n", newline=None)  # `ns update` reads it next
        sig = folder / f"{name}.sig"
        if signature is None:  # (one left by an earlier upload or download belongs to another file)
            sig.unlink(missing_ok=True)
        else:
            write_bytes_atomic(sig, signature)  # as it was chosen: `ns update` judges it, the one place
        self.s.log.warn("update_apply_file", "update started from an uploaded file", file=name)
        res = self.s.adapters.update.apply_file(dest)
        if res.get("state") == "error":
            raise ApiError(409, "update_refused", str(res.get("message") or "The update was refused."))
        if res.get("state") == "unavailable":
            raise ApiError(501, "update_unavailable", str(res.get("message") or "Updating is not available yet."))
        return res

    # --- series workshop (read-only list plus "Produce next part") ---
    def series(self) -> list[dict[str, Any]]:
        """Workshop stories with per-part status, read from the story folders."""
        return self.s.adapters.series.listing()

    def produce_next_part(self, slug: str) -> dict[str, Any]:
        """Queue the next approved part of `slug` as a `series_part` job and wake the worker."""
        if self.s.draining:
            raise ApiError(503, "shutting_down", "Nightshift is shutting down and not accepting new jobs.")
        try:  # NS-E104 comes from `Workshop.produce` (D-33), before any job folder or queue row is made
            queued = self.s.adapters.series.queue_next(slug)
        except NsError as e:
            if e.code != "NS-E104":
                raise
            raise room_refusal(e) from e
        for item in queued:
            self.s.worker.enqueue(str(item["job_id"]))
            rec = self.s.store.get(str(item["job_id"]))
            if rec is not None:
                self.s.hub.publish("dashboard_job", rec.to_dict())
        self.s.log.info("series_part_queued", slug=slug, parts=[q["part"] for q in queued])
        return {"slug": slug, "queued": queued}
