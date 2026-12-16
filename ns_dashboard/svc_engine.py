"""Engine state for the status strip, the `/api/status` object and engine commands (component C9)."""

from __future__ import annotations

import json
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import ns_common
from ns_common import devmode
from ns_common.commandline import render
from ns_common.config import load_install_state, load_runtime
from ns_common.errors import NsError
from ns_common.models import GpuStatus, StatusGpuWait
from ns_common.sizes import gb_value, size_text
from ns_common.voice_files import narrator
from ns_dashboard.errors import ApiError, SupervisorUnavailable
from ns_dashboard.events import iter_sse
from ns_dashboard.state import (
    AppState,
    load_dashboard_settings,
    schedule_is_registered,
    status_schedule_mode,
)
from ns_dashboard.svc_channels import ChannelsService
from ns_dashboard.svc_outputs import OutputsService
from ns_studio import ownership

#: GPU owner names that are Nightshift's own (a foreign holder such as `opencode` has none of these prefixes).
NIGHTSHIFT_OWNERS = ("studio:", "dashboard:", "workshop:")
SERVICE_LABELS = {
    "llama": "the language model",
    "tts": "the voice engine",
    "whisper": "speech recognition",
    "embed": "the search model",
}
FORMAT_LABELS = {
    "master_first": "a full video plus Shorts",
    "shorts_only": "Shorts",
    "series_compilation": "a series compilation",
}


def disk_info(home: Path) -> dict[str, Any]:
    """Free and total GB of the drive that holds `home` (nearest existing parent)."""
    probe = home
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return {"free_gb": None, "total_gb": None, "home": str(home)}
    return {
        "free_gb": gb_value(usage.free),  # binary GB, as Windows shows the drive (G-42)
        "total_gb": gb_value(usage.total),
        "home": str(home),
    }


#: Seconds between the shutdown reply and the supervisor call, so the reply is written first.
SHUTDOWN_DELAY_S = 0.5


def run_later(delay_s: float, fn: Callable[[], None]) -> None:
    """Run `fn` on a daemon timer thread after `delay_s`; the caller never waits for it."""
    timer = threading.Timer(delay_s, fn)
    timer.daemon = True
    timer.name = "ns-dashboard-shutdown"
    timer.start()


