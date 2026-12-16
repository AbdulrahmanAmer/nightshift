"""C2 SupervisorClient: the real `ns_common.acquire.Acquirer` over HTTP (spec 15.3)."""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from installer.stage2.web import venvrepair
from ns_common import card_times, ports
from ns_common.acquire import Endpoint, Service
from ns_common.config import load_install_state
from ns_common.errors import NsError, load_errors
from ns_common.models import Runtime
from ns_common.paths import Paths, repo_root
from ns_supervisor.childenv import child_env
from ns_supervisor.procs import UNDER_ENGINE_ENV
from ns_supervisor.services import venv_python

DEFAULT_URL = "http://127.0.0.1:8099"


class SupervisorClient:
    """Blocking client for the supervisor API. Implements the `Acquirer` protocol."""

    def __init__(
        self, base_url: str = DEFAULT_URL, *, client: httpx.Client | None = None, timeout_s: float = 30
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=timeout_s)
        #: The process named at every acquire that names none itself (None: none is named).
        self.pid: int | None = None

    @classmethod
    def from_runtime(cls, rt: Runtime) -> SupervisorClient:
        """Client for the supervisor port in `runtime.json`."""
        return cls(f"http://127.0.0.1:{rt.supervisor_port}")

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _error(r: httpx.Response) -> NsError:
        try:
            body = r.json()
            code = str(body["code"])
            if code in load_errors():
                return NsError(code, str(body.get("detail", "")))
        except (ValueError, KeyError, TypeError):
            pass
        return NsError("NS-E202", f"supervisor answered HTTP {r.status_code}: {r.text[:200]}")

    def _call(
        self, method: str, path: str, *, body: dict[str, Any] | None = None, timeout_s: float | None = None
    ) -> Any:
        try:
            if timeout_s is None:
                r = self.client.request(method, f"{self.base_url}{path}", json=body)
            else:
                r = self.client.request(method, f"{self.base_url}{path}", json=body, timeout=timeout_s)
        except httpx.HTTPError as e:
            raise NsError("NS-E202", f"supervisor unreachable at {self.base_url}: {e}") from e
        if r.status_code >= 400:
            raise self._error(r)
        return r.json()

    # ------------------------------------------------------------------ Acquirer
    def acquire(
        self,
        service: Service,
        owner: str,
        *,
        model_alias: str | None = None,
        timeout_s: int = 7200,
        pid: int | None = None,
        vram_wait: bool = False,
    ) -> Endpoint:
        """Acquire `service` for `owner`; blocks while the GPU is busy (up to `timeout_s`).

        `pid`: the caller's own process (else `self.pid`); the engine frees the GPU once it is gone (sent only
        when given).
        `vram_wait`: the nightly's load may wait for the card's memory inside `timeout_s` (sent only when set;
        anyone else gets NS-E208 at once when other programs hold it).
        """
        body: dict[str, Any] = {
            "service": service,
            "owner": owner,
            "model_alias": model_alias,
            "wait": True,
            "timeout_s": timeout_s,
        }
        pid = self.pid if pid is None else pid
        if pid is not None:
            body["pid"] = pid
        if vram_wait:
            body["vram_wait"] = True
        r = self._call("POST", "/acquire", body=body, timeout_s=card_times.answer_s(timeout_s))
        return Endpoint(str(r["endpoint"]), r.get("model_alias"))

    def release(self, service: Service, owner: str) -> None:
        """Release a service acquired earlier."""
        self._call("POST", "/release", body={"service": service, "owner": owner})

    def heartbeat(self, owner: str) -> bool:
        """`POST /heartbeat`: the holder of the GPU lease is alive; False when `owner` no longer holds it."""
        return bool(self._call("POST", "/heartbeat", body={"owner": owner}, timeout_s=10).get("ok"))

    def release_owner(self, owner: str) -> bool:
        """`POST /release_owner`: free everything `owner` holds or waits for (its process is gone)."""
        return bool(self._call("POST", "/release_owner", body={"owner": owner}, timeout_s=30).get("ok"))

    # ------------------------------------------------------------------ extras
    def status(self) -> dict[str, Any]:
        """`GET /status`."""
        return dict(self._call("GET", "/status", timeout_s=10))

    def is_up(self) -> bool:
        """True when the supervisor answers `/status`."""
        try:
            self.status()
        except NsError:
            return False
        return True

    def stop_all(self) -> None:
        """`POST /stop_all`: terminate every model service."""
        self._call("POST", "/stop_all", timeout_s=120)

    def shutdown(self, grace_s: float = 30) -> None:
        """`POST /shutdown`: stop children and exit the supervisor."""
        self._call("POST", "/shutdown", body={"grace_s": grace_s}, timeout_s=grace_s + 120)

    def warmup(self, service: str) -> str:
        """`POST /warmup`: start a service without an owner; returns its state."""
        r = self._call("POST", "/warmup", body={"service": service}, timeout_s=300)
        return str(r["state"])

    def run_finished(self) -> bool:
        """`POST /run_finished`: the nightly run is done; True when the engine will now leave on its own
        (it stays when the dashboard is open)."""
        return bool(self._call("POST", "/run_finished", timeout_s=10).get("exit_scheduled"))

    def publish_event(self, kind: str, data: dict[str, Any]) -> None:
        """`POST /events`: publish job progress to the dashboard status strip."""
        self._call("POST", "/events", body={"kind": kind, "data": data}, timeout_s=10)


