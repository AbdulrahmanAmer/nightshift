"""T15b (10b-01, 10b-02, 08a-10): Nightshift Code says who holds the card while it waits, and does not leave
an OpenCode window open over a model that is gone.

The engine is a small HTTP server on a port of its own that answers `/status` with a state the test sets and
`/acquire` after a delay the test sets. OpenCode is a real executable compiled for the test that sleeps for
FAKE_OC_SLEEP_S seconds, so the launcher starts, watches and ends a real process. Every launcher runs as the
shortcut runs it (`powershell -File`, Enter sent to the pause) with a look interval of one second
(NS_CODE_POLL_S) so a test does not wait ten.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil
import pytest

from ns_supervisor import pwsh

LAUNCHERS = Path(__file__).resolve().parents[1] / "launchers"
pytestmark = pytest.mark.skipif(pwsh.find_powershell() is None, reason="powershell not on PATH")

FAKE_OPENCODE = (
    "public static class P { public static int Main(string[] a) {"
    " System.Threading.Thread.Sleep(1000 * int.Parse("
    "System.Environment.GetEnvironmentVariable(\"FAKE_OC_SLEEP_S\") ?? \"0\")); return 0; } }"
)


@pytest.fixture(scope="module")
def fake_opencode(tmp_path_factory: pytest.TempPathFactory) -> Path:
    exe = tmp_path_factory.mktemp("fake_opencode") / "opencode.exe"
    ps = pwsh.find_powershell()
    assert ps is not None
    built = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command",
         f"Add-Type -TypeDefinition '{FAKE_OPENCODE}' -OutputAssembly '{exe}' "
         "-OutputType ConsoleApplication"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert built.returncode == 0 and exe.is_file(), built.stdout + built.stderr
    return exe


class Engine:
    """The supervisor's API as far as the launcher uses it."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, Any]] = []
        self.status: dict[str, Any] = {}
        self.acquire_delay = 0.0
        self.acquire_error: int | None = None
        self.die_after_acquire = False
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, body: Any) -> None:
                raw = json.dumps(body).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_GET(self) -> None:  # noqa: N802
                self._send(200, engine.status if self.path == "/status" else {"ok": True})

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                engine.posts.append((self.path, body))
                if self.path == "/acquire":
                    time.sleep(engine.acquire_delay)
                    if engine.acquire_error:
                        self._send(engine.acquire_error, {"detail": "the card is not free"})
                        return
                    self._send(200, {"endpoint": "http://127.0.0.1:1", "service": "llama"})
                    if engine.die_after_acquire:
                        threading.Thread(target=engine.close, daemon=True).start()
                    return
                self._send(200, {"ok": True})

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def paths(self) -> list[str]:
        return [p for p, _ in self.posts]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def status(owner: str | None, llama: str) -> dict[str, Any]:
    return {"gpu_owner": owner, "gpu_service": "llama" if owner else None, "waiting": [],
            "services": {"llama": {"state": llama, "ctx": 16384}}}


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = Engine()
    yield eng
    try:
        eng.close()
    except OSError:
        pass


def run_code(
    eng: Engine, home: Path, fake: Path, *, sleep_s: int, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "runtime.json").write_text(
        json.dumps({"supervisor_port": eng.port, "llama": {"flags": {"ctx": 16384}}}), encoding="utf-8")
    (home / "bin" / "opencode").mkdir(parents=True, exist_ok=True)
    (home / "bin" / "opencode" / "opencode.exe").write_bytes(fake.read_bytes())
    (home / "profile").mkdir(exist_ok=True)
    ps = pwsh.find_powershell()
    assert ps is not None
    env = {**os.environ, "NIGHTSHIFT_HOME": str(home), "USERPROFILE": str(home / "profile"),
           "FAKE_OC_SLEEP_S": str(sleep_s), "NS_CODE_POLL_S": "1"}
    return subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(LAUNCHERS / "nightshift-code.ps1")],
        input="\n", capture_output=True, text=True, timeout=timeout, env=env, check=False,
        cwd=home,       # (PowerShell caches its analysis under USERPROFILE: keep it out of the repo)
    )


def code_log(home: Path) -> str:
    return "\n".join(f.read_text(encoding="utf-8") for f in sorted((home / "logs").glob("code-*.log")))


def opencode_pid(home: Path) -> int | None:
    found = re.search(r"ending OpenCode \(pid (\d+)\)", code_log(home))
    return int(found.group(1)) if found else None


# ------------------------------------------------------------------------------------------- 10b-01
def test_a_model_that_stopped_ends_opencode_gives_the_card_back_and_says_so(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.status = status("opencode", "stopped")        # llama is down, not loaded again
    started = time.monotonic()
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=25)
    took = time.monotonic() - started
    assert r.returncode == 1, r.stdout + r.stderr
    assert "The coding model stopped" in r.stdout and "gave the graphics card back" in r.stdout, r.stdout
    assert took < 22, f"the launcher waited for OpenCode to end by itself ({took:.0f} s)"
    assert engine.paths() == ["/acquire", "/release"], engine.posts            # the card was given back
    pid = opencode_pid(tmp_path)
    assert pid is not None and not psutil.pid_exists(pid), "OpenCode was left running"


def test_a_model_that_is_loading_again_is_not_a_reason_to_end_opencode(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.status = status("opencode", "starting")        # the engine loads it again for the Code lease
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=6)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "coding model stopped" not in r.stdout
    assert engine.paths() == ["/acquire", "/release"]