class EngineService:
    """Composes supervisor state, dashboard jobs and schedule into the objects the UI shows."""

    def __init__(
        self,
        state: AppState,
        channels: ChannelsService,
        outputs: OutputsService,
        *,
        clock: Callable[[], datetime] = datetime.now,
        monotonic: Callable[[], float] = time.monotonic,
        heartbeat_s: float = 2.0,
        shutdown_delay_s: float = SHUTDOWN_DELAY_S,
        schedule: Callable[[float, Callable[[], None]], None] | None = None,
    ) -> None:
        self.s = state
        self.channels = channels
        self.outputs = outputs
        self.clock = clock
        self.monotonic = monotonic
        self.heartbeat_s = heartbeat_s
        self.shutdown_delay_s = shutdown_delay_s
        self.schedule = schedule or run_later

    # --- schedule ---
    def next_run(self) -> datetime | None:
        """Next occurrence of the nightly run time (local time); None unless Automatic runs are on (an
        enabled Windows task) and a channel is active: no run is coming, so no page may show one."""
        if not schedule_is_registered(self.s.paths):
            return None
        if not any(c.status == "active" for c in self.channels.load_all()):
            return None
        hh, mm = (int(x) for x in str(load_dashboard_settings(self.s.paths)["run_time"]).split(":"))
        now = self.clock()
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return at if at > now else at + timedelta(days=1)

    # --- engine object ---
    def engine(self, st: dict[str, Any] | None = None) -> dict[str, Any]:
        """`{state, detail, elapsed_s, vram_owner, reachable, ...}` for the status strip."""
        if st is None:
            st = self.s.link.status()
        reachable = st is not None
        services = (st or {}).get("services") or {}
        gpu_owner = (st or {}).get("gpu_owner")
        running = self.s.store.running()
        now = self.monotonic()
        starting = [n for n, v in services.items() if isinstance(v, dict) and v.get("state") == "starting"]
        for name in list(self.s.loading_since):
            if name not in starting:
                del self.s.loading_since[name]
        for name in starting:
            self.s.loading_since.setdefault(name, now)
        state, detail, elapsed = "idle", "Services idle", None
        loading_service = None
        wait = self._gpu_wait((st or {}).get("gpu_wait"))
        if not reachable:
            detail = "Engine not running"
        elif "services" not in (st or {}):
            state, detail = "starting", "Engine starting"
        elif wait is not None:  # vram-busy: a nightly load waits for the card's memory (the Queue says why)
            state, detail = "loading", "Waiting for the graphics card's memory"
            loading_service = wait["service"]
        elif starting:
            loading_service = starting[0]
            state = "loading"
            detail = f"Loading {self._label(loading_service)}..."
            elapsed = int(now - self.s.loading_since[loading_service])
        elif running is not None:
            state, detail = "working", running.message or "Working"
        elif gpu_owner or any(isinstance(v, dict) and v.get("state") == "ready" for v in services.values()):
            state, detail = "ready", "Ready"
        if self.s.draining:
            detail = "Shutting down..."
        extra = {"gpu_wait": wait} if wait is not None else {}  # only while it waits
        return {
            **extra,
            "state": state,
            "detail": detail,
            "elapsed_s": elapsed,
            "vram_owner": gpu_owner,
            "reachable": reachable,
            "service": loading_service,
            "draining": self.s.draining,
            "progress": round(running.progress * 100, 1) if running is not None else None,
        }

    # --- /api/status ---
    def status(self) -> dict[str, Any]:
        """The object behind `GET /api/status` and every `status` event."""
        refresh = getattr(self.s.adapters.schedule, "refresh", None)
        if refresh is not None:     # the real adapter looks at the Windows task; a fake has none
            refresh()
        st = self.s.link.status()
        engine = self.engine(st)
        cards = self.channels.load_all()
        counts = self.outputs.counts()
        running = self.s.store.running()
        nxt = self.next_run()
        runs = self.s.db.query("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1")
        incidents = self.s.db.query(
            "SELECT channel, ts, kind, note FROM incidents ORDER BY rowid DESC LIMIT 5"
        )
        recent = self.s.db.one(
            "SELECT * FROM dashboard_jobs WHERE status NOT IN ('queued', 'running')"
            " ORDER BY rowid DESC LIMIT 1"
        )
        last_error = None
        if recent is not None and recent["status"] == "failed":
            # stored raw in the database; shown with its commands as this owner types them (FN-3)
            shown = render(recent["message"], self.s.paths.home) if recent["message"] else recent["message"]
            last_error = {"job_id": recent["job_id"], "message": shown, "kind": recent["kind"]}
        settings = load_dashboard_settings(self.s.paths)
        on = schedule_is_registered(self.s.paths)
        pending = {r["channel"]: int(r["n"]) for r in self.s.db.query(
            "SELECT channel, COUNT(*) AS n FROM outputs WHERE status = 'pending' GROUP BY channel"
        )}
        return {
            "version": ns_common.__version__,
            "engine": engine,
            "next_run": nxt.isoformat(timespec="minutes") if nxt else None,
            "next_run_in_s": int((nxt - self.clock()).total_seconds()) if nxt else None,
            "schedule_time": settings["run_time"],
            # Automatic runs: on only while Windows has an enabled task (F-E11); off is a normal state
            "schedule_registered": on,
            "schedule_mode": status_schedule_mode(self.s.paths),
            "outbox": counts,
            "channels": [
                {
                    "slug": c.slug,
                    "display_name": c.display_name,
                    "status": c.status,
                    "niche": c.niche,
                    "voice": narrator(c.voice) or c.voice.mode,
                    "masters_per_week": c.masters_per_week,
                    "publish_window": c.publish_window,
                    "format": c.format,
                    "pending": pending.get(c.slug, 0),
                    "tonight": self._tonight(c.status, c.format, settings["run_time"] if on else None),
                }
                for c in cards
            ],
            "services": {
                n: {"state": v.get("state", "stopped"), "vram_mb": v.get("vram_mb")}
                for n, v in ((st or {}).get("services") or {}).items()
                if isinstance(v, dict)
            },
            "disk": disk_info(self.s.paths.home),
            "job": running.to_dict() if running else None,
            "queue": {**self.s.store.counts(), "scheduled": len(self.s.store.scheduled())},
            "last_run": self._run_row(runs[0]) if runs else None,
            "incidents": [dict(r) for r in incidents],
            "last_error": last_error,
            "gpu": self._gpu((st or {}).get("gpu")),
            "test_mode": devmode.test_mode(self.s.paths, fake_services=self.s.fake_services),
        }

    @staticmethod
    def _gpu_wait(raw: Any) -> dict[str, Any] | None:
        """The engine's `gpu_wait` as `StatusGpuWait`, or None when it is absent or malformed."""
        if not isinstance(raw, dict):
            return None
        try:
            return StatusGpuWait.model_validate(raw).model_dump(mode="json")
        except ValueError:
            return None

    @staticmethod
    def _gpu(raw: Any) -> dict[str, Any] | None:
        """The supervisor's `gpu` block as `GpuStatus`, or None when it is absent or malformed."""
        if not isinstance(raw, dict):
            return None
        try:
            return GpuStatus.model_validate(raw).model_dump(mode="json")
        except ValueError:
            return None

    @staticmethod
    def _tonight(status: str, fmt: str, run_time: str | None) -> str:
        if status == "paused":
            return "Paused - nothing will be made"
        if run_time is None:
            return "Nothing tonight: automatic runs are off"
        return f"Makes {FORMAT_LABELS.get(fmt, fmt)} at {run_time}"

    def _run_row(self, row: Any) -> dict[str, Any]:
        """A `runs` row as the API shows it. `state` says whether it is `running` (a live owner), `finished`,
        `failed` or `interrupted` (killed: no finish time and nobody holding it), so an unfinished run is
        never shown as if it were a finished or a running one; `note` says why."""
        summary = None
        if row["summary_json"]:
            try:
                summary = json.loads(row["summary_json"])
            except ValueError:
                summary = None
        duration = None
        if row["finished_at"]:
            try:
                a = datetime.fromisoformat(row["started_at"])
                b = datetime.fromisoformat(row["finished_at"])
                duration = round((b - a).total_seconds(), 1)
            except ValueError:
                duration = None
        body = summary if isinstance(summary, dict) else {}
        if isinstance(body.get("interrupted_jobs"), list):  # as true now, not as when the run was closed
            body = {
                **body,
                "interrupted_jobs": ownership.current_interrupted(
                    self.s.paths, self.s.db, body["interrupted_jobs"]
                ),
            }
        state, note = ownership.run_state(
            self.s.paths, row["run_id"], row["started_at"], row["finished_at"], body
        )
        return {
            "run_id": row["run_id"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "mode": row["mode"],
            "duration_s": duration,
            "summary": body,
            "state": state,
            "interrupted": state == "interrupted",
            "note": render(note, self.s.paths.home) if isinstance(note, str) else note,     # shown (FN-3)
        }

    def runs(self, limit: int = 30) -> list[dict[str, Any]]:
        """Recent runs, newest first."""
        n = max(1, min(limit, 200))
        rows = self.s.db.query("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (n,))
        return [self._run_row(r) for r in rows]

    # --- morning notes ---
    def notes(self) -> list[dict[str, Any]]:
        """The waiting morning notes, oldest first, each with the `id` the bell sends back to dismiss it.
        The notes have one owner, `ns_supervisor.notify`; this only asks it. They are stored with the plain
        `ns ...` words and shown as this install's owner types them now (`notify.shown_notes`, FN-3)."""
        from ns_supervisor import notify

        shown: list[dict[str, Any]] = [dict(n) for n in notify.shown_notes(self.s.paths)]
        return shown

    def dismiss_notes(self, body: dict[str, Any]) -> dict[str, Any]:
        """The owner pressed Mark all read: remove the notes the bell showed, named by `ids`, and no other.

        A note that arrived after the page loaded is not in `ids` and waits for the next look. A body without
        `ids` (a page bundle of an older version in a tab that stayed open) changes nothing: 422.
        """
        from ns_supervisor import notify

        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise ApiError(
                422, "invalid_options", "'ids' must be the list of the notes that were shown.",
                hint="Reload the page and press Mark all read again.",
            )
        try:
            removed = notify.dismiss(self.s.paths, ids) if ids else 0
        except notify.NotesBusy as e:
            raise ApiError(
                503, "notes_busy",
                "Another part of Nightshift is writing a note right now, so nothing was removed.",
                hint="Press Mark all read again in a moment.",
            ) from e
        except OSError as e:
            raise ApiError(
                500, "notes_not_saved", f"The notes could not be changed, so nothing was removed: {e}",
                hint="Press Mark all read again; if it keeps failing, make a help file in Settings.",
            ) from e
        return {"ok": True, "removed": removed, "left": len(notify.read_notes(self.s.paths))}

    def _label(self, service: str) -> str:
        """The service in words, the language model with the size of the file this install loads (07-04)."""
        words = SERVICE_LABELS.get(service, service)
        if service != "llama":
            return words
        try:
            return f"{words} ({size_text(Path(load_runtime(self.s.paths).llama.model_path).stat().st_size)})"
        except (NsError, OSError, ValueError):      # no such file, or runtime.json cannot be read
            return words

    # --- commands ---
    def check_warmup(self, service: str | None) -> str:
        """The service `warmup` would start; refuses an unknown name and an engine that does not answer.

        The Assistant runs this before it shows its confirm card (D-27). The engine check is one status
        call: `link.warmup` needs the same engine, so a card for it would only be pressed into a refusal.
        """
        name = service or "llama"
        if name not in SERVICE_LABELS:
            raise ApiError(422, "unknown_service", f"Unknown service '{name}'.")
        if self.s.link.status() is None:
            raise SupervisorUnavailable()
        return name

    def warmup(self, service: str | None) -> dict[str, Any]:
        """Start `service` (default `llama`) so the first job is fast."""
        name = self.check_warmup(service)
        result = self.s.link.warmup(name)
        self.s.log.info("engine_warmup", service=name)
        return result

    def check_shutdown(self, grace_s: int | None) -> int:
        """The grace period `shutdown` would use; refuses one out of range and an engine that does not answer.

        `shutdown` starts with this and the Assistant runs it before it shows its confirm card (D-27), so the
        card and the Yes cannot disagree.
        """
        grace = int(grace_s) if grace_s is not None else 30
        if not 0 <= grace <= 300:
            raise ApiError(422, "invalid_options", "'grace_s' must be between 0 and 300.")
        if self.s.link.status() is None:
            raise SupervisorUnavailable()  # nothing to stop: keep refusing with 503 `engine_offline`
        return grace

    def shutdown(self, grace_s: int | None) -> dict[str, Any]:
        """Quit Nightshift: cancel the running job at its next stage boundary, answer, then stop the engine.

        The supervisor stops this dashboard as part of its own shutdown, so stopping the engine inside the
        request killed the connection before the reply (QA D-7). The route therefore logs, sets draining,
        cancels the job and builds the reply first; `link.shutdown` runs `shutdown_delay_s` later on a
        background timer, after the reply has been written. A failure of that call is logged, never raised.
        """
        grace = self.check_shutdown(grace_s)
        self.s.draining = True
        cancelled = self.s.worker.cancel_running()
        self.s.log.info("engine_shutdown", grace_s=grace, cancelled_job=cancelled)
        self.s.hub.publish("job", {"draining": True})
        reply = {"ok": True, "cancelled_job": cancelled}
        self.schedule(self.shutdown_delay_s, lambda: self._stop_engine(grace))
        return reply

    def _stop_engine(self, grace: int) -> None:
        """The deferred half of `shutdown`: ask the supervisor to stop. Never raises."""
        try:
            self.s.link.shutdown(grace)
        except SupervisorUnavailable as e:
            # The supervisor can close the connection while it stops its children, dashboard included.
            self.s.log.warn("engine_shutdown_unanswered", str(e), grace_s=grace)
        except ApiError as e:
            self.s.draining = False  # the engine refused: keep accepting jobs
            self.s.log.error("engine_shutdown_failed", e.message, code=e.code, grace_s=grace)
        except Exception as e:  # noqa: BLE001 - a background call must not die silently
            self.s.log.error("engine_shutdown_failed", f"{type(e).__name__}: {e}", grace_s=grace)

    def release_gpu(self, owner: Any) -> dict[str, Any]:
        """Free the GPU from `owner` (shown as "GPU held by ..." when a job died without giving it back).

        Only the current holder can be released, so a stale click cannot free somebody else's lease. The
        supervisor refuses (409 `gpu_in_use`) while a Nightshift job is still sending heartbeats: stop it
        from the Queue instead. Otherwise a Nightshift holder (`studio:`, `dashboard:`, `workshop:`) is
        stopped as well: when it is the job this dashboard runs, that job is cancelled through the worker.
        A foreign holder (for example `opencode`) is only released and the answer says the other program may
        still be using the GPU.
        """
        holder = (self.s.link.status() or {}).get("gpu_owner")
        if not isinstance(owner, str) or not owner:
            raise ApiError(422, "invalid_options", "'owner' is the name shown in \"GPU held by ...\".")
        if holder != owner:
            raise ApiError(409, "not_holding", "That owner no longer holds the GPU.")
        ours = owner.startswith(NIGHTSHIFT_OWNERS)
        freed = self.s.link.release_owner(owner, unless_alive=ours)  # refuses while it still beats
        stopped = self._stop_job_holding(owner) if ours else None
        self.s.log.info("engine_release_gpu", owner=owner, freed=freed, stopped_job=stopped, foreign=not ours)
        out: dict[str, Any] = {
            "ok": True, "released": freed, "owner": owner, "stopped_job": stopped, "foreign": not ours,
        }
        if not ours:
            out["note"] = f"The GPU lock is released, but {owner} may still be using the GPU."
        return out

    def _stop_job_holding(self, owner: str) -> str | None:
        """Cancel the job this dashboard runs when `owner` is one of its studio owners; its id or None."""
        from ns_dashboard.adapters import studio_owners  # adapters import this module's neighbours

        ctl = self.s.worker.running_control
        if ctl is None or owner not in studio_owners(ctl, ctl.params):
            return None
        self.s.worker.cancel(ctl.job_id)
        return ctl.job_id

    def stop_all(self) -> dict[str, Any]:
        """Stop every model process and cancel the running job."""
        self.s.link.stop_all()
        cancelled = self.s.worker.cancel_running()
        self.s.log.info("engine_stop_all", cancelled_job=cancelled)
        return {"ok": True, "cancelled_job": cancelled}

    # --- events ---
    def events(self, limit: int | None = None) -> Iterator[str]:
        """SSE frames for `GET /api/events`."""
        return iter_sse(self.s.hub.subscribe(), self.status, heartbeat_s=self.heartbeat_s, limit=limit)

    def runtime_summary(self) -> dict[str, Any] | None:
        """`runtime.json` as a dict, or None when it is missing or invalid."""
        try:
            return load_runtime(self.s.paths).model_dump(mode="json")
        except (NsError, ValueError, OSError):
            return None

    def install_summary(self) -> dict[str, Any]:
        """Version, app path and profile from `install_state.json`."""
        st = load_install_state(self.s.paths)
        return {"version": st.version, "app_path": st.app_path, "profile": st.profile}