def spawn_supervisor(paths: Paths, *, headless: bool = True) -> None:
    """Start `python -m ns_supervisor.app` detached from the caller (survives its exit)."""
    cmd = [venv_python(paths, "supervisor"), "-m", "ns_supervisor.app"]
    if headless:
        cmd.append("--headless")
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | 0x08000000
    # the engine is not below an engine, whatever started this command (the update worker may be)
    env = child_env(also=(UNDER_ENGINE_ENV,))
    # not the caller's directory: `ns verify --quick` runs with the app folder as cwd, and an engine (with its
    # llama-server and TTS children) that inherited it would block the folder rename of a rollback
    cwd = str(paths.home) if paths.home.is_dir() else None
    try:
        subprocess.Popen(  # detached on purpose: the engine outlives this command
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
            env=env,
            cwd=cwd,
        )
    except OSError as e:
        raise NsError("NS-E202", f"cannot start the supervisor: {e}") from e


def _program(paths: Paths) -> Path:
    """The program folder the engine of this home runs (`control.app_path`, which imports this module)."""
    st = load_install_state(paths)
    return Path(st.app_path) if st.app_path else repo_root()


def start_gate(paths: Paths, client: SupervisorClient | None = None) -> None:
    """`NS-W210` when Nightshift may not start the engine now (`venvrepair.start_refusal`: a repair record
    waits for the program in place, or an update is refreshing the environments). With `client`, an engine
    that already answers lets it through, as `ensure_running` does. The CLI entries that will need the
    engine (`studio run`, the voice commands, `ns verify`) call it first, so a refusal leaves nothing behind
    (no job folder, no ledger row, no report).

    The two files are read first and the engine is asked only when they refuse: with nothing pending the
    gate costs a file check and no connection, so a command's own refusals that come after it (no footage
    key, no channel) are said as before, without the engine being asked anything."""
    why = venvrepair.start_refusal(paths.home, _program(paths))
    if why is None or (client is not None and client.is_up()):
        return
    raise NsError("NS-W210", why)


def ensure_running(
    client: SupervisorClient,
    paths: Paths,
    *,
    headless: bool = True,
    wait_s: float = 30,
    spawn: Callable[[], None] | None = None,
) -> None:
    """Start the supervisor if `/status` is down and wait for it. Raises `NS-E202` if it never answers.

    D-39b: every Python route that starts the engine comes through here (`studio run` and any studio
    command that needs a model, `studio dashboard`, `ns verify`, the relaunch after an update), so here,
    before anything is spawned, an environment an update left unfinished stops the start: `NS-W210` with
    the way out (`venvrepair.start_refusal`). An engine that already answers is not started, so nothing is
    refused then."""
    if client.is_up():
        return
    start_gate(paths)
    if spawn is None and (port := urlsplit(client.base_url).port):
        ports.ensure_free({"supervisor": port})          # a foreign program holds it: say so
    (spawn or (lambda: spawn_supervisor(paths, headless=headless)))()
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if client.is_up():
            return
        time.sleep(0.25)
    raise NsError("NS-E202", f"supervisor did not answer at {client.base_url} within {wait_s:.0f}s")