def test_the_card_taken_from_code_ends_opencode_and_says_so(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.status = status(None, "stopped")               # released from the Queue page: nobody holds it
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=25)
    assert r.returncode == 1 and "no longer held by Nightshift Code" in r.stdout, r.stdout + r.stderr
    pid = opencode_pid(tmp_path)
    assert pid is not None and not psutil.pid_exists(pid)


def test_an_engine_that_stopped_ends_opencode_and_does_not_pretend_to_release(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.status = status("opencode", "ready")
    engine.die_after_acquire = True                       # Stop All, or an update, after the model loaded
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=40, timeout=150)
    assert r.returncode == 1 and "Nightshift stopped" in r.stdout, r.stdout + r.stderr
    assert "Could not release" not in r.stdout           # nobody left to give the card back to
    pid = opencode_pid(tmp_path)
    assert pid is not None and not psutil.pid_exists(pid)


# ------------------------------------------------------------------------------------------- 10b-02
def test_the_wait_for_the_card_says_who_has_it_and_keeps_saying_it(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.status = status("studio:night-1", "ready")     # a render holds the card
    engine.acquire_delay = 4.0
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=0)
    assert "in use by a Nightshift video job (studio:night-1)" in r.stdout, r.stdout
    assert r.stdout.count("Still waiting for the graphics card: a Nightshift video job") >= 2, r.stdout
    assert "Nightshift Code now holds the graphics card" in r.stdout   # what the window does once it has it


def test_a_wait_that_fails_leaves_the_queue_instead_of_releasing_a_card_it_never_had(
    tmp_path: Path, engine: Engine, fake_opencode: Path
) -> None:
    engine.acquire_error = 500
    r = run_code(engine, tmp_path, fake_opencode, sleep_s=0)
    assert r.returncode == 1 and "Nightshift Code stopped" in r.stdout, r.stdout + r.stderr
    assert "the card is not free" in r.stdout            # the engine's own words
    assert engine.paths() == ["/acquire", "/release_owner"], engine.posts
    assert engine.posts[1][1] == {"owner": "opencode"}


# ------------------------------------------------------------------------------------------- the helpers
def common(snippet: str, eng: Engine, home: Path) -> subprocess.CompletedProcess[str]:
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "runtime.json").write_text(json.dumps({"supervisor_port": eng.port}), encoding="utf-8")
    script = f". '{LAUNCHERS / '_common.ps1'}'\n{snippet}\n"
    return pwsh.run_powershell(script, env_extra={"NIGHTSHIFT_HOME": str(home)}, timeout_s=90)


@pytest.mark.parametrize(("holder", "words"), [
    ("studio:night-7", "a Nightshift video job (studio:night-7)"),
    ("dashboard:assistant:1", "the assistant in the dashboard"),
    ("opencode", "another Nightshift Code window"),
    ("", ""),
])
def test_the_card_holder_is_named_for_the_owner(
    tmp_path: Path, engine: Engine, holder: str, words: str
) -> None:
    r = common(
        "$s = '{\"gpu_owner\": \"" + holder + "\"}' | ConvertFrom-Json; "
        "Write-Output ('W=' + (Get-NsCardHolderWords -Status $s))",
        engine, tmp_path)
    assert r.stdout.strip() == f"W={words}", r.stdout + r.stderr


@pytest.mark.parametrize(("raw", "verdict"), [
    ('{"gpu_owner":"opencode","services":{"llama":{"state":"ready"}}}', "ok"),
    ('{"gpu_owner":"opencode","services":{"llama":{"state":"starting"}}}', "ok"),
    ('{"gpu_owner":"opencode","services":{"llama":{"state":"stopped"}}}', "stopped"),
    ('{"gpu_owner":"opencode","services":{"llama":{"state":"error"}}}', "down"),
    ('{"gpu_owner":null,"services":{"llama":{"state":"ready"}}}', "lost"),
    ('{"gpu_owner":"studio:x","services":{"llama":{"state":"ready"}}}', "lost"),
    ('{"state":"running"}', "unknown"),                     # an engine (or a fake) that does not say
    ('{"gpu_owner":"opencode"}', "unknown"),
])
def test_the_verdict_on_codes_hold_of_the_model(
    tmp_path: Path, engine: Engine, raw: str, verdict: str
) -> None:
    r = common(
        "$s = '" + raw + "' | ConvertFrom-Json; "
        "Write-Output ('V=' + (Get-NsCodeLeaseVerdict -Status $s -Owner 'opencode'))",
        engine, tmp_path)
    assert r.stdout.strip() == f"V={verdict}", r.stdout + r.stderr


def test_a_request_that_the_engine_refuses_throws_with_the_engines_words(
    tmp_path: Path, engine: Engine
) -> None:
    engine.acquire_error = 409
    r = common(
        "try { Invoke-NsPostWaiting -Path '/acquire' -Body @{ owner = 'x' } -TimeoutSec 20 -TickSec 1 } "
        "catch { Write-Output ('ERR=' + $_.Exception.Message) }", engine, tmp_path)
    assert "ERR=" in r.stdout and "the card is not free" in r.stdout, r.stdout + r.stderr


def test_a_request_that_is_never_answered_ends_at_its_time_limit(tmp_path: Path, engine: Engine) -> None:
    engine.acquire_delay = 8.0
    r = common(
        "try { Invoke-NsPostWaiting -Path '/acquire' -Body @{ owner = 'x' } -TimeoutSec 2 -TickSec 1 } "
        "catch { Write-Output ('ERR=' + $_.Exception.Message) }", engine, tmp_path)
    assert "ERR=The engine did not answer within 2 seconds" in r.stdout, r.stdout + r.stderr
