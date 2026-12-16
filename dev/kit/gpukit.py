"""The GPU kit (card gpu-kit, block E): one command the owner or partner runs on the GPU PC.

    GPU-KIT.cmd -> dev\\kit\\gpukit.ps1 (finds the install) -> this file, with the install's own Python.

It records the PC, runs the checks that fit a real install, makes one real story video on its own paused
channel, keeps Automatic runs on for two nights and, on a later run, collects everything into ONE zip under
`<home>\\kit\\` for the person to send back. It talks to the product only through its routes (the dashboard
API on 127.0.0.1, `ns` and `studio` of the install), reads the product's files and sends nothing anywhere.

Steps, state in `<home>\\kit\\<version>\\kit-state.json` (written atomically after each step's result): K0
start, K1 this PC, K2 each model once and the proofs, K3 the story video, K4 arm two nights, K5 night 1, K6
night 2, K7 collect and put back; K8 the person's questions (offered from K3 on, every run until answered).
Every step is safe to run twice; whatever stops the kit, the next run continues from the step it reached. A
failed step still ends in the zip. The kit records facts; whether the nights passed is the Head's reading.

THE KIT ENDS ONLY WHAT THE KIT STARTED, AND ONLY WHILE NOTHING ELSE DEPENDS ON IT. What is the kit's own is
shown by an id it recorded when it made the thing (the engine's own start record, a job id, a pid and its
creation time, a voice's name, a clip id) and checked against the product's present record before any end;
who else uses it is asked of the product each time (`Kit.others`: the engine's holder table, the studio's
owner table, the Dashboard's job table, the Dashboard-in-use probe, the update lock), never read from a flag
the kit kept. The kit never sends Stop All: it ends its own things one by one (`Kit.leave_engine` for the
engine), and what it leaves it says in one line ("Nightshift was left running because ...").

Nothing in the kit waits for input without an end, whatever its input is (a keyboard, a pipe nobody writes
to, a file, the NUL device, nothing): `timed_input` never waits in a read, the programs the kit starts get no
input of the kit's (`_run`), and GPU-KIT.cmd and gpukit.ps1 wait for a key or a line only at a keyboard and by
time. `--unattended` (GPU-KIT.cmd -Unattended) is for an agent's shell: no input is read and no question of
the owner's is asked or answered (they stay open, listed under "For the owner"); the run ends with one JSON
line and an exit code of a fixed set (`EXIT`, `UNATTENDED_HELP`, `last_line`).

`main(argv, env=...)` takes stand-ins for the clock, the product and the Windows readers (tests); the real
Windows readers refuse to run under pytest.
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import importlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

KIT_DIR = Path(__file__).resolve().parent
ROOT = KIT_DIR.parents[1]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))  # after the venv: the install's own product modules win

from dev.prove_ctx import SetupError, read_install  # noqa: E402
from ns_common import nvsmi, sizes  # noqa: E402  (the one size formatter and the one nvidia-smi reader)

CHANNEL = "gpu-kit"
GUARD_S = 30 * 60  # the time guard's spare: the video must end this long before the nightly run
#: The plain limits K3 holds the story to (11-04), in one place. A video that exists is not yet a story worth
#: watching: below any of these the step FAILS and says which. They are deliberately loose; the owner's own
#: questions (QUESTIONS["watch"]) stay on top of them.
STORY_LIMITS: dict[str, float] = {
    "min_chapters": 3,  # a master is told in 5 to 7; fewer than 3 is not a told story
    "words_vs_budget_min": 0.6,  # a chapter's words over its plan's word_budget (the product allows 0.7-1.1)
    "words_vs_budget_max": 1.5,
    "distinct_openings_min": 0.8,  # share of chapters that open with words no earlier chapter opened with
    "reused_shots_max": 0.3,  # share of shots that show footage the video already showed
}
OPENING_WORDS = 4  # an "opening" is a chapter's first words
NIGHT_LIMIT_S = 6 * 3600  # the task's limit (schedule_cfg.TASK_TIME_LIMIT_S): a night is read after it
NIGHT_WINDOW_S = 30 * 60  # a run row belongs to a night from this long before its run time
DRY_NIGHT_LIMIT_S = 1200  # -NightNow: the test night limit (NS_TEST_NIGHT_LIMIT_S)
POLL_S = 60.0
OUT_LIMIT = 20_000
ASK_TIMEOUT_S = 15 * 60
EVENT_IDS = (1, 42, 41, 1074, 6006, 6008)  # power and restart events only
STEPS = ("K0", "K1", "K2", "KS", "K3", "KC", "KV", "KN", "KA", "K4", "K5", "K6", "K7")
TITLES = {"K0": "start", "K1": "record this PC", "K2": "test each model and run the proofs",
          "KS": "try the stock-footage keys", "K3": "make one story video",
          "KC": "make clips from the story video and a recording", "KV": "design a voice and clone one",
          "KN": "Nightshift Code on the graphics card", "KA": "ask the Assistant one question",
          "K4": "switch Automatic runs on for two nights", "K5": "night 1", "K6": "night 2",
          "K7": "collect everything and put Automatic runs back"}  # fmt: skip
#: What each step needs before it may talk to the product (`Kit.enter`): nothing, the engine and Dashboard
#: answering, that and the graphics card free of anything the kit did not start, or (step 3, whose model test
#: stops and reloads every model) that and nobody else using Nightshift at all.
ENTRY = {"K1": "none", "K2": "alone", "KS": "dashboard", "K3": "card", "KC": "card", "KV": "card",
         "KN": "card",
         "KA": "card", "K4": "dashboard", "K5": "none", "K6": "none", "K7": "dashboard"}  # fmt: skip
ENGINE_ANSWER_S = 180  # how long the kit waits for a started engine and Dashboard to answer
ENGINE_END_S = 60  # how long the kit waits for the engine it started to end after it asked it to
NIGHT_SOON_S = 3600  # the engine's own look-ahead (`schedule_lookahead_s`): no end this close to a night
#: A clip a killed download left is the kit's own only when the cache got it this soon after the kit asked
#: (the request's own 10 minutes and 5 to spare).
CLIP_OWN_S = 15 * 60
IDLE_EXIT = "it ends by itself after 30 minutes without use"
RETRY_S = 30 * 60  # unattended: a wait that names no time is looked at again this much later
#: Unattended (`--unattended`): what a run's exit code says, a fixed set. The same word is the `state` of
#: the run's last line (`last_line`). An attended run keeps its own codes (0, 1, 2 refused, 130).
EXIT = {"done": 0, "failed": 1, "refused": 2, "waiting": 3, "locked": 4, "blocked": 5, "interrupted": 130}
UNATTENDED_HELP = """\
--unattended (GPU-KIT.cmd -Unattended): for an agent or a script, not a person. The kit reads no input
and waits for no key, does not pause before it starts, and asks none of the questions only a person can
answer (they stay open and are listed under 'For the owner'; a later run without the switch asks them).
Everything else is as in an attended run: the same steps, bounds, records and zip.

Its exit code:
    0  done: every step is done and none failed; only questions for the owner may be open
    1  failed: a step's result is FAIL (next_run_after is set when the kit still goes on later)
    2  refused: the kit did not start and changed nothing (the line says why)
    3  waiting: it stopped to wait; run it again after next_run_after (also come_back in kit-state.json)
    4  locked: another run of the kit holds the kit lock
    5  blocked: a step could not start now (its line says what has to end first); nothing was changed
  130  interrupted (Ctrl+C, the window closed)

Its last line on stdout is one JSON object: kit, step (the step it stands at, or 'done'), step_title,
state (the word of the exit code), exit_code, next_run_after (ISO time or null), open_questions (each
with group, id, question and look_at, the file to look at), zip (the zip's path or null), failed_steps
and reason."""
STOCK_QUERIES = ("lighthouse in fog", "rain on a window at night", "empty country road at dusk")
CLIP_BOUND_S = 90 * 60  # the clip job of 3 minutes of video, with its models loaded (bounded)
VOLUME_BOUND_S = 3 * 3600  # the clip job of a whole recording: transcribe, search, judge, cut several clips
#: A person's recording for step 6's volume run is put here, under `<home>\\kit` (T13, 11-05). The kit makes
#: none and fetches none: its own story video has no person, no camera and no second scene.
RECORDING_DIR = "recording"
RECORDING_SUFFIXES = frozenset({".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mpg", ".mpeg", ".ts"})
VOICE_BOUND_S = 30 * 60
VOICE_POLL_S = 5.0  # a voice takes a minute, a video hours (POLL_S)
CODE_LOAD_S = 15 * 60  # the coding model's first load
CODE_PROMPT_S = 5 * 60
FREED_WITHIN_S = (
    5.0  # F-H47 / F-E30: the engine frees the card within 5 s of the Code window's process ending
)
ASK_BOUND_S = 10 * 60
VOICE_DESCRIPTION = "A calm, warm adult narrator with a low, steady voice, speaking slowly and clearly."
VOICE_TEST_LINE = "The house at the end of the road had waited a long time for someone to come home."
CODE_PROMPT = "Reply with one short sentence: what is two plus two?"
ASSISTANT_QUESTION = "In one sentence: what does the Outbox hold?"
PLAN = (
    "What the kit does, in order. You can close this window at any time: run GPU-KIT.cmd again and it goes",
    "on from where it stopped. Nothing is sent anywhere; the only changes are the kit's own channel (active",
    "for its video and the two nights only) and Automatic runs for two nights (switched off again at the end",
    "if they were off).",
    "You can open Nightshift's Dashboard (Queue page) and watch the kit work; start nothing there until",
    "the kit has ended. Type d at the question below and the kit opens it for you.",
    "  1. Start: checks this is the GPU install (seconds)",
    "  2. Record this PC: graphics card, driver, disk, sleep settings, model files (up to 15 minutes)",
    "  3. Test each model once and run the proof scripts (10 to 40 minutes; this test stops and reloads",
    "     every model, so it runs only while nothing else uses Nightshift: start no video and no Nightshift",
    "     Code until it has ended)",
    "  4. Try each stored stock-footage key: one search and one small download (a minute)",
    "  5. Make one story video with the real models on the kit's own paused channel (about 3 hours)",
    "  6. to 9. One clip from the video (and several from a recording of yours, if you put one in the",
    "     install's folder kit\\recording: up to 3 hours more), a designed and a cloned test voice (removed",
    "     again), Nightshift Code on the graphics card, one question to the Assistant (about an hour)",
    "  10. Switch Automatic runs on for the next two nights if they are off (seconds); the kit then stops",
    "  11. and 12. The two nights run by themselves, each making one more story video on the kit's channel;",
    "     run GPU-KIT.cmd again after the second morning",
    "  13. Collect everything into one zip and put Automatic runs back (about 5 minutes)",
    "  Then a few questions only you can answer (about 15 minutes; 'later' keeps them for the next run).",
)


def _mib_text(cell: str | None) -> str:
    """nvidia-smi's ``16311 MiB`` as ``15.9 GB`` (the kit's one size formatter); any other text as it is."""
    m = re.fullmatch(r"\s*(\d+)\s*MiB\s*", cell or "")
    return sizes.size_text(int(m.group(1)) * sizes.MIB) if m else str(cell)


class Refused(Exception):
    """K0 refuses to start (exit 2): the words say what is wrong and the way out. Nothing was changed."""


class Locked(Refused):
    """Another run of the kit holds the kit lock (a refusal like any other; unattended: its own code)."""


# ---------------------------------------------------------------------------------------------- stand-ins
class Clock(Protocol):
    def now(self) -> datetime: ...
    def sleep(self, seconds: float) -> None: ...


class RealClock:
    def __init__(self, offset: timedelta = timedelta(0)) -> None:
        self.offset = offset

    def now(self) -> datetime:
        return datetime.now().astimezone() + self.offset

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class Proc(Protocol):
    pid: int

    def poll(self) -> int | None: ...
    def kill(self) -> None: ...


Answer = tuple[int | None, Any]


class Product(Protocol):
    """The install's own routes: the dashboard API, `ns`, `studio`, its Python, FFmpeg and nightly stub."""

    def api(self, method: str, path: str, body: Any = None, timeout: float = 60) -> Answer: ...
    def cli(self, program: str, args: list[str], timeout: float) -> tuple[int | None, str]: ...
    def start_studio(self, args: list[str], log: Path) -> Proc: ...
    def alive(self, pid: int, created: float | None) -> bool: ...
    def created(self, pid: int) -> float | None: ...
    def prove(self, args: list[str], timeout: float) -> tuple[int | None, str]: ...
    def start_engine(self, timeout: float) -> tuple[bool, str]: ...
    def night_now(self, limit_s: int, timeout: float) -> tuple[int | None, str]: ...
    def frame_grid(self, video: Path, out: Path, timeout: float) -> str | None: ...
    def cut(self, src: Path, out: Path, start_s: float, seconds: float, audio: bool) -> str | None: ...
    def start_code(self, launcher: Path) -> Proc: ...
    def opencode_prompt(
        self, exe: Path, prompt: str, cwd: Path, timeout: float
    ) -> tuple[int | None, str]: ...
    def kill_tree(self, pid: int, created: float | None) -> None: ...

    # What the product itself says about who uses it now (`Kit.others`); each is asked again every time.
    def engine_api(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Answer: ...
    def engine_record(self) -> dict[str, Any] | None: ...
    def live_work(self) -> list[dict[str, Any]] | None: ...
    def dashboard_in_use(self) -> bool | None: ...
    def update_running(self) -> bool: ...


class Windows(Protocol):
    """What only Windows says (read only): nvidia-smi, the disk, the power plan, the System log."""

    def nvidia_smi(self, args: list[str]) -> str | None: ...
    def physical_disk(self, drive: str) -> str | None: ...
    def powercfg(self, args: list[str]) -> str | None: ...
    def events(self, since: datetime, until: datetime) -> str | None: ...


def say_line(text: str) -> None:
    """One line of the kit, written out at once. A person's console shows a line as it is printed anyway;
    a pipe or a file (an agent's shell) would get it hours later, or never when the shell ends the kit
    first: the step the kit is at must be readable while it runs.

    A line is never lost and never an error for a character in it. A video's path holds its title with every
    character kept, and the Assistant's answer is free text: one emoji raised UnicodeEncodeError on an output
    that is a file in the PC's ANSI code page (an agent's `> log 2>&1`), inside a step that had just passed.
    `utf8_output` (first thing the program does) makes that output UTF-8; should a stream still refuse a
    character (another caller's stream), it is written escaped (`\\U0001f319`)."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        how = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(how, "backslashreplace").decode(how), flush=True)


def utf8_output() -> None:
    """The program's own output (and its errors) as UTF-8, whatever it is connected to, with a character no
    encoding takes written escaped instead of raised. A console shows it as before. A file or a pipe is then
    UTF-8 from the kit's first line to its last: read a log with `Get-Content -Encoding UTF8` (the last line,
    the JSON object of an unattended run, is ASCII only: `json.dumps` escapes everything else)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="backslashreplace")
        except (OSError, ValueError):  # a closed or detached stream: nothing to write to anyway
            continue


@dataclass
class KitEnv:
    clock: Clock | None = None
    product: Product | None = None
    windows: Windows | None = None
    ask: Callable[[str], str | None] | None = None
    say: Callable[[str], None] = say_line
    open_url: Callable[[str], None] | None = None  # a stand-in for the browser (tests); None opens a real one


def _open_in_browser(url: str) -> None:
    """The address in the PC's default browser (what a person's double click does)."""
    import webbrowser

    if not webbrowser.open(url):
        raise OSError("no browser answered")


def _run(
    argv: list[str], timeout: float, env: dict[str, str] | None = None, cwd: Path | None = None
) -> tuple[int | None, str]:
    """A program's exit code and output (its last OUT_LIMIT characters); rc None when it timed out. The
    program gets no input (the NUL device), never the kit's own: under an agent's shell that is a pipe
    nobody writes to, and a program that reads it (`opencode run` does) would wait for its whole bound."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, env=env, check=False, cwd=cwd,
                              stdin=subprocess.DEVNULL)  # fmt: skip
    except subprocess.TimeoutExpired:
        return None, f"did not finish in {timeout:.0f} s"
    except OSError as e:
        return 1, f"could not be started: {e}"
    return done.returncode, ((done.stdout or "") + (done.stderr or ""))[-OUT_LIMIT:]


def windows_program(name: str, *sub: str) -> str:
    """A Windows program by its full path (G-34): a shell with NoDefaultCurrentDirectoryInExePath=1 does not
    look in the current folder, so a bare name can be "not recognized". SystemRoot, System32, `sub`, `name`;
    the bare name only where there is no SystemRoot (not Windows)."""
    root = os.environ.get("SystemRoot") or os.environ.get("windir")
    return str(Path(root, "System32", *sub, name)) if root else name


def powershell_exe() -> str:
    """Windows PowerShell 5.1 by its full path."""
    return windows_program("powershell.exe", "WindowsPowerShell", "v1.0")


POWERSHELL = [powershell_exe(), "-NoProfile", "-NonInteractive"]


class InstallProduct:
    """The real routes of the install at `home`. The dashboard (`port`) and the engine (`engine_port`) are
    only ever asked on 127.0.0.1."""

    def __init__(self, home: Path, port: int, engine_port: int = 0) -> None:
        self.home, self.port, self.engine_port = home, port, engine_port
        self.env = {**os.environ, "NIGHTSHIFT_HOME": str(home), "NS_HOME_EXPLICIT": str(home)}

    def _exe(self, program: str) -> str:
        venv = "supervisor" if program == "ns" else "studio"
        return str(self.home / "venvs" / venv / "Scripts" / f"{program}.exe")

    def api(self, method: str, path: str, body: Any = None, timeout: float = 60) -> Answer:
        import urllib.error
        import urllib.request

        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json"})  # fmt: skip
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read(4_000_000)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(4_000_000)
        except OSError:
            return None, None
        try:
            return status, json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return status, raw.decode("utf-8", "replace")

    def cli(self, program: str, args: list[str], timeout: float) -> tuple[int | None, str]:
        return _run([self._exe(program), *args], timeout, self.env)

    def start_studio(self, args: list[str], log: Path) -> Proc:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("ab") as out:
            return subprocess.Popen([self._exe("studio"), *args], stdout=out, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=self.env, cwd=str(self.home))  # fmt: skip

    def created(self, pid: int) -> float | None:
        import psutil

        try:
            return float(psutil.Process(pid).create_time())
        except (psutil.Error, OSError):
            return None

    def alive(self, pid: int, created: float | None) -> bool:
        now = self.created(pid)
        return now is not None and (created is None or abs(now - created) < 1.0)

    def prove(self, args: list[str], timeout: float) -> tuple[int | None, str]:
        return _run([sys.executable, str(ROOT / "dev" / "prove.py"), *args], timeout, self.env)

    def start_engine(self, timeout: float) -> tuple[bool, str]:
        nsup = str(KIT_DIR / "tools" / "nsup.ps1")
        rc, text = _run([*POWERSHELL, "-ExecutionPolicy", "Bypass", "-File", nsup, "-NsHome", str(self.home)],
                        timeout, self.env)  # fmt: skip
        return rc == 0, text

    def night_now(self, limit_s: int, timeout: float) -> tuple[int | None, str]:
        stub = str(self.home / "nightshift-launch.ps1")  # the task's action, without the task
        return _run(
            [
                *POWERSHELL,
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                stub,
                "-Nightly",
                "-Studio",
                self._exe("studio"),
            ],
            timeout,
            {**self.env, "NS_TEST_NIGHT_LIMIT_S": str(limit_s)},
        )

    def frame_grid(self, video: Path, out: Path, timeout: float) -> str | None:
        from ns_common import ffmpeg

        rc, text = _run([ffmpeg.ffmpeg_exe(), "-y", "-v", "error", "-i", str(video), "-vf",
                         "fps=1/60,scale=320:-1,tile=4x4", "-frames:v", "1", str(out)], timeout)  # fmt: skip
        return None if rc == 0 and out.is_file() else (text or f"FFmpeg exit {rc}")

    def cut(self, src: Path, out: Path, start_s: float, seconds: float, audio: bool) -> str | None:
        """`seconds` of `src` from `start_s` with the install's FFmpeg: the video stream copied, or (audio)
        mono 24 kHz WAV; None, or why not."""
        from ns_common import ffmpeg

        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            exe = ffmpeg.ffmpeg_exe()
        except Exception as e:  # noqa: BLE001 - no FFmpeg: said, not a crash
            return f"FFmpeg not found ({e})"
        codec = ["-vn", "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le"] if audio else ["-c", "copy"]
        span = ["-ss", f"{start_s:.0f}", "-t", f"{seconds:.0f}"]
        rc, text = _run([exe, "-y", "-v", "error", *span, "-i", str(src),
                         *codec, str(out)], 600)  # fmt: skip
        return None if rc == 0 and out.is_file() else (text or f"FFmpeg exit {rc}")

    def start_code(self, launcher: Path) -> Proc:
        """The Nightshift Code shortcut's own command, in a console window of its own (as the shortcut opens
        it): the launcher takes the card as owner `opencode` and starts OpenCode."""
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        argv = [powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher)]
        return subprocess.Popen(argv,
                                env=self.env, cwd=str(self.home), creationflags=flags)  # fmt: skip

    def opencode_prompt(self, exe: Path, prompt: str, cwd: Path, timeout: float) -> tuple[int | None, str]:
        """One prompt through OpenCode itself (`opencode run`), with the config the launcher wrote."""
        cwd.mkdir(parents=True, exist_ok=True)
        env = {**self.env, "OPENCODE_CONFIG": str(self.home / "config" / "opencode.json")}
        return _run([str(exe), "run", prompt], timeout, env, cwd)

    def kill_tree(self, pid: int, created: float | None) -> None:
        """End the process `pid` (when it is still the one recorded) and its children: what closing its
        console window with X does to the launcher and OpenCode. By the recorded pid, never by name."""
        import psutil

        try:
            proc = psutil.Process(pid)
            if created is not None and abs(proc.create_time() - created) >= 1.0:
                return  # the pid was reused: not ours
            family = [*proc.children(recursive=True), proc]
        except (psutil.Error, OSError):
            return
        for p in family:
            with contextlib.suppress(psutil.Error, OSError):
                p.kill()
        psutil.wait_procs(family, timeout=10)

    def engine_api(self, method: str, path: str, body: Any = None, timeout: float = 30) -> Answer:
        """The engine's own loopback API (the supervisor): `GET /status` is its holder table (who holds the
        graphics card, who waits for it, who uses a service), `POST /shutdown` ends that engine."""
        return InstallProduct(self.home, self.engine_port).api(method, path, body, timeout)

    def engine_record(self) -> dict[str, Any] | None:
        """The start record of the engine that runs now: what the supervisor itself wrote when it started
        (`run/supervisor.json`: its pid and `started_at`; it removes the file when it ends) and when that
        process was created. None when there is no record, it cannot be read, or no process has that pid
        (a record an engine left behind when it died is not an engine)."""
        from ns_common.atomic import read_text_retry

        try:
            data = json.loads(read_text_retry(self.home / "run" / "supervisor.json"))
            pid, started = int(data["pid"]), str(data["started_at"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        created = self.created(pid)
        return None if created is None else {"pid": pid, "started_at": started, "created": round(created, 1)}

    def live_work(self) -> list[dict[str, Any]] | None:
        """The studio's own owner table (`ns_studio.ownership`: one record and one OS lock per run and job):
        every nightly run and every video job a live process holds now. None when it cannot be read."""
        try:
            from ns_common.paths import Paths
            from ns_studio import ownership

            paths = Paths(self.home)
            return [{"id": str(r["id"]), "kind": r.get("kind"), "channel": r.get("channel")}
                    for r in ownership.list_records(paths)
                    if ownership.liveness(paths, str(r["id"]), r) == "live"]  # fmt: skip
        except Exception:  # noqa: BLE001 - not known: the caller never reads that as "nothing runs"
            return None

    def dashboard_in_use(self) -> bool | None:
        """The engine's own question before its idle exit (`ns_supervisor.presence.dashboard_in_use`): a
        Dashboard window is open, or a page in a browser is connected. Asked up to three times over a
        second: the kit's own request, closed a moment ago, is gone by then; an open page stays connected.
        None when it cannot be asked."""
        try:
            from ns_common.paths import Paths
            from ns_supervisor import presence

            for _ in range(3):
                if not presence.dashboard_in_use(Paths(self.home), self.port):
                    return False
                time.sleep(0.4)
            return True
        except Exception:  # noqa: BLE001 - not known
            return None

    def update_running(self) -> bool:
        """An update, rollback or setup holds this home's update lock (`venvrepair.update_running`)."""
        from installer.stage2.web import venvrepair

        return bool(venvrepair.update_running(self.home))


class RealWindows:
    """The PC's own readers, read only, no elevation. Refused under pytest (tests pass canned answers)."""

    def __init__(self, home: Path) -> None:
        self.home = home

    @staticmethod
    def _guard(what: str) -> None:
        from ns_common import testguard

        testguard.refuse_real(f"this PC's {what}", "Pass a Windows stand-in: gpukit.main(env=KitEnv(...)).")

    def nvidia_smi(self, args: list[str]) -> str | None:
        self._guard("nvidia-smi")
        from ns_common.paths import Paths
        from ns_supervisor import gpu

        # the install's own source: the simulated card on a fake_gpu test install (simulated_mark says so)
        return gpu.smi_source(Paths(self.home)).query(args, 30)

    def physical_disk(self, drive: str) -> str | None:
        self._guard("disks")
        # the drive letter goes in as data (an environment variable), never into the script's text
        script = ("$n = (Get-Partition -DriveLetter $env:NS_KIT_DRIVE).DiskNumber; Get-PhysicalDisk | "
                  "Where-Object { $_.DeviceId -eq [string]$n } | "
                  "Select-Object FriendlyName, MediaType, BusType, Size | "
                  "ConvertTo-Json -Compress")  # fmt: skip
        rc, text = _run([*POWERSHELL, "-Command", script], 60, {**os.environ, "NS_KIT_DRIVE": drive[:1]})
        return text if rc == 0 else None

    def powercfg(self, args: list[str]) -> str | None:
        self._guard("power settings")
        rc, text = _run([windows_program("powercfg.exe"), *args], 30)
        return text if rc == 0 else None

    def events(self, since: datetime, until: datetime) -> str | None:
        self._guard("Windows event log")
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        a, b = since.astimezone(UTC), until.astimezone(UTC)
        span = f"@SystemTime>='{a:{fmt}}' and @SystemTime<='{b:{fmt}}'"
        ids = " or ".join(f"EventID={i}" for i in EVENT_IDS)
        rc, text = _run([windows_program("wevtutil.exe"), "qe", "System",
                         f"/q:*[System[({ids}) and TimeCreated[{span}]]]",
                         "/rd:false", "/c:200", "/f:text"], 60)  # fmt: skip
        return text if rc == 0 else None


#: What was read from an input that is not a keyboard and not yet handed out as a line (the next prompt's).
_PENDING = bytearray()


def _stdin_kind() -> str:
    """What this process's input is: "console" (a keyboard), "pipe", "file" (a file on disk or the NUL
    device: reading it never waits) or "none" (closed, or no input at all)."""
    try:
        if sys.stdin is None:
            return "none"
        fd = sys.stdin.fileno()
        if sys.platform != "win32":
            import stat

            mode = os.fstat(fd).st_mode
            piped = stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)
            return "console" if os.isatty(fd) else "pipe" if piped else "file"
        import ctypes
        import msvcrt

        kernel = ctypes.windll.kernel32
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
        kind = kernel.GetFileType(handle)  # 1 a file on disk, 2 a character device, 3 a pipe
        if kind == 2:  # the console, or NUL (which Python's isatty also calls a terminal)
            return "console" if kernel.GetConsoleMode(handle, ctypes.byref(ctypes.c_ulong())) else "file"
        return {1: "file", 3: "pipe"}.get(kind, "none")
    except (OSError, ValueError, AttributeError):
        return "none"


def _keyboard() -> tuple[Callable[[], bool], Callable[[], str]]:
    """The console's own keyboard calls: is a key waiting, and take it (echoed)."""
    import msvcrt

    return msvcrt.kbhit, msvcrt.getwche


def _pipe_waiting(fd: int) -> int | None:
    """How many bytes wait in the pipe that is this process's input (0: none yet); None when its other end
    is closed and nothing is left, or it cannot be asked (nothing will come). It never waits."""
    if sys.platform != "win32":
        import select

        return 65536 if select.select([fd], [], [], 0)[0] else 0  # (readable at its end too: read gives b"")
    import ctypes
    import msvcrt

    waiting = ctypes.c_ulong(0)
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(fd))
    ok = ctypes.windll.kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(waiting), None)
    return int(waiting.value) if ok else None


def _line_from(fd: int, timeout_s: float, piped: bool) -> str | None:
    """One WHOLE line from an input that is not a keyboard, or None: none came within `timeout_s` (a pipe
    that stays silent), or the input ended first (a line cut off by the end was never confirmed with Enter:
    it is no answer). It never waits in a read: a pipe is read only for the bytes that already wait in it,
    and a file never waits. What follows the line stays for the next prompt (`_PENDING`)."""
    end = time.monotonic() + timeout_s
    while b"\n" not in _PENDING and len(_PENDING) < 1_000_000:
        want = 65536
        if piped:
            waiting = _pipe_waiting(fd)
            if waiting is None:
                break  # its other end is closed
            if waiting == 0:
                if time.monotonic() >= end:
                    return None  # silent to the bound (what came without its Enter stays for the next prompt)
                time.sleep(0.05)
                continue
            want = min(want, waiting)
        chunk = os.read(fd, want)
        if not chunk:
            break  # the end of the input
        _PENDING.extend(chunk)
    if b"\n" not in _PENDING:
        _PENDING.clear()
        return None
    line, _, rest = bytes(_PENDING).partition(b"\n")
    _PENDING[:] = rest
    return line.decode(getattr(sys.stdin, "encoding", None) or "utf-8", "replace").strip()


def timed_input(prompt: str, timeout_s: float = ASK_TIMEOUT_S) -> str | None:
    """One answer, or None when none comes within `timeout_s`, WHATEVER this process's input is: a keyboard
    (what is typed, ended with Enter), a pipe (its next whole line; one that stays silent ends by time, one
    that closes ends at once, also in the middle of a line), a file or the NUL device (its next whole line,
    never a wait), or no input at all (None at once). No read ever waits, so every prompt ends by time."""
    print(prompt, end=" ", flush=True)
    kind = _stdin_kind()
    if kind == "console" and sys.platform == "win32":
        kbhit, getwche = _keyboard()
        end, typed = time.monotonic() + timeout_s, ""
        while time.monotonic() < end:
            if not kbhit():
                time.sleep(0.05)
                continue
            ch = getwche()
            if ch in "\r\n":
                print()
                return typed.strip()
            typed = typed[:-1] if ch == "\b" else typed + ch
    elif kind != "none":
        answer = None
        with contextlib.suppress(OSError, ValueError):
            answer = _line_from(sys.stdin.fileno(), timeout_s, piped=kind != "file")
        if answer is not None:
            print(answer, flush=True)  # (shown as a typed answer is)
            return answer
    print("(no answer: left for the next run)", flush=True)
    return None


def never_ask(prompt: str) -> str | None:
    """Unattended: nothing is read and no key is waited for. (The steps do not ask either: `Kit.k8`.)"""
    return None


# ---------------------------------------------------------------------------------------------- the scrubber
#: What `scrub_text` masks in every text file of the bundle (the bundle's README lists it too). Each word and
#: path in every form a file can hold it: as written in any letter case, with doubled backslashes or forward
#: slashes, JSON's \u escapes, URL-encoded, and the 8.3 short name; a file saved as UTF-16 or in the PC's ANSI
#: code page is read as such first (and written into the zip as UTF-8).
MASKED = (
    "the stock-footage keys and tokens stored on this PC (read from Credential Manager, the key file and "
    "answers.json when the zip is written; every occurrence of each value, in every form below), the usual "
    "key shapes, and any value named key, token, secret, password or authorization",
    "Hugging Face (hf_), GitHub and Bearer tokens anywhere",
    "the Windows user name where it stands as a name (the profile folder C:\\Users\\<name>, also as its 8.3 "
    "short name; after a path or domain separator, after USERNAME= or an owner field), never as a word of "
    "the kit's own sentences",
    "the install's home path (also as its 8.3 short name)",
    "the PC's name and the account's security id (S-1-5-21-...)",
)
_SECRET_NAMED = re.compile(
    r"""(?i)(["']?[\w-]*(?:api[_-]?key|key|token|secret|password|passwd|authorization)["']?\s*[:=]\s*)"""
    r"""("[^"\r\n]*"|'[^'\r\n]*'|[^\s,;&"'{}\[\]]+)"""
)
_SECRET_SHAPES = (
    re.compile(r"\b\d{6,10}-[0-9a-f]{32}\b"),  # Pixabay
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{56}(?![A-Za-z0-9])"),  # Pexels
    re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),  # Hugging Face
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bS-1-5-21-\d+-\d+-\d+(?:-\d+)?\b"),  # the account's security id (wevtutil's "User:")
)
#: Files copied as they are (no text in them); every other file is read as text and scrubbed.
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".mp4", ".mp3", ".wav", ".gguf", ".onnx"}


def _short_name(path: str) -> str | None:
    """The 8.3 short form Windows gives an existing path, when it differs from the path."""
    if sys.platform != "win32" or not path:
        return None
    import ctypes

    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024)
    return buf.value if 0 < n < 1024 and buf.value.lower() != path.lower() else None


def _forms(value: str) -> set[str]:
    """Every way a text can hold `value`: as written, backslashes doubled, forward slashes, JSON's escapes
    (ASCII \\u and not), URL-encoded (path characters kept or not, + for a space)."""
    from urllib.parse import quote, quote_plus

    out: set[str] = set()
    for v in {value, value.replace("\\", "/")}:
        out |= {v, v.replace("\\", "\\\\"), json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1],
                quote(v, safe=""), quote(v, safe="/:"), quote_plus(v)}  # fmt: skip
    return {f for f in out if f}


def _secret_forms(value: str) -> set[str]:
    """`_forms` of a stored secret, plus its Base64 (standard and URL-safe, with and without padding) and
    its UTF-16 text as Base64 (PowerShell's -EncodedCommand)."""
    import base64

    out = set(_forms(value))
    for raw in (value.encode("utf-8"), value.encode("utf-16-le")):
        for enc in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
            text = enc.decode("ascii")
            out |= {text, text.rstrip("=")}
    return {f for f in out if len(f) >= 6}


#: The names a secret is stored under in an answers file (setup moves the keys out and blanks them).
_SECRET_FIELD = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|_key$)")


def stored_secrets(home: Path) -> tuple[str, ...]:
    """The secrets this PC stores for the install, read now: the stock-footage keys from Credential
    Manager (never under pytest) and from `config/secrets.dpapi`, and every secret-named value of the
    answers files. Never raises; values shorter than 6 characters are not masked (they would mask words)."""
    found: set[str] = set()
    with contextlib.suppress(Exception):
        from ns_common.paths import Paths
        from ns_common.secret_file import load_secret, stored_names
        from ns_common.secrets_names import KEY_NAMES, KEYRING_SERVICE

        paths = Paths(home)
        names = set(KEY_NAMES) | set(stored_names(paths))
        for name in sorted(names):
            with contextlib.suppress(Exception):
                found.add(load_secret(paths, name) or "")
        from ns_common import testguard

        keyring: Any = None
        with contextlib.suppress(Exception):
            keyring = importlib.import_module("keyring")
        if keyring is not None and not testguard.real_keyring(keyring):  # never the real one under pytest
            for name in KEY_NAMES:
                with contextlib.suppress(Exception):
                    found.add(keyring.get_password(KEYRING_SERVICE, name) or "")

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, str(k))
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif isinstance(node, str) and _SECRET_FIELD.search(key):
            found.add(node)

    for answers in (home / "config" / "answers.json", home / "app" / "answers.json", ROOT / "answers.json"):
        with contextlib.suppress(OSError, ValueError):
            walk(json.loads(answers.read_text(encoding="utf-8-sig")))
    return tuple(sorted({v.strip() for v in found if len(v.strip()) >= 6}, key=lambda v: (-len(v), v)))


@dataclass(frozen=True)
class Masks:
    """The PC-specific words to mask: the home path, the user's name and profile folder, the PC's name, and
    the 8.3 short forms of the two paths."""

    home: str
    user: str
    profile: str
    computer: str
    short_home: str = ""
    short_profile: str = ""
    secrets: tuple[str, ...] = ()  # the stored values (`stored_secrets`), masked wherever they appear

    @classmethod
    def here(cls, home: Path) -> Masks:
        e = os.environ
        profile = e.get("USERPROFILE", "")
        return cls(str(home), e.get("USERNAME", ""), profile, e.get("COMPUTERNAME", ""),
                   _short_name(str(home)) or "", _short_name(profile) or "",
                   stored_secrets(home))  # fmt: skip

    def pairs(self) -> list[tuple[str, str, bool]]:
        """(form, replacement, whole word only), longest first."""
        out: list[tuple[str, str, bool]] = [(f, "***", False) for s in self.secrets for f in _secret_forms(s)]
        for value, word, whole in ((self.home, "<home>", False), (self.short_home, "<home>", False),
                                   (self.profile, "<profile>", False),
                                   (self.short_profile, "<profile>", False),
                                   (self.computer, "<pc>", True)):  # fmt: skip
            if len(value) >= (2 if whole else 3):
                out += [(f, word, whole) for f in _forms(value)]
        return sorted(set(out), key=lambda x: -len(x[0]))

    def user_names(self) -> list[str]:
        """The user name's forms (and its 8.3 short form's), longest first. They are masked only where a name
        stands (see `scrub_text`), never as a word of a sentence: on a PC whose user name is an ordinary word
        the kit's own text must stay readable (G-35)."""
        short_user = self.short_profile.rstrip("\\/").rsplit("\\", 1)[-1] if self.short_profile else ""
        forms = {f for v in (self.user, short_user) if len(v) >= 2 for f in _forms(v)}
        return sorted(forms, key=lambda f: -len(f))


def scrub_text(text: str, masks: Masks) -> str:
    """`text` with every item of MASKED replaced: secrets by `***`, the home by `<home>`, the profile folder
    by `<profile>`, the PC's name by `<pc>`, the user name by `<user>` (every form of `Masks.pairs`). The
    stored values go first, whatever their shape; then the shapes and the named values."""
    for value in masks.secrets:  # the values themselves, before any rule could cut one in two
        for form in sorted(_secret_forms(value), key=len, reverse=True):
            text = text.replace(form, "***")
    for rx in _SECRET_SHAPES:
        text = rx.sub("***", text)

    def hide(m: re.Match[str]) -> str:  # a quoted value keeps its quotes: the JSON stays readable
        value = m.group(2)
        return m.group(1) + (value[0] + "***" + value[0] if value[:1] in ("'", '"') else "***")

    text = _SECRET_NAMED.sub(hide, text)
    for form, word, whole in masks.pairs():
        # whole word: no letter or digit around it, or a URL escape (%2F, %5C) just before it
        rx = (rf"(?:(?<![A-Za-z0-9])|(?<=%[0-9A-Fa-f]{{2}})){re.escape(form)}(?![A-Za-z0-9])" if whole
              else re.escape(form))  # fmt: skip
        text = re.sub(rx, word.replace("\\", "\\\\"), text, flags=re.IGNORECASE)
    for form in masks.user_names():
        e = re.escape(form)
        # a name after a path or domain separator (C:\Users\<name>, PC\<name>, a file called <name>.log) ...
        after_separator = r"(?:(?<=[\\/])|(?<=%5C)|(?<=%2F))"  # (matched without regard to case)
        text = re.sub(rf"(?i){after_separator}{e}(?![A-Za-z0-9])", "<user>", text)
        # ... and after USERNAME=, "user": or an owner field
        text = re.sub(rf"(?i)(\b(?:USERNAME|USER_NAME|user|owner)\b[\"']?\s*[:=]\s*[\"']?){e}(?![A-Za-z0-9])",
                      r"\1<user>", text)
    return text


def decode_text(data: bytes) -> str:
    """A file's text whatever it was saved as: UTF-8 (with or without a BOM), UTF-16 (PowerShell 5.1's
    `Out-File` and `>`, with or without a BOM), else the PC's ANSI code page."""
    import codecs
    import locale

    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", "replace")
    if len(data) >= 4 and data.count(b"\x00") * 3 >= len(data):  # UTF-16 without a BOM
        return data.decode("utf-16-le" if data[1:2] == b"\x00" else "utf-16-be", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode(locale.getpreferredencoding(False) or "cp1252", "replace")


def scrub_bytes(name: str, data: bytes, masks: Masks) -> bytes:
    """One file's content for the zip: text read in its own encoding, scrubbed, as UTF-8; images as they
    are."""
    if Path(name).suffix.lower() in BINARY_SUFFIXES:
        return data
    return scrub_text(decode_text(data), masks).encode("utf-8")


def scrub_zip(src: Path, out: zipfile.ZipFile, prefix: str, masks: Masks) -> None:
    """Every entry of the zip `src` into `out` under `prefix`: every name scrubbed, every text entry
    scrubbed, a zip inside it entry by entry."""
    import io

    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            data = z.read(info)
            name = scrub_text(prefix + info.filename, masks)
            if info.filename.lower().endswith(".zip"):
                _scrub_nested(io.BytesIO(data), out, name[:-4] + "/", masks)
                continue
            out.writestr(name, scrub_bytes(info.filename, data, masks))


def _scrub_nested(src: Any, out: zipfile.ZipFile, prefix: str, masks: Masks) -> None:
    with zipfile.ZipFile(src) as z:
        for info in z.infolist():
            if not info.is_dir():
                data = scrub_bytes(info.filename, z.read(info), masks)
                out.writestr(scrub_text(prefix + info.filename, masks), data)


# ---------------------------------------------------------------------------------------------- the kit
@dataclass
class Result:
    result: str  # PASS | FAIL | WAIT | NOT RUN
    line: str
    done: bool = True  # the next run does not redo this step
    stop: bool = False  # the steps after it do not run now


#: `ns_supervisor.verify.MIRRORS`: a bench row that repeats a check row's figure (one target, said once)
VERIFY_MIRRORS = {"bench.tts_rtf": "tts.rate", "bench.idle_vram_mb": "vram.idle"}


def verify_failures(report: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """(targets missed, parts that did not work) of `ns verify`'s report file; None when it cannot be read.

    The product's own rule (`ns_supervisor.verify.split_failures`, card verify-limits L6), repeated here
    because the kit may run beside an install older than that function: a failed row that carries a `limit`
    is a missed target, a failed row without one is a part that did not work.
    """
    try:
        checks = json.loads(report.read_text(encoding="utf-8-sig"))["checks"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(checks, list) or not all(isinstance(c, dict) for c in checks):
        return None
    failed = [c for c in checks if c.get("passed") is not True]
    gone = {c.get("name") for c in failed}
    missed = [c for c in failed if c.get("limit") and VERIFY_MIRRORS.get(str(c.get("name"))) not in gone]
    return missed, [c for c in failed if not c.get("limit")]


#: The person's checklists ({paste}, {hand}, {folder}: full paths, filled in at run time). Asked only what the
#: kit cannot observe itself; what it can (powercfg /a, the ledger's "slept" lines, Windows' power events)
#: is recorded beside the answers.
QUESTIONS: dict[str, tuple[str, ...]] = {
    "watch": (
        "Open the kit's video (its path is above). Does the picture move with the story all the way "
        "through, with no black or frozen part?",
        "Is the narration clear and at one steady level from start to end?",
        "Do the captions show the words that are spoken, at the time they are spoken?",
    ),
    "paste": (  # dev/kit/K8_PASTE_CHECK.md: its steps, these five questions and the extra checks below
        "Paste check: follow {paste} first. Was the title accepted as pasted?",
        "Was the description accepted as pasted (nothing cut, chapters shown after saving)?",
        "Were the tags accepted as pasted (all there, counter at or under 500)?",
        "Could the altered-content answer be set as the sheet says?",
        "Could the made-for-kids answer be set as the sheet says?",
    ),
    "task_end": (  # dev/kit/night-task-end.txt a to e (night-fits-b: only this PC can show it)
        "Hand check 1, the task's end (about 20 minutes, on a TEST install, never your own Nightshift): "
        "follow steps 1 to 8 of {hand} in a PowerShell window opened in {folder}, so the files it saves land "
        "there. (a) Were cmd.exe, powershell.exe, studio.exe, its python, FFmpeg, llama-server and the voice "
        "service all gone from tree-after.txt?",
        "(b) Did the night's ledger get lines after the 10-minute limit (the night ran on)?",
        "(c) Did llama-server still hold the graphics card in gpu-after.txt?",
        "(d) Did the test install's Dashboard say the night was interrupted (or, if it ran on, show its real "
        "length)?",
        "(e) Did the next nightly run continue the job from the stage it reached?",
    ),
    "standby": (  # dev/kit/night-task-end.txt f to h; f (which sleep states) is read by the kit itself
        "Hand check 2, sleep during a night (steps g and h of {hand}, another evening): after the PC slept 5 "
        'minutes during a night, did the night\'s ledger get one "slept" line about 5 minutes long?',
    ),
    "morning": (
        "Open Nightshift's Dashboard, Queue page. Is there a note about the last night at the top?",
        "Does the note say what the night did (videos made, or why not) as the Queue shows it?",
    ),
}
#: Each group's title in its result line.
GROUP_TITLES = {"watch": "the video", "paste": "the paste into YouTube Studio",
                "task_end": "hand check 1, the task's end (night-task-end.txt a to e)",
                "standby": "hand check 2, sleep during a night (night-task-end.txt f to h)",
                "morning": "the morning note"}  # fmt: skip
PASTE_EXTRA = (
    ("field_name", "Step 7: what is the altered-content field called in Studio?"),
    ("E1", "E1: the title counter (100/100 or 101/100) and whether Save was allowed"),
    ("E2", "E2: the tag counter and whether all ten tags stayed"),
    ("E3", "E3: the description counters (Queue copy, Notepad copy)"),
    ("E4", "E4: which part of #true-crime became a link"),
)


@dataclass
class Kit:
    home: Path
    version: str
    kind: str
    dry_run: bool
    night_now: bool
    env: KitEnv
    clock: Clock
    product: Product
    windows: Windows
    ask: Callable[[str], str | None]
    ev: Path = field(init=False)
    state: dict[str, Any] = field(default_factory=dict)
    mark: str | None = None
    lock: Path | None = None
    channel_left: str | None = None  # why `pause_channel` left the kit's channel active (other work on it)
    unattended: bool = False  # run by an agent: no input is read, no question of the owner's is asked

    def __post_init__(self) -> None:
        # ONE state for every version: a newer candidate's kit goes on with the nights an older one armed
        self.ev = self.home / "kit"

    def close(self) -> None:
        """Give the kit lock back (only ours: `lock` is set once `take_lock` succeeded)."""
        if self.lock is not None:
            with contextlib.suppress(OSError):
                self.lock.unlink()
            self.lock = None

    # -------------------------------------------------------------------------------------- small helpers
    def say(self, text: str) -> None:
        self.env.say(text)

    def now(self) -> datetime:
        return self.clock.now()

    def iso(self) -> str:
        return self.now().isoformat(timespec="seconds")

    def save(self) -> None:
        from ns_common.atomic import write_text_atomic

        text = json.dumps(self.state, indent=2, default=str, ensure_ascii=False) + "\n"
        write_text_atomic(self.ev / "kit-state.json", text, keep_backup=True)

    def write_json(self, name: str, data: Any) -> Path:
        from ns_common.atomic import write_text_atomic

        return write_text_atomic(
            self.ev / name, json.dumps(data, indent=2, default=str, ensure_ascii=False) + "\n"
        )

    def label(self, step: str) -> str:
        return f"Step {STEPS.index(step) + 1} of {len(STEPS)} ({TITLES[step]})"

    @staticmethod
    def at(iso: str) -> datetime:
        return datetime.fromisoformat(iso).astimezone()

    @staticmethod
    def when(t: datetime) -> str:
        return t.strftime("%A %d %B %H:%M")

    def change(self, what: str, was: Any, will_be: Any) -> None:
        """What the kit is about to change, saved BEFORE the change: what it was and what it will be."""
        changes = self.state.setdefault("changes", {})
        first = changes.get(what) or {"was": was, "at": self.iso(), "version": self.version}
        changes[what] = {**first, "will_be": will_be, "put_back": False}
        self.save()

    def put_back(self) -> None:
        """On every way out of a run (end, Ctrl+C, the window closed, an error): the kit's channel goes back
        to paused unless its video is being made right now. Bounded and best effort: a night never plans the
        channel anyway (`cadence.KIT_CHANNEL`), and the next run of the kit puts it back too."""
        self.put_back_extras()
        ch = (self.state.get("changes") or {}).get("channel")
        collected = (self.state.get("steps", {}).get("K7") or {}).get("done")
        if self.state.get("nights_armed") and not collected:
            return  # active for the armed nights: paused by step 13, or by the night after them
        job = self.state.get("job") or {}
        busy = bool(job.get("pid")) and self.product.alive(job["pid"], job.get("pid_created"))
        if not ch or ch.get("put_back") or busy:
            return
        with contextlib.suppress(Exception):
            if self.pause_channel(start=False):
                ch["put_back"] = True
                self.save()
            elif self.channel_left:
                self.say(f"The kit's channel was left active because {self.channel_left}; the next run of "
                         "GPU-KIT.cmd pauses it.")  # fmt: skip

    def put_back_extras(self) -> None:
        """The kit's test clip in the footage cache, its test voices and the Code window it opened, removed on
        every way out (each recorded before it was made; bounded, best effort: the next run tries again).
        Each is the kit's own by its recorded id, and is left where it is, with the reason recorded, when the
        product's own records show that something else uses it now (a video used the clip, a channel's
        profile names the voice)."""
        changes = self.state.get("changes") or {}
        for what, ch in list(changes.items()):
            if ch.get("put_back"):
                continue
            with contextlib.suppress(Exception):
                if what.startswith("stock_clip_") and ch.get("clip"):
                    if self.product.api("GET", "/api/health", timeout=10)[0] == 200:
                        c = ch["clip"]
                        row = self.clip_row(str(c["source"]), str(c["clip_id"]))
                        if row is not None and row.get("uses"):  # a video used it since: its record stays
                            self.left(ch, f"the stock clip {c['source']} {c['clip_id']} in the footage cache "
                                          "(a video used it after the kit downloaded it)")  # fmt: skip
                            continue
                        st, _ = self.product.api(
                            "DELETE", f"/api/library/footage/{c['source']}/{c['clip_id']}"
                        )
                        ch["put_back"] = st in (200, 404)
                elif what.startswith("stock_clip_") and ch.get("trying"):
                    # killed during the download: the kit's clip is the ONE the cache got for the kit's own
                    # request (`own_new_clip`), never every clip that came for those words since
                    if self.product.api("GET", "/api/health", timeout=10)[0] == 200:
                        source = what.removeprefix("stock_clip_")
                        new = self.own_new_clip(str(ch["trying"]), source, set(ch.get("before") or []),
                                                ch.get("asked_at"))  # fmt: skip
                        gone = [
                            self.product.api("DELETE", f"/api/library/footage/{source}/{c}")[0] for c in new
                        ]
                        ch.update({"removed_after_kill": new, "put_back": all(s in (200, 404) for s in gone)})
                elif what.startswith("stock_clip_"):
                    ch["put_back"] = True  # nothing was asked for
                elif what.startswith("voice_") and ch.get("name"):
                    name = str(ch["name"])
                    ch["put_back"] = self.remove_voice(name)
                    if not ch["put_back"] and self.voice_users(name):
                        users = ", ".join(self.voice_users(name))
                        self.left(ch, f"the test voice {name} (the channel {users} uses it as its voice)")
                elif what == "code_window" and ch.get("pid"):
                    self.product.kill_tree(int(ch["pid"]), ch.get("created"))
                    ch["put_back"] = True
        if changes:
            self.save()

    def left(self, change: dict[str, Any], what: str) -> None:
        """Something of the kit's that is left on the PC because something else uses it now: recorded as
        settled (not tried again) and listed in step 13's line and the zip's state."""
        change.update({"put_back": True, "left": what})
        stays = self.state.setdefault("left_on_pc", [])
        if what not in stays:
            stays.append(what)

    def voice_users(self, name: str) -> list[str]:
        """The channels whose profile names `name` as its designed or cloned voice (the product's own
        reader of the profiles)."""
        from ns_common.config import list_channels, load_channel
        from ns_common.paths import Paths

        paths, out = Paths(self.home), []
        for slug in list_channels(paths):
            with contextlib.suppress(Exception):  # an unreadable profile uses no voice
                ch = load_channel(paths, slug)
                if ch.voice.mode != "preset" and ch.voice.name == name:
                    out.append(ch.display_name)
        return out

    def remove_voice(self, name: str) -> bool:
        """The kit's own test voice removed through the product's removal (G-38: moved to `removed\\voices`
        with a record; only a `gpukit-` name, and only while no channel's profile names it as its voice);
        True when it is gone from the voice library."""
        from ns_common.paths import Paths
        from ns_studio import removal

        paths = Paths(self.home)
        folder = paths.models_tts_voices / name
        if not name.startswith("gpukit-") or folder.parent != paths.models_tts_voices:
            return False
        try:
            removal.remove_voice(paths, name)
        except removal.RemovalError as e:
            if e.reason != "not_found":
                return False
        return not folder.exists()

    def marked(self, text: str) -> str:
        """The simulated card's mark in front of a measured result (H-10): never read as the GPU PC's."""
        return f"{self.mark}: {text}" if self.mark else text

    def come_back(self, when: datetime) -> datetime:
        self.state["come_back"] = when.isoformat(timespec="seconds")
        return when

    def db(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """Rows of a read-only query on the install's studio.db (none when it cannot be read)."""
        path = self.home / "data" / "studio.db"
        if not path.is_file():
            return []
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def ledger(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for f in sorted((self.home / "data" / "ledger").glob("ledger-*.jsonl")):
            with contextlib.suppress(OSError):
                for text in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    with contextlib.suppress(ValueError):
                        item = json.loads(text)
                        if isinstance(item, dict):
                            out.append(item)
        return out

    def settings(self) -> dict[str, Any] | None:
        status, body = self.product.api("GET", "/api/settings")
        return body if status == 200 and isinstance(body, dict) else None

    def engine(self) -> str | None:
        """The Dashboard answers. When it does not, Nightshift is started with the kit's nsup (after the
        product's own start gate), and the kit records what it can show it started: the supervisor's own
        start record (`run/supervisor.json`: pid and start time) of an engine that did not answer before
        the start and whose record is new since the kit asked. That record, re-read at the end of a run, is
        the ONLY thing that makes an engine the kit's to end (`leave_engine`); the ask is saved before the
        start, the record after it, so a kill in between leaves an engine the kit never claims."""
        if self.product.api("GET", "/api/health", timeout=10)[0] == 200:
            return None
        from ns_common.errors import NsError
        from ns_common.paths import Paths
        from ns_supervisor.client import start_gate

        self.refusal = None
        try:  # the product's ONE start gate: an update left unfinished, a repair waiting (NS-W210)
            start_gate(Paths(self.home))
        except NsError as e:
            self.refusal = e
            return str(e)
        was_up = self.product.engine_api("GET", "/health", timeout=10)[0] == 200
        before = self.product.engine_record()
        held = (self.state.get("engine") or {}).get("record")
        asked = time.time()  # (the PC's own clock: the supervisor's record carries it)
        self.state["engine"] = {
            "asked_at": datetime.fromtimestamp(asked, UTC).isoformat(timespec="seconds"),
            "was_up": was_up,  # the engine itself answered: only its Dashboard service is switched on
            "before": before,
            # (an engine the kit started earlier, still that one: only its Dashboard is switched on again)
            "record": held if was_up and _same_engine(before, held) else None,
            "version": self.version,
        }
        self.save()  # the ask before the start
        try:
            ok, text = self.product.start_engine(300)
        except NsError as e:  # the product's own coded reason
            return f"Nightshift's engine did not start: {e}"
        begun, answers = self.now(), False
        while ok:  # started: it answers within a bound, or that is the answer
            answers = self.product.api("GET", "/api/health", timeout=10)[0] == 200
            if answers or (self.now() - begun).total_seconds() > ENGINE_ANSWER_S:
                break
            self.clock.sleep(2)
        after = self.product.engine_record()
        if not was_up and after is not None and not _same_engine(after, before) \
                and _stamp(after.get("started_at")) >= asked - 2:  # fmt: skip
            self.state["engine"]["record"] = after  # shown by the supervisor's own record: the kit's start
            self.save()
        if answers:
            return None
        return f"Nightshift's engine did not start or did not answer ({text[-300:].strip()})"

    def open_dashboard_if_asked(self) -> None:
        """The owner answered `d` at the start (G-29): the Dashboard opens once in his browser, once its
        engine answers, so he can watch the Queue page while the kit runs. It starts nothing."""
        if not self.state.get("watch_dashboard") or self.state.get("watch_opened"):
            return
        self.state["watch_opened"] = True
        self.save()
        url = f"http://127.0.0.1:{getattr(self.product, 'port', 0)}/"
        try:
            (self.env.open_url or _open_in_browser)(url)
        except Exception as e:  # noqa: BLE001 - watching is a courtesy: it never stops a step
            self.say(f"The Dashboard could not be opened for you ({type(e).__name__}); open {url} yourself.")
            return
        self.say(f"Opened the Dashboard ({url}). Look at the Queue page; start nothing there until the kit "
                 "has ended.")

    def enter(self, step: str) -> Result | None:
        """Every step's ONE entry, before the step talks to the product: the engine and the Dashboard brought
        up (`engine`, bounded) when the step needs them, what the kit left from a killed run put back, then
        the engine asked who holds the graphics card (bounded wait for an answer) when the step takes it,
        and (step 3) who else uses Nightshift at all. None hands over to the step; a Result is the step's
        answer (nothing of the step was started)."""
        need = ENTRY.get(step, "none")
        if need == "none":
            return None
        why = self.engine()
        if why:
            return self.not_started(why)
        self.open_dashboard_if_asked()
        self.put_back_extras()  # (the kit's own Code window, test voices or stock clip of a killed run)
        if need == "dashboard" or self.own_work_running(step):
            return None
        begun = self.now()
        while self.engine_status() is None and (self.now() - begun).total_seconds() < ENGINE_ANSWER_S:
            self.clock.sleep(2)
        taken = self.card_taken()
        return self.alone() if taken is None and need == "alone" else taken

    def alone(self) -> Result | None:
        """Before step 3. Its model test (`ns verify`) stops and reloads EVERY model by the product's own
        design, whoever uses one, so it starts only while the product's own tables show nobody else at
        all (`others`). Anyone, or a table that did not answer: NOT RUN, nothing started or ended."""
        answered, who = self.others(window=False)
        if who:
            return Result("NOT RUN", f"{who[0]}: the model test stops and reloads every model, so it was "
                          "not started (nothing was started or ended). What to do: run GPU-KIT.cmd again "
                          "when that has ended (a job that only waits in the Queue: let it run, or cancel "
                          "it there first).", done=False, stop=True)  # fmt: skip
        if not answered:
            return Result("NOT RUN", "Nightshift did not say who is using it, so the model test, which "
                          "stops and reloads every model, was not started (nothing was started or ended). "
                          "What to do: run GPU-KIT.cmd again.", done=False, stop=True)  # fmt: skip
        return None

    def open_jobs(self) -> list[dict[str, Any]] | None:
        """The Dashboard's own job table: every job that runs or waits in the Queue now; None when the
        Dashboard did not answer."""
        out: list[dict[str, Any]] = []
        for status in ("running", "queued"):
            st, rows = self.product.api("GET", f"/api/jobs?status={status}&limit=200", timeout=30)
            if st != 200 or not isinstance(rows, list):
                return None
            out += [r for r in rows if isinstance(r, dict)]
        return out

    def others(self, window: bool = True) -> tuple[bool, list[str]]:
        """Who else uses Nightshift NOW, asked of the product each time and never taken from the kit's own
        state: an update in progress (its lock), the Dashboard open in a window or a browser (`window`: the
        engine's own question before its idle exit), the Dashboard's job table (running or waiting), the
        studio's owner table (a nightly run or a video job a live process holds), a nightly run due
        within the hour (`window`: Automatic runs on, the kit's clock) and, last, the engine's
        holder table (who holds the graphics card, who waits for it, who uses a service, a model loading).
        The kit's own job or window counts too: it also needs the engine. Returns (every table answered,
        who): a table that did not answer is never read as "nobody"."""
        who: list[str] = []
        answered = True
        if self.product.update_running():
            who.append("an update of Nightshift is in progress")
        if window:
            seen = self.product.dashboard_in_use()
            answered = answered and seen is not None
            if seen:
                who.append("Nightshift's Dashboard is open (its window, or a page in a browser)")
            # the engine's own rule for its idle exit (`run_due_soon`): never within the hour before a
            # nightly run, which would find an engine that is just stopping
            st, status = self.product.api("GET", "/api/status", timeout=30)
            runs_on = status.get("schedule_registered") if st == 200 and isinstance(status, dict) else None
            answered = answered and runs_on is not None
            nxt = self.run_times(self.now(), 1)[0] if runs_on else None
            if nxt is not None and (nxt - self.now()).total_seconds() <= NIGHT_SOON_S:
                who.append(f"the nightly run starts at {nxt:%H:%M}, within the hour")
        jobs = self.open_jobs()
        answered = answered and jobs is not None
        clips = {(self.state.get(key) or {}).get("job_id") for key in ("clip", "clip_volume")}
        for j in jobs or []:
            what = "the kit's own clip job" if j.get("job_id") in clips else f"the {j.get('kind')} job"
            state = "is running" if j.get("status") == "running" else "is waiting in the Queue"
            who.append(f"{what} {j.get('job_id')} {state}")
        work = self.product.live_work()
        answered = answered and work is not None
        story = (self.state.get("job") or {}).get("id")
        for w in sorted(work or [], key=lambda w: w.get("kind") != "run"):  # (a night before its jobs)
            if w.get("kind") == "run":
                who.append(f"the nightly run {w.get('id')} is working")
            else:
                what = "the kit's own video job" if w.get("id") == story else "the video job"
                who.append(f"{what} {w.get('id')} is being made")
        st, body = self.product.engine_api("GET", "/status", timeout=30)
        if st != 200 or not isinstance(body, dict):
            return False, who
        owner = body.get("gpu_owner")
        if owner and str(owner).startswith("opencode"):
            who.append("Nightshift Code is open")
        elif owner:
            who.append(f"{owner} holds the graphics card")
        who += [f"{w.get('owner')} is waiting for the graphics card"
                for w in body.get("waiting") or [] if isinstance(w, dict)]  # fmt: skip
        services = body.get("services")
        for name, svc in services.items() if isinstance(services, dict) else []:
            if name == "dashboard" or not isinstance(svc, dict):
                continue
            using = [str(o) for o in svc.get("owners") or [] if o != owner]
            if using:
                who.append(f"{', '.join(using)} is using {name}")
            if svc.get("state") == "starting":
                who.append(f"a model is loading ({name})")
        if body.get("shutting_down"):
            who.append("Nightshift is stopping already")
        return answered, list(dict.fromkeys(who))

    def leave_engine(self) -> None:
        """THE one place the kit ends Nightshift, at the end of a run, and it says in one line which
        happened. The kit ends only an engine it can SHOW it started (the start record it saved is still the
        supervisor's own record of the engine that runs now), and only while nothing else uses it
        (`others`, asked last, right before the request); then it asks that engine to shut down, and never
        sends Stop All. Everything else is left running and said so. The claim is used once: whatever
        happens here, a later run never stops this engine on the strength of this one's record."""
        eng = self.state.get("engine")
        if not isinstance(eng, dict):
            self.state.pop("engine_end", None)
            return  # this kit asked for no start: nothing of Nightshift is its own to end, nothing to say
        rec, now = eng.get("record"), self.product.engine_record()
        result, line = "left", ""
        if now is None and self.product.engine_api("GET", "/health", timeout=10)[0] == 200:
            line = ("Nightshift was left running: its start record cannot be read now, so the kit cannot "
                    f"show that it started this engine; {IDLE_EXIT}.")  # fmt: skip
        elif now is None:
            result = "not running"
            line = ("Nightshift is not running now: the engine the kit started has ended by itself."
                    if rec else "")  # fmt: skip
        elif not rec and eng.get("was_up"):
            line = ("Nightshift was left running: its engine was already running when the kit needed it. "
                    "The kit only switched its Dashboard on, which ends with that engine.")  # fmt: skip
        elif not rec:
            line = ("Nightshift was left running: its own start record does not show that the kit started "
                    f"it, so the kit does not stop it; {IDLE_EXIT}.")  # fmt: skip
        elif not _same_engine(now, rec):
            line = ("Nightshift was left running: it was started again after the kit had started it (not "
                    "by the kit), so it is not the kit's to stop.")  # fmt: skip
        else:
            answered, who = self.others()
            if who:
                more = f" (and {len(who) - 1} more)" if len(who) > 1 else ""
                line = (f"Nightshift was left running because {who[0]}{more}. The kit had started it and "
                        "does not stop it, now or on a later run.")  # fmt: skip
            elif not answered:
                line = ("Nightshift was left running because it did not say who is using it (the kit had "
                        f"started it); {IDLE_EXIT}.")  # fmt: skip
            else:
                self.product.engine_api("POST", "/shutdown", {"grace_s": 30}, timeout=180)
                begun = self.now()
                while _same_engine(self.product.engine_record(), rec) \
                        and (self.now() - begun).total_seconds() < ENGINE_END_S:  # fmt: skip
                    self.clock.sleep(2)
                if _same_engine(self.product.engine_record(), rec):
                    result = "asked to stop"
                    line = ("Nightshift was asked to stop (the kit had started it and nothing else was "
                            f"using it) and had not ended after {ENGINE_END_S} s; {IDLE_EXIT}.")  # fmt: skip
                else:
                    result = "stopped"
                    line = ("Nightshift was stopped again: the kit had started it and nothing else was "
                            "using it.")  # fmt: skip
        self.state["engine"] = None
        self.state["engine_end"] = {"result": result, "line": line, "at": self.iso()}
        self.save()
        if line:
            self.say(line)

    def not_started(self, why: str) -> Result:
        """The engine is not up: the product's OWN reason and way out when it gave a coded one (the start
        gate's refusal is NOT RUN; a coded failure of the start is FAIL with that code's message and hint);
        only an unexplained failure gets the kit's own sentence."""
        from ns_common.errors import describe_shown

        refusal = getattr(self, "refusal", None)
        codes = [refusal.code] if refusal is not None else re.findall(r"NS-[EW]\d{3}", why)
        for code in reversed(codes):
            try:
                d = describe_shown(code, self.home)
            except KeyError:
                continue
            detail = (refusal.detail if refusal is not None else why)[:400]
            line = f"{code}: {d.message} ({detail}). What to do: {d.hint} Then run GPU-KIT.cmd again."
            return Result("NOT RUN" if refusal is not None else "FAIL", line, done=False, stop=True)
        return Result("FAIL", f"{why}. What to do: run GPU-KIT.cmd again; if this line comes back, send the "
                      "zip.", done=False, stop=True)  # fmt: skip

    def own_work_running(self, step: str) -> bool:
        """The card may be held by the kit's OWN work of this step, started by an earlier run: its studio
        (step 5), its clip job (step 6). That step follows it; the card is not asked about."""
        if step == "K3":
            job = self.state.get("job") or {}
            return bool(job.get("pid")) and self.product.alive(job["pid"], job.get("pid_created"))
        if step == "KC":
            clips = [self.state.get(key) or {} for key in ("clip", "clip_volume")]
            return any((c.get("job_id") or c.get("posting")) and not c.get("verdict") for c in clips)
        return False

    def run_times(self, after: datetime, count: int) -> list[datetime]:
        """The next `count` nightly run times after `after`, at the install's run time (Settings)."""
        _status, body = self.product.api("GET", "/api/status")
        hhmm = str(body.get("schedule_time") or "03:00") if isinstance(body, dict) else "03:00"
        hh, mm = (int(x) for x in hhmm.split(":"))
        first = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        first = first if first > after else first + timedelta(days=1)
        return [first + timedelta(days=i) for i in range(count)]

    # -------------------------------------------------------------------------------------- K1 this PC
    def k1(self) -> Result:
        w, rec = self.windows, {"simulated": self.mark, "at": self.iso()}
        smi = rec["nvidia_smi"] = {
            "query_gpu": w.nvidia_smi(["--query-gpu=name,driver_version,memory.total,memory.used,memory.free",
                                       "--format=csv,noheader"]),
            "table": w.nvidia_smi([]),
            "compute_apps": w.nvidia_smi(["--query-compute-apps=pid,used_memory", "--format=csv,noheader"]),
        }  # fmt: skip
        # the driver is the query's own column (G-30); the table's banner is the fallback and has two wordings
        line = ((smi["query_gpu"] or "").strip().splitlines() or [""])[0]
        cells = [c.strip() for c in line.split(",")] if line else []
        cell = lambda i: cells[i] if len(cells) > i else None  # noqa: E731
        rec["gpu"] = {"name": cell(0), "driver": nvsmi.read_driver(smi["query_gpu"], smi["table"]),
                      "cuda": nvsmi.cuda_from_banner(smi["table"]), "vram_total": cell(2),
                      "vram_used": cell(3)}  # fmt: skip
        drive = os.path.splitdrive(str(self.home))[0] or str(self.home)[:2]
        usage = shutil.disk_usage(self.home)
        rec["disk"] = {  # binary GB, as Windows shows the drive (G-31)
            "drive": drive,
            "free_gb": sizes.gb_value(usage.free),
            "total_gb": sizes.gb_value(usage.total),
            "free": sizes.size_text(usage.free),
            "physical": w.physical_disk(drive),
        }
        rec["power"] = {"wake_timers": w.powercfg(["/q", "SCHEME_CURRENT", "SUB_SLEEP", "RTCWAKE"]),
                        "sleep_states": w.powercfg(["/a"])}  # fmt: skip
        import platform

        rec.update({"windows": platform.platform(), "cpu": [platform.processor(), os.cpu_count()]})
        with contextlib.suppress(Exception):
            import psutil

            rec["ram_gb"] = sizes.gb_value(psutil.virtual_memory().total)
        with contextlib.suppress(OSError, ValueError, AttributeError):
            runtime = (self.home / "config" / "runtime.json").read_text("utf-8-sig")
            rec["llama"] = json.loads(runtime).get("llama")
        from ns_common import devmode
        from ns_common.paths import Paths

        # `fake_gpu` typed into a real install is ignored by the product (NS-W121); the Head sees it was typed
        rec["fake_gpu_typed_on_a_real_install"] = devmode.fake_gpu_ignored(Paths(self.home))
        rec["modern_standby"] = _modern_standby(rec["power"]["sleep_states"])
        rec["schedule"] = self.product.cli("ns", ["schedule", "show"], 60)
        rec["doctor"] = self.product.cli("ns", ["doctor"], 300)
        # the kit's own record of its last full model check (no product file says when one last ran)
        last = self.state.get("models_checked_at")
        fresh = bool(last) and (self.now() - self.at(str(last))).total_seconds() < 86400
        rec["models"] = (None, f"skipped: checked at {last}, under a day ago") if fresh else \
            self.product.cli("ns", ["verify", "--downloads"], 45 * 60)  # fmt: skip
        if not fresh and rec["models"][0] == 0:
            self.state["models_checked_at"] = self.iso()
        self.write_json("machine.json", rec)
        if not rec["gpu"]["name"]:
            return Result("FAIL", "the graphics card's driver did not answer (nvidia-smi). What to do: "
                          "install the newest NVIDIA driver, restart the PC, then run GPU-KIT.cmd again.",
                          done=False, stop=True)  # fmt: skip
        # (a dry run's test install has stub models: their check is recorded, not a stop)
        if not fresh and rec["models"][0] != 0 and not self.dry_run:
            return Result("FAIL", "a model file is missing or damaged (ns verify --downloads, in "
                          "machine.json). What to do: run INSTALL.cmd again (it repairs the downloads), then "
                          "run GPU-KIT.cmd again.", done=False, stop=True)  # fmt: skip
        rows = (rec["doctor"][1] or "").splitlines()
        fails = [ln.strip() for ln in rows if ln.strip().startswith("[FAIL]")]
        mark = f"{self.mark}: " if self.mark else ""
        return Result("PASS", f"recorded this PC: {mark}{rec['gpu']['name']}, driver {rec['gpu']['driver']}, "
                      f"{_mib_text(rec['gpu']['vram_total'])} of video memory; "
                      f"{drive} has {rec['disk']['free']} free; "
                      f"ns doctor: {'; '.join(fails) or 'no FAIL row'}")  # fmt: skip

    # -------------------------------------------------------------------------------------- K2 checks
    def k2(self) -> Result:
        # (entry found nobody else using Nightshift: `ns verify` stops every model twice, whoever holds one;
        # so it must also have ended before a nightly run starts: 40 minutes and the proofs' hour)
        held = self.room(40 * 60 + 60 * 60, "the model test and the proofs")
        if held is not None:
            return held
        self.say("This step stops and reloads every model of Nightshift. Until it says PASS or FAIL, "
                 "start no video and no clip and do not open Nightshift Code: they would lose their "
                 "model.")  # fmt: skip
        asked = time.time()  # (the file's own clock: the report must be written by THIS run of ns verify)
        rc, text = self.product.cli("ns", ["verify"], 40 * 60)
        self.write_json("verify.json", {"exit": rc, "output": text})
        report = self.home / "logs" / "verify-report.json"
        fresh = report.is_file() and report.stat().st_mtime >= asked - 2
        vreport = "logs\\verify-report.json written by this run" if fresh else "no report of this run"
        if rc == 0 and not fresh:
            return Result("FAIL", "ns verify ended 0 but wrote no logs\\verify-report.json in this run. What "
                          "to do: send the zip.", done=False, stop=True)  # fmt: skip
        # Card verify-limits L7: the kit reads the rows. A part that did not work ends the kit, as before;
        # only targets missed is a FAIL the owner sees, and the kit goes on (every model answered). A report
        # it cannot read, or a non-zero exit with no failed row in it, counts as a part that did not work.
        missed: list[dict[str, Any]] = []
        if rc != 0:
            rows = verify_failures(report) if fresh else None
            if rows is None:
                ended = "did not end in its time" if rc is None else f"ended {rc}"
                return Result("FAIL", f"ns verify {ended} and its report of this run could not be read "
                              "(logs\\verify-report.json). What to do: send the zip.",
                              done=False, stop=True)  # fmt: skip
            missed, broken = rows
            if broken or not missed:
                named = ", ".join(str(r.get("name")) for r in broken) or f"none of its rows failed, exit {rc}"
                return Result("FAIL", f"a part did not work in the model test (ns verify: {named}; its "
                              "report logs\\verify-report.json is in the zip). What to do: send the zip.",
                              done=False, stop=True)  # fmt: skip
        # the proof runner starts an engine itself when none answers and would then end it by itself: the kit
        # brings Nightshift up first (under its own record), so the runner starts and ends nothing
        why = self.engine()
        if why:
            first = "every model answered but missed a target (logs\\verify-report.json); " if missed else ""
            return Result("FAIL", f"{first}{why}, so the proofs were not run. What to do: run GPU-KIT.cmd "
                          "again; if this line comes back, send the zip.", done=False, stop=True)  # fmt: skip
        args = ["--home", str(self.home), "--dept", "kit", "--lock-file", str(self.ev / "kit.lock"),
                "--tools", str(KIT_DIR / "tools"), "--runs", str(self.ev / "proofs"), "--all", "--strict",
                "--no-window"]  # fmt: skip
        prc, out = self.product.prove(args, 60 * 60)
        tail = (out or "").strip().splitlines()
        summary = next((ln for ln in reversed(tail) if " passed, " in ln), tail[-1] if tail else "no output")
        verified = f"ns verify exit 0 ({vreport})"
        if missed:  # a finding, never a pass: the step is a FAIL whatever the proofs say
            said = "; ".join(f"{r.get('name')} {r.get('value')} (limit {r.get('limit')})" for r in missed)
            n = len(missed)
            verified = (f"every model answered; ns verify missed {n} {'target' if n == 1 else 'targets'}: "
                        f"{said} ({vreport})")  # fmt: skip
        if prc == 2 and "no proofs to run" in (out or ""):
            self.write_json("proofs.json", {"exit": prc, "output": out})
            return Result("FAIL" if missed else "PASS", f"{verified}; no proof fits this install (prove.py "
                          "--all selected none)")  # fmt: skip
        # `--all` selects only the proofs of this install's kind (prove.py: a wrong kind is left out quietly),
        # so F-B13/F-B14 (install "dev") are never selected on a real install; any skip of a selected proof
        # is a FAIL here (`--strict`, exit 3), as on the release rule
        evidence = re.search(r"evidence in (.+)$", summary)
        folder = Path(evidence.group(1).strip()) if evidence else None
        self.write_json(
            "proofs.json", {"exit": prc, "output": out, "evidence": str(folder) if folder else None}
        )
        if folder is None or not folder.is_dir() or (self.ev / "proofs") not in folder.parents:
            return Result("FAIL", f"{verified}; the proof runner named no evidence folder of this run "
                          f"({summary})")  # fmt: skip
        # a failed proof is a fact for the Head: the kit goes on
        return Result("PASS" if prc == 0 and not missed else "FAIL", f"{verified}; proofs: {summary}")

    # -------------------------------------------------------------------------------------- K3 story video
    def kit_jobs(self, mine_only: bool = True) -> list[dict[str, Any]]:
        """The jobs of the kit's channel (`data/jobs/*/job.json`), oldest first. `mine_only`: only one the kit
        can have made, that is not one of the ids that existed before it started its studio (`before`)."""
        out = []
        for f in (self.home / "data" / "jobs").glob("*/job.json"):
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("channel") == CHANNEL:
                    out.append(data)
        before = set((self.state.get("job") or {}).get("before") or [])
        if mine_only:
            if "before" not in (self.state.get("job") or {}):
                return []  # the kit has not started its studio yet: no job of the channel is its own
            out = [d for d in out if d.get("job_id") not in before]
        return sorted(out, key=lambda d: str(d.get("created_at")))

    def long_rows(self, job_id: str | None) -> list[dict[str, Any]]:
        return self.db("select output_id, path, duration_s from outputs where job_id = ? and kind = 'long'",
                       (job_id or "",))  # fmt: skip

    def estimate_s(self) -> float:
        """The worst of this PC's last five full videos (the ledger), else night-fits' default (3 h)."""
        done = [float(led.get("seconds") or 0) for led in self.ledger() if led.get("kind") == "job_end"
                and led.get("plan") == "master_first" and led.get("outcome") == "done"]  # fmt: skip
        if done:
            return max(done[-5:])
        try:
            from ns_studio.nightfit import DEFAULT_JOB_S

            return float(DEFAULT_JOB_S["master_first"])
        except (ImportError, KeyError):
            return 3 * 3600.0

    def guard(self, est: float) -> Result | None:
        """H-14's time guard: the video (estimate + 30 min) must end before the next nightly run."""
        now = self.now()
        nxt = self.run_times(now, 1)[0]
        if now + timedelta(seconds=est + GUARD_S) <= nxt:
            return None
        h = f"{est / 3600:.1f}"
        back = self.come_back(nxt + timedelta(seconds=NIGHT_LIMIT_S))
        return Result("WAIT", f"not started now: the video takes about {h} h here plus 30 minutes to spare, "
                      f"and the nightly run starts at {self.when(nxt)} (in {_span(now, nxt)}). Run "
                      f"GPU-KIT.cmd again after {self.when(back)}, or earlier on a day with {h} h and 30 "
                      "minutes before the run time.", done=False, stop=True)  # fmt: skip

    def channel(self) -> str | None:
        """The kit's channel exists and is active (made from the first active channel); None, or why not."""
        status, body = self.product.api("GET", f"/api/channels/{CHANNEL}")
        if status == 200 and isinstance(body, dict):
            was = str((body.get("profile") or {}).get("status") or "active")
            self.change("channel", was, "active")  # before the change; put back by `put_back` / K3's end
            if was == "paused":
                st, _ = self.product.api("POST", f"/api/channels/{CHANNEL}/resume", {"note": "GPU kit video"})
                return None if st == 200 else f"the kit's channel could not be resumed (HTTP {st})"
            return None
        _st, cards = self.product.api("GET", "/api/channels")
        first = next((c for c in cards if isinstance(c, dict) and c.get("status") == "active"
                      and c.get("slug") != CHANNEL), None) if isinstance(cards, list) else None  # fmt: skip
        profile: dict[str, Any] = {}
        if first:
            _st, got = self.product.api("GET", f"/api/channels/{first['slug']}")
            profile = dict(got.get("profile") or {}) if isinstance(got, dict) else {}
        keep = ("language", "voice", "niche", "seed_keywords", "audience", "made_for_kids", "fiction_label",
                "long_minutes", "pools")  # fmt: skip
        body = {"niche": "short scary stories", **{k: profile[k] for k in keep if k in profile},
                "slug": CHANNEL, "display_name": "GPU kit (test video)", "status": "active",
                "format": "master_first"}  # fmt: skip
        self.change("channel", "absent", "active")
        st, answer = self.product.api("POST", "/api/channels", body)
        why = f"the kit's channel could not be made (HTTP {st}: {answer})"[:300]
        return None if st in (201, 409) else why

    def channel_work(self) -> list[str] | None:
        """Other work on the kit's channel now, from the product's own job tables: a video job a live
        process holds (the studio's owner table) and a story job of the Dashboard that runs or waits in the
        Queue (a clip job is not held by a pause). None when a table did not answer."""
        work, jobs = self.product.live_work(), self.open_jobs()
        if work is None or jobs is None:
            return None
        out = [f"the video job {w.get('id')} on it is being made" for w in work
               if w.get("kind") == "job" and w.get("channel") == CHANNEL]  # fmt: skip
        out += [f"the {j.get('kind')} job {j.get('job_id')} on it "
                + ("is running" if j.get("status") == "running" else "is waiting in the Queue")
                for j in jobs if j.get("channel") == CHANNEL and j.get("kind") != "clip"]  # fmt: skip
        return out

    def pause_channel(self, start: bool = True) -> bool:
        """The kit's channel is paused (or does not exist). False when it is not: the Dashboard could not
        make it so (`start` False: an engine that is down is not started for it), or other work on the
        channel runs or waits now, which a pause would hold or stop (`channel_left` then says which; the
        channel stays active and the next exit or run tries again)."""
        self.channel_left = None
        if start and self.engine() is not None:
            return False
        if not start and self.product.api("GET", "/api/health", timeout=10)[0] != 200:
            return False
        status, body = self.product.api("GET", f"/api/channels/{CHANNEL}")
        if status == 404:
            return True
        if status == 200 and isinstance(body, dict) and (body.get("profile") or {}).get("status") == "paused":
            return True
        busy = self.channel_work()
        if busy is None:
            return False
        if busy:
            self.channel_left = busy[0]
            return False
        note = {"note": "GPU kit: one video only"}
        st, _ = self.product.api("POST", f"/api/channels/{CHANNEL}/pause", note)
        return st == 200

    def k3(self) -> Result:
        job = self.state.setdefault("job", {})
        if job.get("outcome") in ("done", "failed"):
            return self.k3_after(job)
        if job.get("pid") and self.product.alive(job["pid"], job.get("pid_created")):
            self.say("The kit's video is still being made by the studio started last time; waiting for it.")
            res = self.k3_wait(job, None)
            if res is not None:
                return res
        if not job.get("id") and self.kit_jobs():  # made by a run closed before it wrote the id: ours
            job["id"] = self.kit_jobs()[-1]["job_id"]
            self.save()
        if job.get("id") and self.long_rows(job["id"]):  # it finished while nobody watched: not touched
            job.update({"outcome": "done", "ended": job.get("ended") or self.iso()})
            self.save()
            return self.k3_after(job)
        if self.db("select 1 from runs where mode = 'daily' and finished_at is null"):
            return Result("WAIT", "a nightly run is working now (or one was cut off and is closed by the "
                          "next start of Nightshift). Run GPU-KIT.cmd again in the afternoon.",
                          done=False, stop=True)  # fmt: skip
        est = self.estimate_s()
        why = self.engine()
        held = None if why else self.guard(est)
        if held is not None:
            return held
        why = why or self.channel()
        if why:
            return Result("FAIL", f"{why}. What to do: send the zip.", done=False, stop=True)
        found = self.kit_jobs()
        if not job.get("id") and found:  # made by a run killed before it wrote the id: that job is ours
            job["id"] = found[-1]["job_id"]
        if not job.get("id"):
            job["before"] = [j["job_id"] for j in self.kit_jobs(mine_only=False)]  # not ours, whatever comes
        args = ["run", "--resume", job["id"]] if job.get("id") else \
            ["run", "--channel", CHANNEL, "--count", "1", "--format", "master_first"]  # fmt: skip
        job.setdefault("started", self.iso())
        self.save()  # the intent first: a kill from here on finds the job through its channel
        what = f"continuing job {job['id']}" if job.get("id") else "a new job"
        self.say(f"Making the story video ({what}), about {est / 3600:.1f} h. You can use the PC; leave it "
                 "on.")  # fmt: skip
        proc = self.product.start_studio(args, self.ev / "story" / "studio-run.log")
        job.update({"pid": proc.pid, "pid_created": self.product.created(proc.pid),
                    "runs": job.get("runs", 0) + 1})  # fmt: skip
        self.save()
        return self.k3_wait(job, proc, est) or Result("FAIL", "the studio ended without a result", done=False)

    def k3_wait(self, job: dict[str, Any], proc: Proc | None, est: float | None = None) -> Result | None:
        """Wait (bounded: three estimates and an hour) for the studio. The result, or None when the studio
        of an EARLIER run ended without finishing the job (it is resumed now)."""
        bound, begun, rc = 3 * (est or self.estimate_s()) + 3600, self.now(), None
        while True:
            if not job.get("id") and self.kit_jobs():
                job["id"] = self.kit_jobs()[-1]["job_id"]
                self.save()
            if proc is not None:
                rc = proc.poll()
            elif not self.product.alive(job["pid"], job.get("pid_created")):
                rc = -1
            if rc is not None:
                break
            if (self.now() - begun).total_seconds() > bound:
                if proc is not None:
                    proc.kill()  # the kit's own child, by its handle
                job.update({"outcome": "failed", "code": "not finished in three times its estimate"})
                break
            self.clock.sleep(POLL_S)
            stages = [str(led.get("stage")) for led in self.ledger() if job.get("id")
                      and led.get("kind") == "stage" and led.get("job_id") == job.get("id")
                      and led.get("outcome") == "done"]  # fmt: skip
            self.say(f"  still making the video: {_span(begun, self.now())}; stages done: "
                     f"{', '.join(stages) or 'none yet'}")  # fmt: skip
        if not job.get("id") and self.kit_jobs():  # a studio that ended before the first look
            job["id"] = self.kit_jobs()[-1]["job_id"]
        if job.get("outcome") != "failed":
            if self.long_rows(job.get("id")) and (rc == 0 or proc is None):
                job.update({"outcome": "done", "exit": rc if proc is not None else None})
            elif proc is None:
                job["pid"] = None  # the studio of last time ended unfinished: it is resumed now
                self.save()
                return None
            else:
                log = self.ev / "story" / "studio-run.log"
                text = log.read_text(encoding="utf-8", errors="replace") if log.is_file() else ""
                codes = re.findall(r"NS-[EW]\d{3}", text)
                job.update({"outcome": "failed", "exit": rc, "code": codes[-1] if codes else f"exit {rc}"})
        job["ended"] = self.iso()
        self.save()
        return self.k3_after(job)

    def k3_after(self, job: dict[str, Any]) -> Result:
        paused = self.pause_channel()  # first, also after a kill between the job's end and the pause
        if not paused and not self.channel_left:
            return Result("FAIL", f"the kit's channel '{CHANNEL}' could not be paused. What to do: pause it "
                          "in Channels, then run GPU-KIT.cmd again.", done=False, stop=True)  # fmt: skip
        if paused and (self.state.get("changes") or {}).get("channel"):
            self.state["changes"]["channel"]["put_back"] = True
            self.save()
        channel = ("the kit's channel is paused" if paused else "the kit's channel was left active because "
                   f"{self.channel_left} (the kit pauses it on a later run)")  # fmt: skip
        story = self.ev / "story"
        story.mkdir(parents=True, exist_ok=True)
        rows = self.long_rows(job.get("id"))
        stages = [{"stage": led.get("stage"), "seconds": led.get("seconds"), "outcome": led.get("outcome"),
                   "at": led.get("at")} for led in self.ledger()
                  if job.get("id") and led.get("kind") == "stage"
                  and led.get("job_id") == job.get("id")]  # fmt: skip
        facts: dict[str, Any] = {**job, "simulated": self.mark, "stages": stages}
        took = _span(job.get("started"), job.get("ended"))
        if job.get("outcome") != "done" or not rows:
            self.write_json("story/story.json", facts)
            return Result(
                "FAIL",
                self.marked(
                    f"the video stopped ({job.get('code')}) after {took}; its log "
                    "goes into the zip. Nothing to do now: the kit goes on with the nights."
                ),
            )
        video = Path(rows[0]["path"])
        video = video if video.is_absolute() else self.home / video
        facts.update({"video": str(video), "length_s": rows[0]["duration_s"],
                      "output_id": rows[0]["output_id"],
                      **_qc(self.home / "data" / "jobs" / str(job["id"]))})  # fmt: skip
        for suffix in (".txt", ".json"):
            if video.with_suffix(suffix).is_file():
                shutil.copy2(video.with_suffix(suffix), story / ("sheet" + suffix))
        if not (story / "frames.png").is_file() and video.is_file():
            facts["grid_problem"] = self.product.frame_grid(video, story / "frames.png", 600)
        job_dir = self.home / "data" / "jobs" / str(job["id"])
        numbers = story_numbers(job_dir)
        problems = story_problems(numbers) if story_text(job_dir) else ["there is no story.json to read"]
        facts.update({"story_numbers": numbers, "story_problems": problems, "story_limits": STORY_LIMITS})
        (story / "story.txt").write_text(story_text(job_dir), encoding="utf-8")  # beside the video, to read
        self.write_json("story/story.json", facts)
        length = float(facts["length_s"] or 0)
        made = f"video made: {video} ({int(length // 60)} min {int(length % 60)} s long, made in {took})"
        if problems:
            return Result(
                "FAIL",
                self.marked(f"{made}, but the story is below the limits: {'; '.join(problems)}. The story "
                            f"text is in story/story.txt; {channel}"),
            )  # fmt: skip
        return Result("PASS", self.marked(f"{made}; {channel}"))

    # -------------------------------------------------------------------------------------- shared by 4, 6-9
    def room(self, need_s: float, what: str) -> Result | None:
        """A bounded GPU step starts only when it ends (with 30 minutes to spare) before the nightly run."""
        if self.night_now:
            return None
        now = self.now()
        nxt = self.run_times(now, 1)[0]
        if now + timedelta(seconds=need_s + GUARD_S) <= nxt:
            return None
        back = self.come_back(nxt + timedelta(seconds=NIGHT_LIMIT_S))
        return Result("WAIT", f"not started now: {what} takes up to {_secs(need_s)} plus 30 minutes to "
                      "spare, "
                      f"and the nightly run starts at {self.when(nxt)}. Run GPU-KIT.cmd again after "
                      f"{self.when(back)}.", done=False, stop=True)  # fmt: skip

    def engine_status(self) -> dict[str, Any] | None:
        """The Dashboard's engine object (`GET /api/status` -> engine: state, vram_owner, reachable); None
        when the Dashboard or the engine did not answer (never read as "nobody holds the card")."""
        st, body = self.product.api("GET", "/api/status", timeout=30)
        engine = body.get("engine") if st == 200 and isinstance(body, dict) else None
        if not isinstance(engine, dict) or engine.get("reachable") is False:
            return None
        return engine

    def card_taken(self) -> Result | None:
        """Before a step that takes the graphics card: who holds it now (the engine's own answer). Anything
        the kit did not start (Nightshift Code the owner opened, a job, the nightly run): the step is NOT RUN
        and nothing is started or ended. None: the card is free."""
        st = self.engine_status()
        if st is None:
            return Result("NOT RUN", "the engine did not say who holds the graphics card, so nothing was "
                          "started. What to do: run GPU-KIT.cmd again.", done=False, stop=True)  # fmt: skip
        owner = st.get("vram_owner")
        if not owner:
            return None
        if str(owner).startswith("opencode"):
            why = "Nightshift Code is open: close it and run the kit again"
        else:
            why = f"the graphics card is held by {owner}: run the kit again when that has finished"
        return Result("NOT RUN", f"{why} (nothing was started or ended)", done=False, stop=True)

    def vram_used(self) -> int | None:
        """The card's memory in use now, MiB (nvidia-smi through the install's source)."""
        out = self.windows.nvidia_smi(["--query-gpu=memory.used", "--format=csv,noheader,nounits"]) or ""
        m = re.search(r"\d+", out)
        return int(m.group(0)) if m else None

    def log_codes(self, codes: tuple[str, ...], since: datetime) -> list[str]:
        """The product's log lines since `since` that carry one of `codes` (warnings such as NS-W404)."""
        found: list[str] = []
        for f in sorted((self.home / "logs").glob("*.jsonl")):
            with contextlib.suppress(OSError):
                for text in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not any(c in text for c in codes):
                        continue
                    with contextlib.suppress(ValueError):
                        ln = json.loads(text)
                        if isinstance(ln, dict) and _when(ln.get("ts")) >= since:
                            code = next(c for c in codes if c in text)
                            found.append(f"{code} ({ln.get('event')})")
        return list(dict.fromkeys(found))

    def story_video(self) -> Path | None:
        """The kit's own finished story video (step 5), or None."""
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            story = json.loads((self.ev / "story" / "story.json").read_text(encoding="utf-8"))
            video = Path(story["video"])
            if story.get("outcome") == "done" and video.is_file():
                return video
        return None

    # -------------------------------------------------------------------------------------- KS stock keys
    def ks(self) -> Result:
        """One real search and one real download of one clip per provider whose key is stored, through the
        product's own route (`POST /api/library/footage/fetch`, count 1); the clip leaves the cache again.
        PASS names the clip (source, clip id) the product's answer gave for the kit's own request."""
        settings = self.settings()  # (entry brought the Dashboard up)
        if settings is None:
            return Result("FAIL", "the Dashboard did not answer GET /api/settings. What to do: run "
                          "GPU-KIT.cmd again; if this line comes back, send the zip.",
                          done=False, stop=True)  # fmt: skip
        self.put_back_extras()  # a clip a killed run downloaded leaves the cache first
        keys = settings.get("keys") or {}
        rec = self.state.setdefault("stock", {})
        lines, failed = [], False
        for name in ("pixabay", "pexels"):
            title = name.capitalize()
            if not keys.get(name):
                rec[name] = {"result": "NOT RUN", "line": f"{title}: NOT RUN (no {title} key is stored)"}
            elif (rec.get(name) or {}).get("result") != "PASS":
                rec[name] = self.try_stock(name)
            self.save()
            lines.append(rec[name]["line"])
            failed = failed or rec[name]["result"] == "FAIL"
        self.write_json("stock.json", rec)
        if not any(keys.get(n) for n in ("pixabay", "pexels")):
            return Result("NOT RUN", "no stock-footage key is stored (Settings > Stock footage keys): "
                          "nothing to try; " + "; ".join(lines))  # fmt: skip
        if failed:  # the video needs footage: it does not start on a key that does not work
            return Result("FAIL", self.marked("; ".join(lines)), done=False, stop=True)
        return Result("PASS", self.marked("; ".join(lines)))

    def clip_rows(self, query: str, source: str) -> list[dict[str, Any]]:
        """The footage cache's own rows of `source` for `query` (`GET /api/library/footage`: each with its
        clip id, when the cache got it, `fetched_at`, and how many videos used it, `uses`)."""
        from urllib.parse import quote

        st, rows = self.product.api("GET", f"/api/library/footage?q={quote(query)}&limit=200")
        if st != 200 or not isinstance(rows, list):
            return []
        return [r for r in rows if isinstance(r, dict) and r.get("source") == source]

    def cached_ids(self, query: str, source: str) -> list[str]:
        """The clip ids of `source` the footage cache holds for `query`."""
        return [str(r.get("clip_id")) for r in self.clip_rows(query, source)]

    def clip_row(self, source: str, clip_id: str) -> dict[str, Any] | None:
        """The cache's row of one clip, or None when it holds none."""
        return next((r for r in self.clip_rows(clip_id, source) if str(r.get("clip_id")) == clip_id), None)

    def own_new_clip(self, query: str, source: str, before: set[str], asked_at: Any) -> list[str]:
        """After a kill during the kit's download, before its clip id was saved: the ONE clip that is the
        kit's own. The kit asked for one clip, so it is the first row the cache got for the kit's words and
        source that it did not hold before (`before`, recorded before the request), inside the kit's own
        request time (from `asked_at`, recorded before the request, to `CLIP_OWN_S` later), and that no
        video has used. A clip that came for the same words later (a night, the Library page) is not it; a
        record without `asked_at` names none."""
        asked = _when(asked_at)
        if asked_at is None or asked == _when(None):
            return []
        lo, hi = asked - timedelta(seconds=5), asked + timedelta(seconds=CLIP_OWN_S)
        new = sorted((r for r in self.clip_rows(query, source) if str(r.get("clip_id")) not in before
                      and lo <= _when(r.get("fetched_at")) <= hi), key=lambda r: _when(r.get("fetched_at")))
        return [str(new[0].get("clip_id"))] if new and not new[0].get("uses") else []

    def try_stock(self, name: str) -> dict[str, Any]:
        title = name.capitalize()
        what = f"stock_clip_{name}"
        self.change(what, "not in the cache", "one clip, removed from the cache after the check")
        for q in STOCK_QUERIES:
            # before the request: what the cache held for it and when the kit asked (the PC's own clock, as
            # the cache's rows carry it), so a kill mid-download finds the kit's clip and no other
            self.state["changes"][what].update({"trying": q, "before": self.cached_ids(q, name),
                                                "asked_at": datetime.now(UTC).isoformat()})  # fmt: skip
            self.save()
            status, body = self.product.api("POST", "/api/library/footage/fetch",
                                            {"q": q, "orientation": "landscape", "count": 1, "source": name},
                                            timeout=600)  # fmt: skip
            if status != 200 or not isinstance(body, dict):
                self.state["changes"][what].pop("trying", None)
                return {"result": "FAIL", "line": f"{title}: {_stock_refusal(title, status, body)}",
                        "status": status, "answer": body}  # fmt: skip
            fresh = [c for c in body.get("clips") or [] if isinstance(c, dict) and c.get("new")]
            if not fresh:
                continue  # every clip found is already in the cache: another search downloads one
            c = fresh[0]
            path = Path(str(c.get("path")))
            size = path.stat().st_size if path.is_file() else None
            clip = {"source": c.get("source"), "clip_id": c.get("clip_id"), "size_bytes": size, "query": q}
            self.state["changes"][what]["clip"] = clip
            self.save()
            self.put_back_extras()  # the clip leaves the cache again
            got = sizes.size_text(size) if size else "an empty file"
            ok = bool(size) and c.get("source") == name
            line = (f"{title}: searched and downloaded one clip ({got}, {c.get('source')} "
                    f"{c.get('clip_id')}, "
                    f"{c.get('width')}x{c.get('height')})")  # fmt: skip
            if c.get("source") != name:
                line += f" from the install's {c.get('source')} source, not {title}"
            return {"result": "PASS" if ok else "FAIL", "line": line, **clip}
        self.state["changes"][what].pop("trying", None)
        return {"result": "FAIL", "line": f"{title}: {len(STOCK_QUERIES)} searches found no clip that is not "
                "already in the cache. What to do: send the zip."}  # fmt: skip

    # -------------------------------------------------------------------------------------- KC clip
    def kc(self) -> Result:
        """Create > Clips, twice. First with its input made by the kit: about 3 minutes cut from the kit's
        story video, one clip asked for. Then at volume (T13, 11-05): a person's recording that was put in
        `kit\\recording`, as many clips as its length is good for. Without a recording the line says that
        volume was not run. PASS names the clip jobs the kit posted (their ids, found again by their input
        path after a kill) and those jobs' own outputs rows, QC reports and clip report."""
        one = self.kc_story()
        if not one.done:
            return one
        many = Result("NOT RUN", "not started after that failure")
        if one.result != "FAIL":
            many = self.kc_volume()
        if not many.done:
            return many
        results = {one.result, many.result}
        word = "FAIL" if "FAIL" in results else "PASS" if "PASS" in results else "NOT RUN"
        return Result(word, f"{one.line}; VOLUME {many.result}: {many.line}")

    def kc_story(self) -> Result:
        rec = self.state.setdefault("clip", {})
        video = self.story_video()
        if video is None and not rec.get("verdict"):
            return Result("NOT RUN", "the story video was not made (step 5), so the clip has no input")
        src = self.ev / "clip" / "input-3min.mp4"

        def make() -> str | None:
            problem = None if src.is_file() or video is None else self.product.cut(video, src, 60, 180, False)
            return f"its input could not be cut from the story video ({problem[:300]})" if problem else None

        return self.kc_run(rec, "clip", src, {"max_clips": 1}, CLIP_BOUND_S, make)

    def kc_volume(self) -> Result:
        folder = self.ev / RECORDING_DIR
        found = sorted(p for p in folder.glob("*") if p.suffix.lower() in RECORDING_SUFFIXES) \
            if folder.is_dir() else []  # fmt: skip
        rec = self.state.setdefault("clip_volume", {})
        if not rec and not found:
            return Result("NOT RUN", "how many clips a long recording gives, and how fast, is not shown. Put "
                          "one recording of a person (20 minutes to 2 hours, yours to use) in "
                          f"{folder} before step 6")  # fmt: skip
        src = Path(rec.setdefault("source", str(found[0]) if found else ""))
        return self.kc_run(rec, "volume", src, {}, VOLUME_BOUND_S, lambda: None)

    def kc_run(self, rec: dict[str, Any], name: str, src: Path, options: dict[str, Any], bound: float,
               make: Callable[[], str | None]) -> Result:  # fmt: skip
        """One clip job of the kit's, from its input to its verdict, which is kept: a later run of the kit
        follows the job it posted, and does not judge it again."""
        if rec.get("verdict"):
            return Result(*rec["verdict"])
        result = self.kc_follow(rec, name, src, options, bound, make)
        if result.done and rec.get("job_id"):
            rec["verdict"] = [result.result, result.line]
            self.save()
        return result

    def kc_follow(self, rec: dict[str, Any], name: str, src: Path, options: dict[str, Any], bound: float,
                  make: Callable[[], str | None]) -> Result:  # fmt: skip
        if not rec.get("job_id") and rec.get("posting"):
            found = self.kc_find(src)  # a run killed between the POST and saving the id: that job is ours
            if found:
                rec.update({"job_id": found["job_id"], "started": rec["posting"], "found_again": True})
                self.save()
        if not rec.get("job_id"):
            held = self.room(bound, "the clip" if name == "clip" else "the clips of the recording")
            if held is not None:
                return held
            problem = make()
            if problem:
                return Result("NOT RUN", problem)
            what = "one clip job" if name == "clip" else "one clip job of the recording"
            self.change(f"{name}_job", "none", f"{what} on the kit's channel (its clips wait in the Queue)")
            rec["posting"] = self.iso()
            self.save()  # the intent first: a kill after the POST finds the job by its input path
            body = {"channel": CHANNEL, "path": str(src), "rights_confirmed": True, **options}
            status, answer = self.product.api("POST", "/api/jobs/clip", body)
            if status != 201 or not isinstance(answer, dict) or not answer.get("job_id"):
                rec.pop("posting", None)
                self.save()
                return Result("FAIL", self.marked(f"the clip job was refused (HTTP {status}: "
                                                  f"{str(answer)[:300]})"))  # fmt: skip
            rec.update({"job_id": answer["job_id"], "started": rec["posting"]})
            self.save()
        begun = self.at(rec["started"])
        job: dict[str, Any] = {}
        while True:
            st, got = self.product.api("GET", f"/api/jobs/{rec['job_id']}")
            over = (self.now() - begun).total_seconds() > bound
            if (
                st is None and not over
            ):  # the Dashboard stopped answering: brought up again, never polled dead
                why = self.engine()
                if why:
                    self.save()
                    return Result("FAIL", self.marked(f"the Dashboard stopped answering while the kit "
                                  "followed "
                                  f"clip job {rec['job_id']} ({why}); the job may still be running: run "
                                  "GPU-KIT.cmd again, it follows the same job"),
                                  done=False, stop=True)  # fmt: skip
                self.clock.sleep(POLL_S)  # (a route that keeps timing out still ends by time)
                continue
            job = got if st == 200 and isinstance(got, dict) else {}
            if job.get("status") in ("done", "failed", "cancelled"):
                break
            if over:
                # at its bound the job is cancelled through the product's own route, not left running
                cst, _ = self.product.api("POST", f"/api/jobs/{rec['job_id']}/cancel", {})
                rec.update({"cancelled_at_bound": True, "cancel_status": cst})
                break
            self.say(f"  the {name} job: {job.get('status')}, {job.get('message') or ''} "
                     f"({_span(begun, self.now())})")  # fmt: skip
            self.clock.sleep(POLL_S)
        return self.kc_judge(rec, name, job, begun, bound)

    def kc_find(self, src: Path) -> dict[str, Any] | None:
        """The kit's clip job, found by its input path (the clip jobs of the kit's channel, newest first)."""
        st, rows = self.product.api("GET", "/api/jobs?kind=clip&limit=50")
        for r in rows if st == 200 and isinstance(rows, list) else []:
            params = r.get("params") if isinstance(r, dict) else None
            if isinstance(params, dict) and params.get("channel") == CHANNEL \
                    and params.get("source_path") == str(src):  # fmt: skip
                return r
        return None

    def kc_judge(self, rec: dict[str, Any], name: str, job: dict[str, Any], begun: datetime,
                 bound: float) -> Result:  # fmt: skip
        got = job.get("result")
        result: dict[str, Any] = got if isinstance(got, dict) else {}
        sids = [str(s) for s in result.get("studio_job_ids") or [] if s]
        sql = "select output_id, path, kind, duration_s from outputs where job_id = ?"
        outs = [r for s in sids for r in self.db(sql, (s,))]
        qc: dict[str, Any] = {}
        for s in sids:
            with contextlib.suppress(OSError, ValueError):
                qc.update(
                    json.loads((self.home / "data" / "jobs" / s / "qc" / "report.json").read_text("utf-8"))
                )
        params = job.get("params") if isinstance(job.get("params"), dict) else {}
        source_id = str((params or {}).get("source_id") or "")
        imported = [r["path"] for r in self.db("select path from sources where source_id = ?", (source_id,))]
        left = [f"the clip {o['path']} (in the Queue on the kit's channel)" for o in outs] + [
            f"the imported input {p}" for p in imported]  # fmt: skip
        stays_on_pc = self.state.setdefault("left_on_pc", [])
        stays_on_pc += [x for x in left if x not in stays_on_pc]
        # since the job was queued, by the Dashboard's own clock (the logs' clock): listed, not proof
        since = _when(job.get("created_at")) if job.get("created_at") else begun
        warns = self.log_codes(("NS-W404", "NS-W401"), since)
        rec.update({"status": job.get("status"), "message": job.get("message"), "studio_job_ids": sids,
                    "outputs": outs, "qc": qc, "warnings": warns, "left_on_pc": left,
                    "ended": self.iso()})  # fmt: skip
        if name == "volume":
            rec["volume"] = self.volume_facts(sids, job)
        else:
            rec["footage"] = self.footage_facts()
        self.write_json(f"clip/{name}.json", rec)
        self.save()
        said = f"; logged since it was queued: {', '.join(warns)}" if warns else ""
        stays = f"; left on the PC: {'; '.join(left)}" if left else ""
        jid = rec.get("job_id")
        if job.get("status") not in ("done", "failed", "cancelled") or rec.get("cancelled_at_bound"):
            cst = rec.get("cancel_status")
            stopped = (f"cancel asked (HTTP {cst})" if cst == 200 else
                       f"the cancel request was not answered (HTTP {cst}): the job may still be running: "
                       "open "
                       f"Nightshift's Dashboard, Queue, and press Cancel on clip job {jid}")  # fmt: skip
            return Result(
                "FAIL",
                self.marked(
                    f"the clip job {jid} did not finish in {_secs(bound)} "
                    f"(it was {job.get('status')}: {job.get('message')}); {stopped}{said}"
                ),
            )
        if job.get("status") != "done":
            return Result("FAIL", self.marked(f"the clip job {jid} ended {job.get('status')}: "
                                              f"{job.get('message')}{said}{stays}"))  # fmt: skip
        passed = [k for k, v in qc.items() if isinstance(v, dict) and v.get("passed")]
        if not sids or not outs or not passed:
            return Result("FAIL", self.marked(f"the clip job {jid} ended done, but its own records show "
                                              f"{len(outs)} clip(s) and QC {len(passed)} of {len(qc)} passed "
                                              f"(studio job(s): {', '.join(sids) or 'none'})"
                                              f"{said}"))  # fmt: skip
        studio = ", ".join(sids)
        if name == "volume":
            facts = rec["volume"]
            whole = len(passed) == len(outs) == facts["kept"] > 1 and not facts["dropped_without_reason"]
            return Result("PASS" if whole else "FAIL",
                          self.marked(f"clip job {jid} (studio job {studio}): {_volume_line(facts)}; QC "
                                      f"{len(passed)} of {len(qc)} passed{said}{stays}"))  # fmt: skip
        said = f"; {_footage_line(rec['footage'])}{said}"
        return Result("PASS", self.marked(f"clip job {jid} (studio job {studio}) cut 3 minutes of the "
                                          f"story video into {len(outs)} clip(s), QC {len(passed)} of "
                                          f"{len(qc)} "
                                          f"passed, in {_span(begun, self.now())}{said}{stays}"))  # fmt: skip

    def volume_facts(self, sids: list[str], job: dict[str, Any]) -> dict[str, Any]:
        """What a clip job at volume did, from the product's own records: its clip report (what was kept, what
        was dropped and why), its stages' seconds and every hand-over of the graphics card (the ledger)."""
        reports = [_read_json(self.home / "data" / "jobs" / s / "clip_report.json") for s in sids]
        rows = {k: [r for rep in reports for r in rep.get(k) or []] for k in ("kept", "dropped", "unused",
                                                                              "lost_windows")}  # fmt: skip
        stages: dict[str, float] = {}
        cards: list[dict[str, Any]] = []
        for led in self.ledger():
            if led.get("job_id") not in sids:
                continue
            if led.get("kind") == "stage":
                name = str(led.get("stage"))
                stages[name] = round(stages.get(name, 0.0) + float(led.get("seconds") or 0), 1)
            elif led.get("kind") == "acquire":
                cards.append({"stage": led.get("stage"), "seconds": led.get("seconds"),
                              "outcome": led.get("outcome")})  # fmt: skip
        ended = bool(job.get("started_at") and job.get("finished_at"))
        took = (_when(job["finished_at"]) - _when(job["started_at"])).total_seconds() if ended else None
        kept = len(rows["kept"])
        return {"target": sum(int(rep.get("target") or 0) for rep in reports), "kept": kept,
                "recording_s": sum(float(rep.get("duration_s") or 0) for rep in reports),
                "dropped": len(rows["dropped"]), "unused": len(rows["unused"]),
                "dropped_without_reason": sum(1 for r in rows["dropped"] if not r.get("why")),
                "lost_windows": len(rows["lost_windows"]), "seconds": took,
                "seconds_per_clip": round(took / kept, 1) if kept and took is not None else None,
                "stages": stages, "hand_overs": cards, "reports": reports}  # fmt: skip

    def footage_facts(self) -> dict[str, Any]:
        """How varied the story video's stock footage is, from the product's own records: the shots it picked
        (`clips/shots.json`), its clips' use by other videos (`clip_usage`) and QC's black parts."""
        jid = str((self.state.get("job") or {}).get("id") or "")
        folder = self.home / "data" / "jobs" / jid
        long = _read_json(folder / "clips" / "shots.json").get("long") or {}
        shots = [(s.get("source"), str(s.get("clip_id"))) for s in long.get("shots") or []]
        used = self.db("select distinct u.source, u.clip_id, c.size_bytes, exists (select 1 from "
                       "clip_usage o where o.source = u.source and o.clip_id = u.clip_id and "
                       "o.job_id != u.job_id) as again "
                       "from clip_usage u left join clips c on c.source = u.source and c.clip_id = u.clip_id "
                       "where u.job_id = ?", (jid,))  # fmt: skip
        black = ((_read_json(folder / "qc" / "long.json").get("checks") or {}).get("black_frames") or {})
        return {"shots": len(shots), "clips": len(set(shots)), "shown_again": len(shots) - len(set(shots)),
                "also_in_other_videos": sum(1 for r in used if r["again"]),
                "bytes": sum(int(r["size_bytes"] or 0) for r in used),
                "black_parts": black.get("value")}  # fmt: skip

    # -------------------------------------------------------------------------------------- KV voices
    def kv(self) -> Result:
        """Voice design from a description and a clone from the kit's own narration, each speaking one
        sentence through the product's routes; each file non-silent by the product's own audio check and
        saying that sentence by its speech recognition; both test voices removed again."""
        held = self.room(VOICE_BOUND_S, "the two test voices")
        if held is not None:
            return held
        rec = self.state.setdefault("voices", {})
        day = self.now().strftime("%Y%m%d")
        parts = []
        for kind in ("design", "clone"):
            if (rec.get(kind) or {}).get("result") not in ("PASS", "FAIL", "NOT RUN"):
                rec[kind] = self.make_voice(kind, f"gpukit-{kind}-{day}")
                self.save()
            parts.append(f"{kind}: {rec[kind]['result']} ({rec[kind]['line']})")
        self.put_back_extras()
        self.write_json("voices/voices.json", rec)
        results = {rec[k]["result"] for k in ("design", "clone")}
        word = "FAIL" if "FAIL" in results else "PASS" if "PASS" in results else "NOT RUN"
        kept = [str(ch["left"]) for what, ch in (self.state.get("changes") or {}).items()
                if what.startswith("voice_") and ch.get("left")]  # fmt: skip
        ends = "left on the PC: " + "; ".join(kept) if kept else "both test voices removed"
        return Result(word, self.marked("; ".join(parts) + "; " + ends))

    def make_voice(self, kind: str, name: str) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "test_line": VOICE_TEST_LINE}
        if kind == "design":
            body["description"] = VOICE_DESCRIPTION
        else:
            sample = self.narration_sample()
            if sample is None:
                return {"result": "NOT RUN", "line": "no narration of the kit's video to clone from"}
            body.update({"sample_path": str(sample), "consent": True})
        users = self.voice_users(name)
        if users:  # (made by an earlier run of the kit, and a channel was given it since: not made again)
            return {"result": "NOT RUN", "line": f"the test voice {name} is in use (the channel "
                    f"{', '.join(users)} has it as its voice), so the kit did not make it again"}  # fmt: skip
        self.change(f"voice_{kind}", "absent", "a test voice of the kit, removed after its check")
        self.state["changes"][f"voice_{kind}"]["name"] = name
        self.save()  # the name first: a kill from here on still removes it
        self.remove_voice(name)  # (left by a run killed after the voice was made)
        begun = self.now()
        status, asked = self.product.api("POST", f"/api/voices/{kind}", body, timeout=120)
        if status != 200 or not isinstance(asked, dict) or not asked.get("job_id"):
            return {"result": "FAIL", "line": f"refused (HTTP {status}: {str(asked)[:240]})"}
        job = self.voice_job(str(asked["job_id"]), begun)
        took = _span(begun, self.now())
        answer = job.get("result") or {}
        if job.get("status") != "done" or not answer.get("preview_wav_path"):
            return {"result": "FAIL", "line": f"the job {asked['job_id']} ended {job.get('status')} after "
                    f"{took}: {str(job.get('message'))[:240]}"}  # fmt: skip
        wav = Path(str(answer["preview_wav_path"]))
        from ns_common.paths import Paths

        mine = Paths(self.home).models_tts_voices / name / "preview.wav"
        if answer.get("voice_id") != name or wav.resolve() != mine.resolve():
            named = answer.get("voice_id")
            return {"result": "FAIL", "line": f"the answer named another voice or file ({named}, "
                    f"{wav}), not the kit's {name}"}  # fmt: skip
        keep = self.ev / "voices" / f"{kind}-preview.wav"
        with contextlib.suppress(OSError):
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(wav, keep)
        audible, measured = _audible(wav)
        if not audible:
            return {"result": "FAIL", "line": f"{name} is silent or unreadable: {measured}, made in {took}",
                    "measured": measured}  # fmt: skip
        # loud is not enough: a voice that babbles is loud too (11-06)
        rc, out = self.product.cli("studio", ["voice", "heard", str(wav), "--text", VOICE_TEST_LINE], 900)
        heard = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), "no answer")[:300]
        what = "spoke the sentence" if rc == 0 else "did not say the sentence"
        return {"result": "PASS" if rc == 0 else "FAIL", "measured": measured, "heard": heard,
                "line": f"{name} {what}: {measured}, made in {took}; {heard}"}  # fmt: skip

    def voice_job(self, job_id: str, begun: datetime) -> dict[str, Any]:
        """The Dashboard's job that makes a voice, followed to its end; cancelled at the kit's bound and when
        the kit is stopped, so it never makes the voice after the kit removed it."""
        job: dict[str, Any] = {}
        ended, told = False, ""
        try:
            while (self.now() - begun).total_seconds() <= VOICE_BOUND_S:
                st, got = self.product.api("GET", f"/api/jobs/{job_id}")
                job = got if st == 200 and isinstance(got, dict) else {}
                ended = job.get("status") in ("done", "failed", "cancelled")
                if ended:
                    return job
                now = f"{job.get('status') or 'no answer'}, {job.get('message') or ''}"
                if now != told:
                    told = now
                    self.say(f"  the voice job: {now} ({_span(begun, self.now())})")
                self.clock.sleep(VOICE_POLL_S)
        finally:
            if not ended:
                self.product.api("POST", f"/api/jobs/{job_id}/cancel", {})
        return job

    def narration_sample(self) -> Path | None:
        """A few seconds of the kit's own narration: a narration file of its job (4 to 30 s), else 12 s of the
        story video's sound."""
        out = self.ev / "voices" / "sample.wav"
        if out.is_file():
            return out
        job = str((self.state.get("job") or {}).get("id") or "")
        for wav in sorted((self.home / "data" / "jobs" / job / "audio").glob("*.wav")) if job else []:
            with contextlib.suppress(Exception):
                from ns_tts.audio import read_wav

                x, sr = read_wav(wav)
                if 4.0 <= len(x) / max(1, sr) <= 30.0:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(wav, out)
                    return out
        video = self.story_video()
        if video is not None and self.product.cut(video, out, 30, 12, True) is None:
            return out
        return None

    # -------------------------------------------------------------------------------------- KN Code
    def kn(self) -> Result:
        """Nightshift Code by its real route (the shortcut's launcher, in its own window), the model loaded,
        one prompt through OpenCode, the window closed as with X (its processes ended), and the card freed in
        the product's stated time (F-H47: the engine frees it within 5 s of the window's process ending)."""
        exe = self.home / "bin" / "opencode" / "opencode.exe"
        launcher = ROOT / "launchers" / "nightshift-code.ps1"
        if not exe.is_file():
            return Result("NOT RUN", "Nightshift Code is not installed on this PC (no "
                          "bin\\opencode\\opencode.exe: "
                          "setup's Nightshift Code choice was off)")  # fmt: skip
        if not launcher.is_file():
            return Result("NOT RUN", f"the Nightshift Code launcher is missing ({launcher})")
        idle = _idle_unload_s(self.home)
        held = self.room(CODE_LOAD_S + CODE_PROMPT_S + idle + 120, "the Nightshift Code check")
        if held is not None:
            return held
        # (entry closed a window a killed run left and found the card free: the owner's Code is not touched)
        rec: dict[str, Any] = {"vram_before": self.vram_used(), "started": self.iso()}
        self.state["code"] = rec
        self.change("code_window", "closed", "opened by the kit and closed again")
        self.say("Opening Nightshift Code in a window of its own for this check. The kit closes that "
                 "window again by itself (on its next run too, if this one is stopped): do not work in "
                 "it.")  # fmt: skip
        proc = self.product.start_code(launcher)
        ch = self.state["changes"]["code_window"]
        ch.update({"pid": proc.pid, "created": self.product.created(proc.pid)})
        self.save()  # the pid first: a kill from here on still closes the window
        begun, loaded = self.now(), None
        while (self.now() - begun).total_seconds() < CODE_LOAD_S:
            st = self.engine_status() or {}
            if st.get("vram_owner") == "opencode" and st.get("state") in ("ready", "working"):
                loaded = self.now()
                break
            if proc.poll() is not None:
                break
            self.clock.sleep(5)
        if loaded is None:
            rc = proc.poll()
            self.put_back_extras()
            rec["outcome"] = "not loaded"
            self.write_json("code/code.json", rec)
            gone = (
                f"the launcher ended (exit {rc}): its window said why" if rc is not None else "still loading"
            )
            return Result(
                "FAIL", self.marked(f"the coding model did not load in {_secs(CODE_LOAD_S)} ({gone})")
            )
        rec.update({"load_s": round((loaded - begun).total_seconds()), "vram_loaded": self.vram_used()})
        rc, text = self.product.opencode_prompt(exe, CODE_PROMPT, self.ev / "code", CODE_PROMPT_S)
        rec["prompt"] = {"exit": rc, "answer": (text or "")[-2000:]}
        closed = self.now()
        self.product.kill_tree(proc.pid, ch.get("created"))  # the window closed with X
        ch["put_back"] = True
        self.save()
        freed = None
        while (self.now() - closed).total_seconds() <= FREED_WITHIN_S + 10:
            st = self.engine_status()  # an engine that does not answer is never read as "freed"
            if st is not None and not st.get("vram_owner"):
                freed = round((self.now() - closed).total_seconds(), 1)
                break
            self.clock.sleep(1)
        released, before = None, rec["vram_before"]
        while (self.now() - closed).total_seconds() <= idle + 120:
            used = self.vram_used()
            if before is not None and used is not None and used <= before + 500:
                released = round((self.now() - closed).total_seconds())
                rec["vram_after"] = used
                break
            self.clock.sleep(10)
        rec.update({"freed_s": freed, "memory_released_s": released, "idle_unload_s": idle})
        self.write_json("code/code.json", rec)
        answered = rc == 0 and bool((text or "").strip())
        asked = "answered" if answered else f"not answered (exit {rc})"
        held = f"freed in {freed} s" if freed is not None else "still held"
        memory = (f"back to {rec.get('vram_after')} MiB in {_secs(released)}" if released is not None
                  else "not released")  # fmt: skip
        line = (
            f"the model loaded in {_secs(rec['load_s'])}; the prompt was {asked}; after the window closed "
            f"the card was {held} (stated: within {FREED_WITHIN_S:.0f} s) and its memory {memory} (idle "
            f"unload {_secs(idle)}; {before} MiB before)"
        )
        ok = answered and freed is not None and freed <= FREED_WITHIN_S and released is not None
        return Result("PASS" if ok else "FAIL", self.marked(line))

    # -------------------------------------------------------------------------------------- KA Assistant
    def ka(self) -> Result:
        """One question that needs no confirmation, to the Assistant on the install's own model; the answer
        must not be empty."""
        begun = self.now()
        status, body = self.product.api("POST", "/api/assistant/chat", {"message": ASSISTANT_QUESTION},
                                        timeout=ASK_BOUND_S)  # fmt: skip
        frames = _sse_frames(body if isinstance(body, str) else "")
        kinds = [f.get("kind") for f in frames]
        text = next((str((f.get("payload") or {}).get("text") or "") for f in reversed(frames)
                     if f.get("kind") == "message"
                     and not (f.get("payload") or {}).get("partial")), "")  # fmt: skip
        self.write_json("assistant.json", {"question": ASSISTANT_QUESTION, "status": status, "events": kinds,
                                           "answer": text, "frames": frames[-20:]})  # fmt: skip
        took = _span(begun, self.now())
        cid = next((str((f.get("payload") or {}).get("conversation_id")) for f in frames
                    if f.get("kind") == "conversation"), None)  # fmt: skip
        error = next((f.get("payload") or {} for f in frames if f.get("kind") in ("error", "busy")), None)
        if status != 200:
            return Result("FAIL", self.marked(f"the Assistant did not answer (HTTP {status})"))
        if "confirm" in kinds:
            return Result(
                "FAIL", self.marked("the Assistant asked for a confirmation for a question that needs none")
            )
        if error is not None:
            code = error.get("code") or "busy"
            return Result("FAIL", self.marked(f"the Assistant answered with an error ({code}: "
                                              f"{error.get('message')})"))  # fmt: skip
        if not text.strip():
            return Result("FAIL", self.marked(f"the Assistant's answer was empty (after {took})"))
        if not cid or "done" not in kinds:
            return Result("FAIL", self.marked("the answer did not come as one finished conversation of the "
                                              "kit's "
                                              "question (no conversation id or no done frame)"))  # fmt: skip
        short = " ".join(text.split())[:160]
        return Result("PASS", self.marked(f'conversation {cid} answered in {took}: "{short}"'))

    # -------------------------------------------------------------------------------------- K4 arm
    def nights_record(self) -> Any:
        """THE reader of the kit's nights record (`ns_supervisor.kitnights.read`): none, valid, expired or
        unreadable; it never raises."""
        from ns_common.paths import Paths
        from ns_supervisor import kitnights

        return kitnights.read(Paths(self.home), self.now())

    def kit_video_s(self) -> float:
        """How long the kit's own video took here (its stage times, measured in step 5), else the estimate."""
        with contextlib.suppress(OSError, ValueError, TypeError):
            story = json.loads((self.ev / "story" / "story.json").read_text(encoding="utf-8"))
            total = sum(
                float(s.get("seconds") or 0) for s in story.get("stages") or [] if s.get("outcome") == "done"
            )
            if total > 0:
                return total
        return self.estimate_s()

    def owner_due(self, run_at: datetime) -> str:
        """What the owner's channels have due at `run_at`, read only (the planner the night itself uses)."""
        try:
            from ns_common.db import Db
            from ns_common.paths import Paths
            from ns_studio.channels import cadence

            home = Paths(self.home)
            due = [d for d in cadence.plan_daily(home, Db(home.db_path), run_at.astimezone(UTC))
                   if d.channel.slug != CHANNEL]  # fmt: skip
        except Exception as e:  # noqa: BLE001 - said, not a stop
            return f"(could not be read: {e})"
        return ", ".join(f"{d.channel.display_name} ({d.count} x {d.fmt})" for d in due) or "nothing due"

    def k4(self) -> Result:
        settings = self.settings()
        if settings is None:
            why = self.engine()
            settings = self.settings()
            if settings is None:
                return Result("FAIL", f"the Dashboard did not answer ({why}). What to do: send the zip.",
                              done=False, stop=True)  # fmt: skip
        from ns_common.paths import Paths
        from ns_supervisor import kitnights

        paths, record = Paths(self.home), self.nights_record()
        if record.kind == "unreadable" and not self.state.get("nights_armed"):
            return Result("FAIL", f"the record of the kit's nights cannot be used ({record.reason}). What to "
                          "do: "
                          "send the zip; nothing was switched on.", done=False, stop=True)  # fmt: skip
        if self.state.get("automatic_runs_before") is None:
            # the ORIGINAL value: an older kit's record (a newer candidate installed since) wins over now
            before = record.record.get("automatic_runs_before") if record.armed else None
            now_on = bool(settings.get("schedule_registered"))
            self.state["automatic_runs_before"] = now_on if before is None else bool(before)
            self.save()  # FIRST: whatever happens next, the next run knows what to put back
        armed = self.at(self.state["armed_at"]) if self.state.get("armed_at") else self.now()
        if not self.state.get("nights"):
            if (
                self.night_now
            ):  # the nights run one after the other from now (night 2's window is set at its start)
                end = armed + timedelta(seconds=DRY_NIGHT_LIMIT_S + 900)
                spans = [(armed, armed, end), (end, end, end + timedelta(seconds=DRY_NIGHT_LIMIT_S + 900))]
            else:
                half = timedelta(seconds=NIGHT_WINDOW_S)
                spans = [(t, t - half, t + timedelta(days=1) - half)
                         for t in self.run_times(armed, 2)]  # fmt: skip
            video_s = self.kit_video_s()
            self.state.update({"armed_at": armed.isoformat(timespec="seconds"), "kit_video_s": round(video_s),
                               "nights": [{"run_at": r.isoformat(timespec="seconds"),
                                           "from": lo.isoformat(timespec="seconds"),
                                           "to": hi.isoformat(timespec="seconds"),
                                           "makes": kitnights.KIT_NIGHT_MAKES, "owner_due": self.owner_due(r)}
                                          for r, lo, hi in spans]})  # fmt: skip
            self.save()
        nights = self.state["nights"]
        self.say(f"Each of the next two nights ({self.when(self.at(nights[0]['run_at']))} and "
                 f"{self.when(self.at(nights[1]['run_at']))}) makes {kitnights.KIT_NIGHT_MAKES}, about "
                 f"{_secs(self.state['kit_video_s'])} (as long as the kit's own video took here), besides "
                 f"what your channels have due: night 1: {nights[0]['owner_due']}; night 2: "
                 f"{nights[1]['owner_due']}.")  # fmt: skip
        if not record.armed:  # what the product honours if the kit never returns, written before any change
            self.change("nights_record", "absent", "written")
            kitnights.write(paths, {"armed_at": self.state["armed_at"], "until": nights[1]["to"],
                                    "automatic_runs_before": self.state["automatic_runs_before"],
                                    "run_time": str(settings.get("schedule_time") or "03:00"),
                                    "by": f"GPU kit {self.version}", "kit_video_s": self.state["kit_video_s"],
                                    "nights": [{"n": n, "from": x["from"], "to": x["to"], "makes": x["makes"]}
                                               for n, x in enumerate(nights, 1)]})  # fmt: skip
        status, body = self.product.api("GET", f"/api/channels/{CHANNEL}")
        was = str(((body or {}).get("profile") or {}).get("status")) if isinstance(body, dict) else "absent"
        if status == 200 and was == "paused":  # the nights make its video: active until step 13 or night 3
            self.change("channel_for_nights", "paused", "active")
            st, _ = self.product.api("POST", f"/api/channels/{CHANNEL}/resume", {"note": "GPU kit nights"})
            if st != 200:
                return Result("FAIL", f"the kit's channel could not be switched on for the nights (HTTP "
                              f"{st}). "
                              "What to do: send the zip.", done=False, stop=True)  # fmt: skip
        self.state["nights_armed"] = True
        self.save()
        if self.night_now:
            self.state["automatic_note"] = "not changed: -NightNow runs each night itself, through the stub"
        elif not self.state["automatic_runs_before"]:
            if not settings.get("schedule_registered"):  # (on already: a run killed after its PUT)
                self.change("automatic_runs", False, True)
                self.say("Switching Automatic runs on for two nights (they are off now). The kit switches "
                         "them off again when you run it after the nights; if you do not, the next night "
                         "after them does.")  # fmt: skip
                body_in = {"automatic_runs": True, "by": kitnights.BY_KIT}
                status, body = self.product.api("PUT", "/api/settings", body_in)
                if status != 200 or not isinstance(body, dict) or not body.get("schedule_registered"):
                    note = (body.get("schedule_result") or {}).get("note") if isinstance(body, dict) else body
                    return Result("FAIL", f"Automatic runs could not be switched on ({note}). What to do: "
                                  "switch them on in Settings, then run GPU-KIT.cmd again.",
                                  done=False, stop=True)  # fmt: skip
            self.state["turned_on"] = True
            self.save()
        if self.night_now:
            return Result("PASS", "dry run: the two nights run now, one after the other, through the stub; "
                          "each "
                          f"makes {kitnights.KIT_NIGHT_MAKES}")  # fmt: skip
        back = self.come_back(self.at(nights[1]["run_at"]) + timedelta(seconds=NIGHT_LIMIT_S))
        self.save()
        first, second = self.when(self.at(nights[0]["run_at"])), self.when(self.at(nights[1]["run_at"]))
        return Result("PASS", f"Automatic runs are on for the next two nights ({first} and {second}); each "
                      f"makes {kitnights.KIT_NIGHT_MAKES}. "
                      "Leave the PC on or asleep (not shut down) and plugged in. Run GPU-KIT.cmd again after "
                      f"{self.when(back)}.", stop=True)  # fmt: skip

    # -------------------------------------------------------------------------------------- K5, K6 nights
    def night_rows(self, lo: datetime, hi: datetime) -> list[dict[str, Any]]:
        """The `runs` rows of mode daily inside a night's window (a late start counts)."""
        return [
            r
            for r in self.db(
                "select run_id, started_at, finished_at, summary_json from runs where "
                "mode = 'daily' order by started_at"
            )  # fmt: skip
            if lo <= self.at(r["started_at"]) < hi
        ]

    def dry_night_window(self, i: int) -> None:
        """-NightNow: night `i` starts now; the record and the state say so (the kit's own record)."""
        from ns_common.paths import Paths
        from ns_supervisor import kitnights

        now = self.now()
        nights = self.state["nights"]
        if i == 1:
            nights[0]["to"] = now.isoformat(timespec="seconds")
        nights[i].update(
            {
                "run_at": now.isoformat(timespec="seconds"),
                "from": now.isoformat(timespec="seconds"),
                "to": (now + timedelta(seconds=DRY_NIGHT_LIMIT_S + 900)).isoformat(timespec="seconds"),
            }
        )
        record = self.nights_record()
        if record.armed:
            kitnights.write(
                Paths(self.home),
                {
                    **record.record,
                    "until": nights[1]["to"],
                    "nights": [
                        {"n": n, "from": x["from"], "to": x["to"], "makes": x["makes"]}
                        for n, x in enumerate(nights, 1)
                    ],
                },
            )
        self.save()

    def night_at_work(self) -> str | None:
        """A nightly run that is working NOW, in words, or None. Asked of the product: a `runs` row of a
        nightly that is not closed AND the studio's own owner table says a live process holds a run (a row
        a killed night left open has no live owner: the next start of Nightshift closes it). The steps that
        judge the nights, switch Automatic runs off or pause the kit's channel wait for it."""
        open_rows = self.db("select run_id from runs where mode = 'daily' and finished_at is null")
        if not open_rows:
            return None
        work = self.product.live_work()
        if work is None:
            return "a nightly run was started and Nightshift did not say whether it is still working"
        run = next((w for w in work if w.get("kind") == "run"), None)
        return f"the nightly run {run.get('id')} is working now" if run else None

    def night(self, i: int) -> Result:
        night = self.state["nights"][i]
        if self.night_now and not night.get("ran_now"):  # a dry-run night: it starts now, through the stub
            self.dry_night_window(i)
            self.say(f"Dry run: night {i + 1} starts now (limit {DRY_NIGHT_LIMIT_S // 60} min).")
            night["ran_now"] = self.iso()
            self.save()
            rc, text = self.product.night_now(DRY_NIGHT_LIMIT_S, DRY_NIGHT_LIMIT_S + 900)
            night["stub"] = {"exit": rc, "output": text[-2000:]}
        run_at, lo, hi = self.at(night["run_at"]), self.at(night["from"]), self.at(night["to"])
        rows = self.night_rows(lo, hi)
        late = self.night_now or self.now() >= run_at + timedelta(seconds=NIGHT_LIMIT_S)
        working = self.night_at_work() if any(not r["finished_at"] for r in rows) else None
        if working:  # (a night Windows started late is still a night at work: never judged "never closed")
            return Result("WAIT", f"Night {i + 1}: {working}. Run GPU-KIT.cmd again when it has ended.",
                          done=False, stop=True)  # fmt: skip
        if not late and (not rows or not rows[0]["finished_at"]):
            back = self.come_back(run_at + timedelta(seconds=NIGHT_LIMIT_S))
            self.save()
            return Result("WAIT", f"Night {i + 1}: not yet (come back after {self.when(back)})",
                          done=False, stop=True)  # fmt: skip
        kit_rows = [r for r in rows if _kit_entries(_loads(r.get("summary_json")))]
        if (
            len(kit_rows) > 1
        ):  # two runs in one night each worked on the kit's channel: not one night's record
            night.update(
                {"status": "ambiguous", "run_ids": [r["run_id"] for r in kit_rows], "verdict": "FAIL"}
            )
            self.save()
            return Result("FAIL", self.marked(f"Night {i + 1}: {len(kit_rows)} runs of this night worked "
                                              "on the "
                                              f"kit's channel ({', '.join(r['run_id'] for r in kit_rows)}): "
                                              "no one record of the night"))  # fmt: skip
        if not rows:
            task = self.product.cli("ns", ["schedule", "show"], 60)
            night.update({"status": "did not run", "schedule": task, "verdict": "FAIL"})
            self.save()
            return Result("FAIL", self.marked(f"Night {i + 1}: did not run, so it made nothing (Windows' "
                                              "answer "
                                              "for the task is in the zip)"))  # fmt: skip
        word, line = self.judge_night(i, (kit_rows or rows)[0])
        night["verdict"] = word
        self.save()
        return Result(word, self.marked(f"Night {i + 1}: {line}"))

    def judge_night(self, i: int, row: dict[str, Any]) -> tuple[str, str]:
        """The night's ONE record is its run row (`runs`, its `run_id`) and that run's own summary. PASS only
        when the summary lists the kit's job as made tonight AND the ledger has that job's `job_end` with
        outcome done under this `run_id`, inside a known limit; or when the summary's own `out_of_time`
        entry for the kit's channel says the night's time rule did not begin or finish it (the finding).
        Everything else (no limit known, a failure, nothing for the kit) is a FAIL with the reason."""
        night = self.state["nights"][i]
        summary = _loads(row.get("summary_json"))
        summary = summary if isinstance(summary, dict) else {}
        timing = summary.get("timing") or {}
        used, limit = timing.get("used_s"), timing.get("limit_s")
        mine = _kit_entries(summary)
        made = [e for e in mine.get("jobs", []) if e.get("job_id")]
        jid = str(made[0]["job_id"]) if made else None
        ends = [led for led in self.ledger() if jid and led.get("kind") == "job_end"
                and led.get("job_id") == jid and led.get("run_id") == row["run_id"]]  # fmt: skip
        owners = len([j for j in summary.get("jobs") or [] if j.get("channel") != CHANNEL])
        night.update({"status": "ran", "run_id": row["run_id"], "start": row["started_at"],
                      "end": row["finished_at"], "summary": summary, "kit_job": jid, "used_s": used,
                      "limit_s": limit})  # fmt: skip
        hhmm = lambda raw: self.at(raw).strftime("%H:%M") if raw else "?"  # noqa: E731 - local time
        ran = f"run {row['run_id']} ran {hhmm(row['started_at'])} to {hhmm(row['finished_at'])}"
        if not row["finished_at"]:
            return "FAIL", f"run {row['run_id']} started {hhmm(row['started_at'])} and was never closed"
        if not isinstance(limit, int | float) or not isinstance(used, int | float):
            return "FAIL", (f"{ran}, but it knew no time limit (it was not started as the nightly task), so "
                            "'inside the limit' cannot be shown")  # fmt: skip
        if used > limit:
            return "FAIL", f"{ran}: {_secs(used - limit)} past the {_secs(limit)} limit"
        inside = f"the night used {_secs(used)} of its {_secs(limit)} limit; {owners} job(s) of yours"
        if jid and any(led.get("outcome") == "done" for led in ends):
            took = sum(float(led.get("seconds") or 0) for led in ends)
            again = " (continued from the night before)" if made[0].get("resumed") else ""
            return "PASS", f"{ran}: made the kit's video, job {jid}{again}, in {_secs(took)}; {inside}"
        if jid:
            return "FAIL", (f"{ran}: its summary lists the kit's job {jid}, but the ledger has no job_end "
                            f"'done' of it in this run")  # fmt: skip
        left = mine.get("out_of_time", [])
        if left:
            e = left[-1]
            rule = f"{e.get('answer')}, {e.get('reason')}: {e.get('said')}"
            said = (
                f"{ran}: the night's time rule did not finish the kit's video ({rule}): that is the finding"
            )
            return "PASS", f"{said}; {inside}"
        failed = mine.get("failures", [])
        if failed:
            f = failed[-1]
            return "FAIL", f"{ran}: the kit's video stopped ({f.get('code')}: {str(f.get('error'))[:200]})"
        other = [f"{k}: {json.dumps(v, default=str)[:160]}" for k, v in mine.items() if v and k != "channels"]
        if other:
            return "FAIL", f"{ran}: the kit's video was not made ({'; '.join(other)})"
        why = (
            self.night_log_reason(row)
            or summary.get("failed")
            or "; ".join([f"{k}: {json.dumps(summary[k], default=str)[:160]}"
                          for k in ("no_room", "paused", "unreadable_profiles", "not_due") if summary.get(k)])
            or "the night did not plan the kit's video (its log: gpu_kit_night, gpu_kit_nights_unreadable)"
        )  # fmt: skip
        return "FAIL", f"{ran}: made nothing for the kit ({why}); {owners} job(s) of yours"

    def night_log_reason(self, row: dict[str, Any]) -> str | None:
        """What the night's own log says about the kit's record (`kitnights.night_start`, written just before
        the run): it could not read it, or it found no armed night; None when it found the armed night. The
        night's lines are the `gpu_kit_*` lines after the previous run's `daily_done`, before this run's."""
        lines: list[dict[str, Any]] = []
        for f in sorted((self.home / "logs").glob("studio-*.jsonl")):
            with contextlib.suppress(OSError):
                for text in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"gpu_kit_' in text or '"daily_done"' in text:
                        with contextlib.suppress(ValueError):
                            item = json.loads(text)
                            if isinstance(item, dict):
                                lines.append(item)
        end = next((i for i, ln in enumerate(lines) if ln.get("event") == "daily_done"
                    and (ln.get("data") or {}).get("run_id") == row["run_id"]), None)  # fmt: skip
        if end is None:
            return None  # (the run's log is not there: the summary says why)
        before = [i for i, ln in enumerate(lines[:end]) if ln.get("event") == "daily_done"]
        start = before[-1] + 1 if before else 0
        seen = lines[start:end]
        bad = next((ln for ln in seen if ln.get("event") == "gpu_kit_nights_unreadable"), None)
        if bad is not None:
            return f"the night could not read the kit's record of its nights: {bad.get('msg')}"
        armed = [ln for ln in seen
                 if ln.get("event") == "gpu_kit_night" and (ln.get("data") or {}).get("night")]  # fmt: skip
        return (
            None if armed else "the night found no armed night of the kit (no gpu_kit_night line in its log)"
        )

    def nights_settled(self) -> bool:
        """Nightshift's own night after the two already settled THIS kit's nights: its log has the line
        `gpu_kit_nights_ended` (`kitnights.end_nights`, written before it removes the record) carrying the
        `armed_at` of the record this kit wrote. Then whatever Automatic runs are now is no longer the
        kit's to change."""
        armed = self.state.get("armed_at")
        for f in sorted((self.home / "logs").glob("studio-*.jsonl")) if armed else []:
            with contextlib.suppress(OSError):
                for text in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    if '"gpu_kit_nights_ended"' not in text:
                        continue
                    with contextlib.suppress(ValueError):
                        ln = json.loads(text)
                        if isinstance(ln, dict) and (ln.get("data") or {}).get("armed_at") == armed:
                            return True
        return False

    # -------------------------------------------------------------------------------------- K7 collect
    def k7(self) -> Result:
        working = self.night_at_work()
        if working:  # switching Automatic runs off removes the task Windows is running: never under a night
            return Result("WAIT", f"{working}, so nothing was collected, switched off or paused. Run "
                          "GPU-KIT.cmd again when it has ended.", done=False, stop=True)  # fmt: skip
        col = self.ev / "collected"
        col.mkdir(parents=True, exist_ok=True)
        for i, night in enumerate(self.state.get("nights") or []):
            start = self.at(night.get("start") or night["from"]) - timedelta(minutes=30)
            end = self.at(night.get("end") or night["run_at"]) + timedelta(seconds=NIGHT_LIMIT_S)
            text = self.windows.events(start, end) or "the System log could not be read\n"
            (col / f"windows-events-night{i + 1}.txt").write_text(text, encoding="utf-8")
        rc, text = self.product.cli("ns", ["doctor", "--bundle", "--out-dir", str(col)], 600)
        (col / "doctor-bundle.txt").write_text(f"exit {rc}\n{text}", encoding="utf-8")
        from ns_common.paths import Paths
        from ns_supervisor import kitnights

        paths, record = Paths(self.home), self.nights_record()  # the one reader
        self.state["nights_record_at_collect"] = {"kind": record.kind, "reason": record.reason}
        said = self.state.get("restored_said") or "Automatic runs were left as you had them"
        if self.state.get("turned_on") and not self.state.get("restored"):
            settings = self.settings() if self.engine() is None else None
            if settings is None:
                return Result(
                    "FAIL",
                    "the Dashboard did not answer, so Automatic runs were not switched off "
                    "again. What to do: run GPU-KIT.cmd again later.",
                    done=False,
                    stop=True,
                )
            chose = record.record.get("owner_chose_at") if record.armed else None
            armed_time = (record.record.get("run_time") if record.armed else None) or settings.get(
                "schedule_time"
            )
            if chose:
                said = (f"you switched Automatic runs yourself ({record.record.get('owner_route')}, "
                        f"{str(chose)[:16]}), after the kit: they were left as you set them")  # fmt: skip
            elif not settings.get("schedule_registered"):
                said = "Automatic runs are off again, as they were before the kit (switched off already)"
            elif record.kind == "none" and self.nights_settled():
                # the product's own record of the kit's nights is gone because the night after the two
                # settled them, and it left the runs on as the owner's. The kit's "I switched them on" from
                # an earlier run is no evidence against the product's own settlement: nothing is switched off.
                said = ("Automatic runs were left on: the night after the kit's two already put back what "
                        "the kit changed and kept the runs on as yours; to switch them off, use "
                        "Settings")  # fmt: skip
            elif settings.get("schedule_time") != armed_time:
                said = (f"you moved the run time to {settings.get('schedule_time')} after the kit: Automatic "
                        "runs were left on, as you set them")  # fmt: skip
            else:
                self.say("Switching Automatic runs off again: they were off before the kit. To keep them on, "
                         "switch them on again in Settings.")  # fmt: skip
                status, _ = self.product.api(
                    "PUT", "/api/settings", {"automatic_runs": False, "by": kitnights.BY_KIT}
                )
                if status != 200:
                    return Result("FAIL", "Automatic runs could not be switched off again. What to do: "
                                  "switch them off in Settings (they were off before the kit), then run "
                                  "GPU-KIT.cmd again.", done=False, stop=True)  # fmt: skip
                said = "Automatic runs are off again, as they were before the kit"
            if record.kind == "unreadable":
                said += (
                    f" (the nights record could not be read: {record.reason}; decided from the kit's state)"
                )
            self.state.update({"restored": True, "restored_said": said})
            self.state.setdefault("changes", {}).setdefault("automatic_runs", {})["put_back"] = True
            self.save()
        paused = self.pause_channel()  # whatever left it active (the nights, a job on it at an earlier end)
        for what in ("channel_for_nights", "channel"):
            ch = (self.state.get("changes") or {}).get(what)
            if ch and paused:
                ch["put_back"] = True
        channel = ("the kit's channel is paused" if paused else
                   f"the kit's channel was left active because {self.channel_left}: pause it in Channels "
                   "when that has ended" if self.channel_left else
                   "the kit's channel could not be paused: pause it in Channels")  # fmt: skip
        kitnights.remove(paths)
        self.save()
        verdicts = [str(n.get("verdict") or "NOT RUN") for n in self.state.get("nights") or []]
        word = "PASS" if verdicts and all(v == "PASS" for v in verdicts) else "FAIL"
        nights_said = ", ".join(
            f"night {n} {v} ({x.get('run_id') or 'no run'})"
            for n, (v, x) in enumerate(zip(verdicts, self.state.get("nights") or [], strict=False), 1)
        )
        stays = self.state.get("left_on_pc") or []
        if stays:
            said += "; left on the PC: " + "; ".join(stays)
        return Result(word, f"the nights: {nights_said}; collected the nights' records; {said}; {channel}")

    # -------------------------------------------------------------------------------------- K8 questions
    def ready(self, group: str) -> bool:
        steps = self.state.get("steps", {})
        if group == "morning":
            return bool((steps.get("K6") or {}).get("done"))
        if group in ("watch", "paste"):
            return (steps.get("K3") or {}).get("result") == "PASS"
        return bool((steps.get("K4") or {}).get("done"))

    def open_questions(self, group: str) -> list[tuple[str, str]]:
        """(key, question) of the group still unanswered: neither y nor n (`later` stays open)."""
        answers = self.state.get("answers", {}).get(group, {})
        places = {"paste": str(KIT_DIR / "K8_PASTE_CHECK.md"), "hand": str(KIT_DIR / "night-task-end.txt"),
                  "folder": str(self.ev / "hand-checks")}  # fmt: skip
        out = [(f"q{n}", q.format(**places)) for n, q in enumerate(QUESTIONS[group], 1)
               if answers.get(f"q{n}", {}).get("answer") not in ("y", "n")]  # fmt: skip
        if group == "paste":
            out += [(f"extra:{k}", f"{q} (or later)") for k, q in PASTE_EXTRA
                    if answers.get("extra", {}).get(k) in (None, "", "later")]  # fmt: skip
        return out

    def observations(self) -> dict[str, Any]:
        """What the kit sees itself for the hand checks: the sleep states, the nights' "slept" lines and
        Windows' sleep (42) and wake (1) events, and the files saved in hand-checks."""
        armed = self.at(self.state["armed_at"]) if self.state.get("armed_at") else None
        slept = [led for led in self.ledger() if led.get("kind") == "slept"
                 and (armed is None or _when(led.get("at")) >= armed)]  # fmt: skip
        machine = {}
        with contextlib.suppress(OSError, ValueError):
            machine = json.loads((self.ev / "machine.json").read_text(encoding="utf-8"))
        folder = self.ev / "hand-checks"
        files = sorted(p.name for p in folder.iterdir() if p.is_file()) if folder.is_dir() else []
        events = ""
        for f in sorted((self.ev / "collected").glob("windows-events-night*.txt")):
            with contextlib.suppress(OSError):
                events += f.read_text(encoding="utf-8", errors="replace")
        return {
            "modern_standby": machine.get("modern_standby"),
            "slept_lines_in_the_nights": len(slept),
            "sleeps_in_the_nights": len(re.findall(r"Event ID: 42\b", events)),  # Kernel-Power: sleep
            "hand_check_files": files,
        }

    def look_at(self, group: str) -> str:
        """The file a person looks at for a group of questions (full path)."""
        if group == "watch":
            return str(self.story_video() or self.ev / "story" / "story.json")
        if group == "paste":
            return str(KIT_DIR / "K8_PASTE_CHECK.md")
        if group == "morning":  # (the notes of the Queue page, as the kit copied them for the zip)
            return str(self.ev / "morning-notes.json")
        return str(KIT_DIR / "night-task-end.txt")

    def owner_questions(self) -> list[dict[str, str]]:
        """Every question only a person can answer that is open now: its group, id, exact words and the
        file to look at."""
        return [{"group": g, "id": k, "question": q, "look_at": self.look_at(g)}
                for g in QUESTIONS if self.ready(g) for k, q in self.open_questions(g)]  # fmt: skip

    def k8(self) -> None:
        """The person's checklists: one bounded prompt for all of them; every answer is saved as it is
        given; `later`, or no answer, keeps a question open for the next run; a result line per group.
        Unattended: no question is asked and none is answered (not as PASS, FAIL or `later`): each stays
        open in the state and is listed under ONE heading, 'For the owner', with its exact words and the
        file to look at; a later run by a person asks them."""
        groups = [g for g in QUESTIONS if self.ready(g)]
        todo = [(g, k, q) for g in groups for k, q in self.open_questions(g)]
        if todo and self.unattended:
            self.say(f"For the owner: {len(todo)} question(s) only a person can answer are open. They were "
                     "not asked and not answered in this unattended run. To answer them, double-click "
                     "GPU-KIT.cmd (without -Unattended).")  # fmt: skip
            for n, item in enumerate(self.owner_questions(), 1):
                self.say(f"  {n}. [{GROUP_TITLES[item['group']]}] {item['question']} Look at: "
                         f"{item['look_at']}")  # fmt: skip
        elif todo:
            go = self.ask(f"{len(todo)} question(s) only you can answer are open (about {2 * len(todo)} "
                          "minutes). Type a and press Enter to answer them now; press Enter, or wait 10 "
                          "minutes, to leave them for the next run.")  # fmt: skip
            if (go or "").strip().lower().startswith("a"):
                self.say("Type y, n (then what you saw) or later, and press Enter.")
                for group, key, question in todo:
                    answers = self.state.setdefault("answers", {}).setdefault(group, {})
                    reply = self.ask(question if key.startswith("extra:") else f"{question} [y/n/later]")
                    if reply is None:  # nobody answered: the rest stay for the next run
                        break
                    reply = reply.strip()
                    if key.startswith("extra:"):
                        answers.setdefault("extra", {})[key[6:]] = reply or "later"
                    else:
                        word = reply[:1].lower() if reply[:1].lower() in ("y", "n") else "later"
                        note = reply[1:].strip(" :-,") if word == "n" else ""
                        if word == "n" and not note:
                            note = (self.ask("What did you see? (one line)") or "").strip()
                        answers[key] = {"question": question, "answer": word, "note": note, "at": self.iso()}
                    self.save()
        seen = self.observations()
        results = self.state.setdefault("checklists", {})
        for group in groups:
            answers = self.state.get("answers", {}).get(group, {})
            self.write_json(f"{group}.json", {**answers, **({"kit_observed": seen} if group in (
                "task_end", "standby") else {})})  # fmt: skip
            left, total = len(self.open_questions(group)), len(QUESTIONS[group]) + (
                len(PASTE_EXTRA) if group == "paste" else 0)  # fmt: skip
            line = f"{total - left} of {total} answered" + ("" if left else "; nothing left to ask")
            if group == "standby":
                ms = {True: "yes", False: "no", None: "unknown"}[seen["modern_standby"]]
                line += (f"; seen by the kit: modern standby (S0) {ms}, \"slept\" lines in the nights "
                         f"{seen['slept_lines_in_the_nights']}")  # fmt: skip
            if group == "task_end":
                line += f"; files in hand-checks: {', '.join(seen['hand_check_files']) or 'none yet'}"
            results[group] = {"result": "WAIT" if left else "PASS", "line": line, "version": self.version}
            self.say(f"{results[group]['result']:7} Questions, {GROUP_TITLES[group]}: {line}")
        self.state["owner_questions_open"] = self.owner_questions()
        self.save()

    # -------------------------------------------------------------------------------------- the zip
    def zip_path(self) -> Path:
        day = self.at(self.state["started"]).strftime("%Y%m%d")
        return self.ev / f"nightshift-gpu-kit-{day}.zip"  # one zip whatever versions ran (README lists them)

    def notes_copy(self) -> Path:
        """The morning notes as their owner reads them (`ns_supervisor.notify.read_notes`), for the zip."""
        out = self.ev / "morning-notes.json"
        with contextlib.suppress(Exception):
            from ns_common.paths import Paths
            from ns_supervisor import notify

            self.write_json(out.name, {"notes": notify.read_notes(Paths(self.home))})
        return out

    def parts(self) -> list[tuple[str, Path, str]]:
        """(name in the zip, file, why it may be missing): the Head's checklist (card 4b.3)."""
        ev, home = self.ev, self.home
        out = [
            (n, ev / n, w)
            for n, w in (
                ("machine.json", "step 2 has not run yet"),
                ("verify.json", "step 3 has not run yet"),
                ("proofs.json", "step 3 has not run yet"),
                ("stock.json", "step 4 has not run yet"),
                ("story/story.json", "step 5 has not finished"),
                ("story/story.txt", "no finished video"),
                ("story/frames.png", "no finished video (or FFmpeg failed: story.json says why)"),
                ("story/sheet.txt", "no finished video"),
                ("story/sheet.json", "no finished video"),
                ("story/studio-run.log", "the kit started no video"),
                ("watch.json", "not answered yet"),
                ("paste.json", "not answered yet"),
                ("morning.json", "not answered yet"),
                ("task_end.json", "not asked yet (after step 10)"),
                ("standby.json", "not asked yet (after step 10)"),
                ("clip/clip.json", "step 6 has not run (or had no input)"),
                ("clip/volume.json", f"step 6 found no recording in the install's kit\\{RECORDING_DIR}"),
                ("voices/voices.json", "step 7 has not run yet"),
                ("voices/design-preview.wav", "no designed voice spoke yet"),
                ("voices/clone-preview.wav", "no cloned voice spoke yet"),
                ("code/code.json", "step 8 has not run (or Nightshift Code is not installed)"),
                ("assistant.json", "step 9 has not run yet"),
            )
        ]
        out += [
            ("logs/verify-report.json", home / "logs" / "verify-report.json", "ns verify wrote none"),
            ("run/vram-need.json", home / "run" / "vram-need.json", "no model load was measured yet"),
            ("morning-notes.json", self.notes_copy(), "the morning notes could not be read"),
        ]
        nights = self.state.get("nights") or []
        if nights:
            ledger = sorted((home / "data" / "ledger").glob("ledger-*.jsonl"))
            out += [(f"ledger/{f.name}", f, "") for f in ledger]
            # the nightly report is named by the night's UTC date, the logs by the PC's: both, and the next
            days = sorted({(when + timedelta(days=d)).strftime("%Y%m%d") for n in nights
                           for when in (self.at(n["run_at"]), self.at(n["run_at"]).astimezone(UTC))
                           for d in (0, 1)})  # fmt: skip
            for day in days:
                out.append((f"logs/nightly-{day}.json", home / "logs" / f"nightly-{day}.json",
                            "no nightly report for that date"))  # fmt: skip
                out += [(f"logs/{f.name}", f, "") for f in sorted((home / "logs").glob(f"*-{day}.jsonl"))]
        for folder in (ev / "collected", ev / "proofs", ev / "hand-checks"):
            if folder.is_dir():
                files = [p for p in sorted(folder.rglob("*")) if p.is_file()]
                out += [(p.relative_to(ev).as_posix(), p, "") for p in files]
        return out

    def bundle(self) -> Path:
        """ONE zip of everything there is now (rewritten whole, atomically); a missing part named with why."""
        from ns_common.atomic import write_zip_atomic

        masks, missing = Masks.here(self.home), []

        def fill(z: zipfile.ZipFile) -> None:
            z.writestr("README.txt", self.readme())
            for name, path, why in [*self.parts(), ("kit-state.json", self.ev / "kit-state.json", "")]:
                _put(z, name, path, masks, missing, why)
            z.writestr("MISSING.txt", "\n".join(missing) + "\n" if missing else "nothing is missing\n")

        target = write_zip_atomic(self.zip_path(), fill)
        self.state["zip"] = str(target)
        self.save()
        return target

    def readme(self) -> str:
        top = (
            f"SIMULATED GRAPHICS CARD ({self.mark}): this zip comes from a test install. Nothing in it is "
            "evidence of the GPU PC."
            if self.mark
            else "Real graphics card: the GPU PC's own readings."
        )
        lines = [top, f"Nightshift GPU kit {self.version}, install kind {self.kind}"
                 + (" (dry run)" if self.dry_run else ""), ""]  # fmt: skip
        for s in STEPS:
            rec = self.state.get("steps", {}).get(s) or {}
            lines.append(f"{s} {TITLES[s]}: {rec.get('result', 'NOT RUN')}  {rec.get('line', 'not reached')}")
        ended = (self.state.get("engine_end") or {}).get("line")
        lines += [
            "",
            "Nightshift itself at the end of the kit's last run: "
            + (ended or "the kit had started nothing of it and left it as it was."),
            "",
            "Left on the PC on purpose (the person can remove them):",
            "- the kit's story video, the two night videos and the clip, in the Queue on the kit's channel",
            "- the clips of the recording and the clip jobs' imported inputs (Library > Sources), named in "
            "step 6's line",
            "- one Assistant conversation (the kit's question), in the Assistant's history",
            "- one OpenCode session (the kit's prompt), in OpenCode's own folder of the user's profile",
            "The model test (ns verify) leaves nothing: its sample job runs in a folder of its own that is "
            "removed when it ends; a file another program still holds stays until the next full ns verify.",
            "",
            "Masked in every text file:",
            *(f"- {m}" for m in MASKED),
            "",
            "The kit records facts; whether the nights passed is read by the Head from them.",
        ]
        return scrub_text("\n".join(lines) + "\n", Masks.here(self.home))

    # -------------------------------------------------------------------------------------- the run
    def run(self) -> int:
        steps = self.state.setdefault("steps", {})
        fns: dict[str, Callable[[], Result]] = {"K1": self.k1, "K2": self.k2, "KS": self.ks, "K3": self.k3,
                                                "KC": self.kc, "KV": self.kv, "KN": self.kn, "KA": self.ka,
                                                "K4": self.k4, "K5": lambda: self.night(0),
                                                "K6": lambda: self.night(1), "K7": self.k7}  # fmt: skip
        stopped: str | None = None
        halted: str | None = None  # the result of the step that stopped the run
        failed = False
        self.state.pop("come_back", None)
        step = "K1"
        try:
            for step in STEPS[1:]:
                rec = steps.get(step) or {}
                if rec.get("done"):
                    self.say(f"{rec['result']:7} {self.label(step)}: {rec['line']} (done on an earlier run)")
                    continue
                if stopped:
                    steps[step] = {"result": "NOT RUN" if failed else "WAIT", "line": stopped, "done": False}
                    self.save()
                    self.say(f"{steps[step]['result']:7} {self.label(step)}: {stopped}")
                    continue
                self.say(f"{self.label(step)}: starting.")
                begun = self.now()
                res = self.enter(step) or fns[step]()
                steps[step] = {"result": res.result, "line": res.line, "done": res.done, "at": self.iso(),
                               "seconds": round((self.now() - begun).total_seconds()),
                               "version": self.version}  # fmt: skip
                self.save()
                self.say(f"{res.result:7} {self.label(step)}: {res.line}")
                failed = failed or res.result == "FAIL"
                if res.stop:
                    halted = res.result
                    n = STEPS.index(step) + 1
                    stopped = {"FAIL": f"not run: step {n} failed first",
                               "PASS": "waits for the nights: run GPU-KIT.cmd again after the time above"
                               }.get(res.result, f"waits for step {n}")  # fmt: skip
            if self.unattended and halted == "WAIT" and not self.state.get("come_back"):
                # an agent is told WHEN to run it again: a wait that names no time is looked at again later
                self.come_back(self.now() + timedelta(seconds=RETRY_S))
                self.save()
            self.k8()
        except KeyboardInterrupt:
            self.put_back()
            where = next((s for s in STEPS if not (steps.get(s) or {}).get("done")), "K7")
            self.say(f"Stopped by you during {self.label(where)}. Nothing is lost: run GPU-KIT.cmd again and "
                     "it continues from there.")  # fmt: skip
            if (self.state.get("engine") or {}).get("record"):
                # (a closed window leaves no time to ask who uses it and wait for its end: it is left, and
                # the record stays for the next run, which checks it against the engine's own again)
                self.say(f"Nightshift was left running (the kit had started it): {IDLE_EXIT}; the next run "
                         "of GPU-KIT.cmd stops it only if it is still that engine and nothing else is using "
                         "it.")  # fmt: skip
            return 130
        except Exception as e:  # noqa: BLE001 - an error the kit did not expect: still put back, still the zip
            steps[step] = {"result": "FAIL", "done": False, "at": self.iso(), "version": self.version,
                           "line": f"the kit stopped on an error it did not expect ({type(e).__name__}: "
                                   f"{str(e)[:300]}). What to do: send the zip."}  # fmt: skip
            self.save()
            self.say(f"FAIL    {self.label(step)}: {steps[step]['line']}")
            self.put_back()
            self.finish(blocked=True)
            return 1
        self.put_back()
        self.finish(blocked=failed and stopped is not None and stopped.startswith("not run"))
        return 1 if failed else 0

    def outcome(self) -> str:
        """Where the kit stands after a run, read from its own state (a key of EXIT): "failed" when a
        step's recorded result is FAIL; else by the first step that is not done: none is "done", one that
        could not start now (NOT RUN: its line says what has to end first) is "blocked", any other
        "waiting" (run again after `come_back`)."""
        steps = self.state.get("steps", {})
        if any((steps.get(s) or {}).get("result") == "FAIL" for s in STEPS):
            return "failed"
        first = next((s for s in STEPS if not (steps.get(s) or {}).get("done")), None)
        if first is None:
            return "done"
        return "blocked" if (steps.get(first) or {}).get("result") == "NOT RUN" else "waiting"

    def finish(self, blocked: bool) -> None:
        """The end of a run: Nightshift is ended or left (`leave_engine`: only the kit's own engine, only
        while nothing else uses it, said in one line), then the zip (also after a failed step), then the last
        lines: what to send, or when to come back."""
        try:
            self.leave_engine()
        except Exception as e:  # noqa: BLE001 - never ended on a guess: left as it is, and said
            line = (f"Nightshift was left as it is: the kit could not ask who is using it "
                    f"({type(e).__name__}: {str(e)[:200]}); {IDLE_EXIT}.")  # fmt: skip
            self.state.update({"engine": None, "engine_end": {"result": "left", "line": line}})
            self.say(line)
        try:
            target = self.bundle()
        except OSError as e:
            self.say(f"FAIL    the zip could not be written ({e}). What to do: free some space on the "
                     "install's drive, then run GPU-KIT.cmd again.")  # fmt: skip
            return
        if self.mark:
            self.say(f"SIMULATED graphics card ({self.mark}): this zip is a test, not the GPU PC's proof.")
        size = sizes.size_text(target.stat().st_size)
        if (self.state["steps"].get("K7") or {}).get("done"):
            self.say(f"Send this one file: {target} ({size}). The kit sent nothing anywhere.")
        elif blocked:  # a FAIL stopped the steps after it
            self.say(f"The zip so far: {target} ({size}). Do what the FAIL line above says; when it says to "
                     "send the zip, send this one file. The kit sent nothing anywhere.")  # fmt: skip
        else:
            self.say(f"The zip so far: {target} ({size}); it is not finished, do not send it yet.")
            if self.state.get("come_back"):
                self.say(f"Run GPU-KIT.cmd again after {self.when(self.at(self.state['come_back']))}.")


def _put(z: zipfile.ZipFile, name: str, path: Path, masks: Masks, missing: list[str], why: str) -> None:
    """One part into the zip, text scrubbed (a nested zip entry by entry); a part that cannot be read is
    named in MISSING.txt with why, and the rest still goes in."""
    name = scrub_text(name, masks)
    try:
        if not path.is_file():
            raise FileNotFoundError(why or "not there")
        if path.suffix.lower() == ".zip":
            scrub_zip(path, z, name[:-4] + "/", masks)
        else:
            z.writestr(name, scrub_bytes(path.name, path.read_bytes(), masks))
    except (OSError, zipfile.BadZipFile) as e:
        missing.append(f"{name}: {why or e}" if isinstance(e, FileNotFoundError) else f"{name}: {e}")


def _read_json(path: Path) -> dict[str, Any]:
    """The object in a file of the product's; empty when it is missing or unreadable (then the numbers made
    from it are 0 or None, and the line shows it)."""
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    return {}


def _volume_line(f: dict[str, Any]) -> str:
    per = f"{_secs(f['seconds_per_clip'])} for each" if f["seconds_per_clip"] else "no clip"
    why = collections.Counter(str(r.get("why") or "no reason given") for rep in f["reports"]
                              for r in rep.get("dropped") or [])  # fmt: skip
    reasons = "; ".join(f"{n} x {text[:120]}" for text, n in why.most_common(3))
    return (f"{f['kept']} of {f['target']} clips from {_secs(f['recording_s'])} of recording in "
            f"{_secs(f['seconds'])} ({per}), {f['dropped']} dropped{f' ({reasons})' if reasons else ''}, "
            f"{f['unused']} good but not needed, {f['lost_windows']} part(s) not searched, the graphics card "
            f"handed over {len(f['hand_overs'])} time(s)")  # fmt: skip


def _footage_line(f: dict[str, Any]) -> str:
    black = "unknown" if f["black_parts"] is None else f"{f['black_parts']:g}"
    return (f"the story video's footage: {f['shots']} shots from {f['clips']} clips ({f['shown_again']} "
            f"shown again, {f['also_in_other_videos']} also in other videos, {sizes.size_text(f['bytes'])}), "
            f"black parts: {black}")  # fmt: skip


def story_text(job_dir: Path) -> str:
    """The story as the product wrote it (`story.json`), one block per chapter under its title; "" when there
    is none."""
    story = _read_json(job_dir / "story.json")
    chapters = story.get("chapters") if isinstance(story, dict) else None
    if not isinstance(chapters, list):
        return ""
    return "\n\n".join(f"## {c.get('n')}. {c.get('title')}\n\n{c.get('text')}" for c in chapters
                       if isinstance(c, dict)) + "\n"  # fmt: skip


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def seen_again(shots: list[dict[str, Any]]) -> int:
    """How many shots show a part of a clip that was on screen before. One long clip may fill several shots,
    each with a part of its own; a shot that does not say its part counts as the whole clip."""
    shown: dict[tuple[Any, Any], list[tuple[float, float]]] = {}
    again = 0
    for s in shots:
        try:
            part = (float(s["ss"]), float(s["ss"]) + float(s["end"]) - float(s["start"]))
        except (KeyError, TypeError, ValueError):
            part = (0.0, float("inf"))
        before = shown.setdefault((s.get("source"), s.get("clip_id")), [])
        again += any(part[0] < b - 0.05 and a < part[1] - 0.05 for a, b in before)  # (rounded in-points)
        before.append(part)
    return again


def story_numbers(job_dir: Path) -> dict[str, Any]:
    """What K3 measures of the story (11-04), from the job's own files and nothing else: the words of each
    chapter against its budget in `plan.json`, how many chapters open with different words, and the share of
    the master's shots that show footage already shown (`clips/shots.json`)."""
    story, plan = _read_json(job_dir / "story.json"), _read_json(job_dir / "plan.json")
    shots_file = _read_json(job_dir / "clips" / "shots.json")
    chapters = _dicts(story.get("chapters") if isinstance(story, dict) else None)
    planned = _dicts(plan.get("chapters") if isinstance(plan, dict) else None)
    budgets = {c.get("n"): c.get("word_budget") for c in planned}
    per_chapter = []
    for c in chapters:
        words, budget = len(str(c.get("text") or "").split()), budgets.get(c.get("n"))
        ratio = words / budget if isinstance(budget, int | float) and budget > 0 else None
        per_chapter.append({"n": c.get("n"), "words": words, "word_budget": budget, "ratio": ratio})
    openings = [" ".join(str(c.get("text") or "").lower().split()[:OPENING_WORDS]) for c in chapters]
    shots: list[dict[str, Any]] = []
    for entry in shots_file.values() if isinstance(shots_file, dict) else []:
        shots += _dicts(entry.get("shots") if isinstance(entry, dict) else None)
    return {
        "chapters": per_chapter,
        "words": sum(c["words"] for c in per_chapter),
        "distinct_openings": len(set(openings)),
        "distinct_openings_share": round(len(set(openings)) / len(openings), 4) if openings else 0.0,
        "shots": len(shots),
        "reused_shots_share": round(seen_again(shots) / len(shots), 4) if shots else None,
    }


def story_problems(numbers: dict[str, Any]) -> list[str]:
    """What is below `STORY_LIMITS` in `story_numbers`, one plain sentence each; empty when nothing is."""
    lim, out = STORY_LIMITS, []
    chapters = numbers.get("chapters") or []
    if len(chapters) < lim["min_chapters"]:
        out.append(f"the story has {len(chapters)} chapters (at least {lim['min_chapters']:g} are told)")
    for c in chapters:
        if c["ratio"] is None:
            out.append(f"chapter {c['n']} has no word budget in plan.json to be measured against")
        elif not lim["words_vs_budget_min"] <= c["ratio"] <= lim["words_vs_budget_max"]:
            out.append(f"chapter {c['n']} has {c['words']} words against a budget of {c['word_budget']}")
    if chapters and numbers.get("distinct_openings_share", 0) < lim["distinct_openings_min"]:
        out.append(f"only {numbers.get('distinct_openings')} of {len(chapters)} chapters open differently")
    share = numbers.get("reused_shots_share")
    if share is None:
        out.append("no shots were recorded to count reused footage in")
    elif share > lim["reused_shots_max"]:
        most = f"{lim['reused_shots_max']:.0%}"
        out.append(f"{share:.0%} of the shots show footage already shown (at most {most})")
    return out


def _qc(job_dir: Path) -> dict[str, Any]:
    """The master's QC as the QC stage writes it (`ns_studio/media/qc.py:run_qc_master`): the verdict from
    `qc/report.json` ("long": {passed, reason}) and the loudness from `qc/long.json` (`QcResult`: checks
    -> loudness -> value "-14.2 LUFS / -1.3 dBTP"). Missing or unreadable: None for each."""
    out: dict[str, Any] = {"qc_passed": None, "qc_reason": None, "lufs": None, "true_peak_dbtp": None}
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        long = json.loads((job_dir / "qc" / "report.json").read_text(encoding="utf-8")).get("long") or {}
        out.update({"qc_passed": long.get("passed"), "qc_reason": long.get("reason")})
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        result = json.loads((job_dir / "qc" / "long.json").read_text(encoding="utf-8"))
        value = str(result["checks"]["loudness"]["value"])
        m = re.match(r"\s*(-?[\d.]+|nan|-?inf) LUFS / (-?[\d.]+|nan|-?inf) dBTP", value)
        if m:
            out.update({"lufs": float(m.group(1)), "true_peak_dbtp": float(m.group(2))})
    return out


#: The lists of a night's summary (`daily.run_daily`'s report) whose entries carry a `channel`.
KIT_SUMMARY_LISTS = (
    "channels",
    "jobs",
    "out_of_time",
    "failures",
    "interrupted_jobs",
    "slept",
    "no_room",
    "long_jobs",
)


def _kit_entries(summary: Any) -> dict[str, list[dict[str, Any]]]:
    """The entries of a night's summary for the kit's channel, by list; empty when the night did nothing
    for it."""
    if not isinstance(summary, dict):
        return {}
    out = {k: [e for e in summary.get(k) or [] if isinstance(e, dict) and e.get("channel") == CHANNEL]
           for k in KIT_SUMMARY_LISTS}  # fmt: skip
    return {k: v for k, v in out.items() if v}


def _stock_refusal(title: str, status: int | None, body: Any) -> str:
    """What a refused footage fetch means, in the owner's words: the key, the rate limit, or the provider
    or the connection (not the key)."""
    text = json.dumps(body, default=str) if not isinstance(body, str) else body
    m = re.search(r"HTTP (\d{3})", text)
    code = int(m.group(1)) if m else None
    said = f"refused (HTTP {status}: {text[:200]})"
    if status is None:
        return "the Dashboard did not answer. What to do: send the zip."
    if code == 429 or "rate limit" in text.lower() or "429" in text:
        return f"{said}: the rate limit. What to do: wait an hour, then run GPU-KIT.cmd again."
    if "NS-E503" in text or (code is not None and code >= 500) or "not answering" in text:
        return (f"{said}: {title} or the connection did not answer; this is NOT the key. What to do: check "
                "the internet connection, then run GPU-KIT.cmd again later.")  # fmt: skip
    if code in (400, 401, 403) or "key missing" in text.lower():
        return (
            f"{said}: {title} did not accept the key. What to do: copy the key again from the {title} "
            "website, paste it in Settings > Stock footage keys (no spaces), then run GPU-KIT.cmd again."
        )
    return f"{said}. What to do: send the zip."


def _audible(path: Path) -> tuple[bool, str]:
    """The product's own audio check (`ns_tts.sample.analyse`: the loud frames reach -40 dBFS)."""
    try:
        from ns_tts.audio import read_wav
        from ns_tts.sample import MIN_LEVEL_DBFS, analyse

        x, sr = read_wav(path)
        r = analyse(x, sr)
    except Exception as e:  # noqa: BLE001 - unreadable: said
        return False, f"unreadable ({type(e).__name__}: {e})"
    return r.level_dbfs >= MIN_LEVEL_DBFS, f"{r.seconds:.1f} s, level {r.level_dbfs} dBFS"


def _sse_frames(text: str) -> list[dict[str, Any]]:
    """The `{kind, payload}` frames of a server-sent-events answer (`ns_dashboard.events.sse_frame`)."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.startswith("data: "):
            with contextlib.suppress(ValueError):
                frame = json.loads(line[6:])
                if isinstance(frame, dict):
                    out.append(frame)
    return out


def _idle_unload_s(home: Path) -> float:
    """How long the engine keeps an idle model loaded (`config/supervisor.json` idle_unload_s, else the
    engine's default)."""
    with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
        value = json.loads((home / "config" / "supervisor.json").read_text("utf-8-sig")).get("idle_unload_s")
        if isinstance(value, int | float) and value > 0:
            return float(value)
    try:
        from ns_supervisor.core import SupervisorConfig

        return float(SupervisorConfig.__dataclass_fields__["idle_unload_s"].default)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        return 600.0


def _modern_standby(sleep_states: str | None) -> bool | None:
    """Whether `powercfg /a` lists "Standby (S0 Low Power Idle)" among the states AVAILABLE on this PC (its
    first part; the second lists the ones that are not). None when powercfg gave nothing."""
    if not sleep_states:
        return None
    available = re.split(r"(?im)^.*not available.*$", sleep_states, maxsplit=1)[0]
    return "S0 Low Power Idle" in available


def _same_engine(a: Any, b: Any) -> bool:
    """Two start records (`InstallProduct.engine_record`) name the same engine: the same pid, the same
    start time as the supervisor wrote it, and a process created at the same moment (a pid Windows gave to
    another process since is not it)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    try:
        same_birth = abs(float(a["created"]) - float(b["created"])) < 1.0
    except (KeyError, TypeError, ValueError):
        return False
    return a.get("pid") == b.get("pid") and a.get("started_at") == b.get("started_at") and same_birth


def _stamp(raw: Any) -> float:
    """The supervisor's `started_at` (the PC's local time, to the second) as a timestamp; far in the past
    when it cannot be read, so it never counts as a start after the kit asked."""
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except (TypeError, ValueError, OSError, OverflowError):
        return float("-inf")


def _when(raw: Any) -> datetime:
    """A ledger line's `at` as an aware time (the oldest possible when it is missing or unreadable)."""
    try:
        return datetime.fromisoformat(str(raw)).astimezone()
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=UTC)


def _loads(raw: Any) -> Any:
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return raw


def _secs(seconds: Any) -> str:
    """A number of seconds in words ("2 h 5 min", "3 min 12 s"); "an unknown time" when it is not one."""
    try:
        s = int(float(seconds))
    except (TypeError, ValueError):
        return "an unknown time"
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{s // 60} min {s % 60} s"


def _span(a: datetime | str | None, b: datetime | str | None) -> str:
    try:
        s = int(
            (
                (b if isinstance(b, datetime) else datetime.fromisoformat(str(b)))
                - (a if isinstance(a, datetime) else datetime.fromisoformat(str(a)))
            ).total_seconds()
        )
    except (TypeError, ValueError):
        return "an unknown time"
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{s // 60} min {s % 60} s"


# ---------------------------------------------------------------------------------------------- K0
def _kit_alive(pid: int, since: datetime | None) -> bool:
    """A Python process with this pid runs and started before the lock was written (a pid that Windows gave
    to a later process is not the kit)."""
    with contextlib.suppress(Exception):
        import psutil

        p = psutil.Process(pid)
        later = since is not None and p.create_time() > since.timestamp() + 5
        return "python" in p.name().lower() and not later
    return False


def take_lock(path: Path) -> None:
    """The kit lock, also prove.py's lock file (its first field is the department `kit`). Refused when a live
    kit holds it; the lock of a kit that is gone is taken over."""
    line = f"kit | GPU kit pid {os.getpid()} | {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            m = re.search(r"pid (\d+) \| (\S+)", text)
            since = None
            with contextlib.suppress(ValueError):
                since = datetime.fromisoformat(m.group(2)) if m else None
            if m and _kit_alive(int(m.group(1)), since):
                raise Locked(f"Another GPU kit is running (pid {m.group(1)}). Let it finish in its own "
                             "window, or close that window, then run GPU-KIT.cmd again."
                             ) from None  # fmt: skip
            with contextlib.suppress(OSError):
                path.unlink()
            continue
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(line)
        return
    raise Refused(f"The kit lock {path} could not be taken. Close other GPU kit windows and run it again.")


def load_state(ev: Path) -> dict[str, Any]:
    """The state, or its last copy (`.bak`) when it is unreadable; refused when neither reads."""
    for f in (ev / "kit-state.json", ev / "kit-state.json.bak"):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    if (ev / "kit-state.json").is_file():
        raise Refused(f"{ev / 'kit-state.json'} is damaged and has no readable copy. What to do: send that "
                      "folder as a zip, and do not run the kit again until the Head answers.")  # fmt: skip
    return {}


def start(args: argparse.Namespace, env: KitEnv) -> Kit:
    """K0: every refusal comes before anything is written; then the folder, the lock and the state."""
    home = Path(args.home).resolve()
    try:
        info = read_install(home)
    except SetupError as e:
        raise Refused(f"{e}. Pass -Home <the install's folder> (the one that holds app and config).") from e
    from ns_common import devmode
    from ns_common.paths import Paths

    if (args.night_now or args.clock) and not args.dry_run:
        raise Refused("-NightNow and -Clock are for a dry run only (-DryRun, on a laptop test install).")
    if args.dry_run and not devmode.test_install(Paths(home)):
        raise Refused("-DryRun is for a laptop test install only; this is a real install. Run the kit "
                      "without it.")  # fmt: skip
    if not args.dry_run and info.kind != "gpu":
        raise Refused(
            f"This install ({home}) is not a GPU install (kind: {info.kind}). The kit proves the "
            "GPU PC: install the candidate there with INSTALL.cmd, then run its GPU-KIT.cmd."
        )
    offset = timedelta(0)
    if args.clock:
        try:
            offset = datetime.fromisoformat(args.clock).astimezone() - datetime.now().astimezone()
        except ValueError as e:
            raise Refused(f"-Clock needs a time like 2026-11-12T22:00, not {args.clock!r}.") from e
    clock = env.clock or RealClock(offset)
    product = env.product or InstallProduct(home, info.ports["dashboard"], info.ports["supervisor"])
    status, body = product.api("GET", "/api/status", timeout=30)
    served = (body.get("disk") or {}).get("home") if status == 200 and isinstance(body, dict) else None
    if served and os.path.normcase(str(Path(served).resolve())) != os.path.normcase(str(home)):
        raise Refused(f"The Nightshift of another install ({served}) is running on this PC. Close its "
                      "Dashboard window and press Stop All there, then run GPU-KIT.cmd again.")  # fmt: skip
    unattended = bool(getattr(args, "unattended", False))
    kit = Kit(home, info.version, info.kind, args.dry_run, args.night_now, env, clock, product,
              env.windows or RealWindows(home),
              never_ask if unattended else env.ask or timed_input, unattended=unattended)  # fmt: skip
    kit.ev.mkdir(parents=True, exist_ok=True)  # (a kit folder of another version is left alone)
    take_lock(kit.ev / "kit.lock")
    kit.lock = kit.ev / "kit.lock"
    try:
        kit.state = load_state(kit.ev)
        from ns_supervisor import gpu

        kit.mark = gpu.simulated_mark(gpu.smi_source(Paths(home)))
        kit.state.setdefault("started", kit.iso())
        # (an older kit's bare "the kit started the engine" flag names no engine: it is evidence of nothing)
        kit.state.pop("engine_started_by_kit", None)
        older = sorted(
            {
                str(s.get("version"))
                for s in kit.state.get("steps", {}).values()
                if isinstance(s, dict) and s.get("version") and s.get("version") != info.version
            }
        )
        line = f"the install is {info.version} at {home}"
        if older:  # one state for every version: an older kit's steps stay done, its nights are collected
            line += f"; going on from the kit of {', '.join(older)} (its steps and armed nights are kept)"
        versions = list(dict.fromkeys([*kit.state.get("versions", []), info.version]))
        kit.state.update({"version": info.version, "versions": versions, "kind": info.kind,
                          "simulated": kit.mark, "dry_run": args.dry_run})  # fmt: skip
        kit.state.setdefault("steps", {})["K0"] = {
            "result": "PASS",
            "done": True,
            "at": kit.iso(),
            "version": info.version,
            "line": line,
        }
        kit.save()
    except BaseException:
        kit.close()
        raise
    return kit


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gpukit.py", description="The Nightshift GPU kit (GPU-KIT.cmd).",
                                 epilog=UNATTENDED_HELP,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)  # fmt: skip
    ap.add_argument("--home", required=True, help="the install (NIGHTSHIFT_HOME)")
    ap.add_argument("--dry-run", action="store_true", help="a laptop test install (fake_gpu) only")
    ap.add_argument("--night-now", action="store_true", help="dry run: each night at once, through the stub")
    ap.add_argument("--clock", help="dry run: the kit's clock starts at this ISO time")
    ap.add_argument("--unattended", action="store_true",
                    help="run by an agent, not a person: never reads input and never waits for a key, asks "
                         "none of the owner's questions, ends with one JSON line and a fixed exit code "
                         "(see below)")  # fmt: skip
    return ap


def last_line(env: KitEnv, kit: Kit | None, state: str, reason: str = "") -> int:
    """Unattended: the run's ONE machine-readable last line on stdout (a single JSON object) and the exit
    code that goes with its `state` (EXIT). `kit` None: the kit did not start (refused, locked)."""
    steps = kit.state.get("steps", {}) if kit is not None else {}
    first = next((s for s in STEPS if not (steps.get(s) or {}).get("done")), None)  # (no kit: step 1, K0)
    env.say(json.dumps({
        "kit": "nightshift-gpu-kit",
        "step": first or "done",
        "step_title": TITLES.get(first or "", "every step is done"),
        "state": state,
        "exit_code": EXIT[state],
        "next_run_after": kit.state.get("come_back") if kit is not None else None,
        "open_questions": kit.owner_questions() if kit is not None else [],
        "zip": kit.state.get("zip") if kit is not None else None,
        "failed_steps": [s for s in STEPS if (steps.get(s) or {}).get("result") == "FAIL"],
        "reason": reason,
    }))  # fmt: skip
    return EXIT[state]


def main(argv: list[str] | None = None, *, env: KitEnv | None = None) -> int:
    args = build_parser().parse_args(argv)
    env = env or KitEnv()
    if not args.unattended:
        return _main(args, env)
    try:  # unattended: whatever happens, the last line is the JSON object and the code is one of EXIT
        return _main(args, env)
    except Exception as e:  # noqa: BLE001 - an agent gets a state and a code, never only a traceback
        reason = f"the kit stopped on an error it did not expect ({type(e).__name__}: {str(e)[:300]})"
        env.say(f"FAIL    {reason}. What to do: send the kit folder as a zip.")
        return last_line(env, None, "failed", reason)


def _main(args: argparse.Namespace, env: KitEnv) -> int:
    unattended = bool(args.unattended)
    stopped = "Stopped by you during step 1 (start). Run GPU-KIT.cmd again: it starts over from there."
    try:
        kit = start(args, env)
    except Refused as e:
        env.say(f"REFUSED {e}")
        if unattended:
            return last_line(env, None, "locked" if isinstance(e, Locked) else "refused", str(e))
        return 2
    except KeyboardInterrupt:
        env.say(stopped)
        return last_line(env, None, "interrupted", stopped) if unattended else 130
    try:
        env.say(f"Nightshift GPU kit for {kit.version} at {kit.home} (NIGHTSHIFT_HOME).")
        if kit.mark:
            env.say(f"SIMULATED graphics card ({kit.mark}): a test install; nothing measured here is "
                    "evidence of the GPU PC.")  # fmt: skip
        for line in PLAN:
            env.say(line)
        if not kit.state.get("confirmed"):
            # (unattended: no pause before the start; the switch is the go-ahead, and it is recorded)
            go = "" if unattended else kit.ask(
                "Press Enter to start, type d and Enter to start and open the Dashboard to watch, or type "
                "q and Enter to stop.")
            if (go or "").strip().lower() == "q":
                env.say("Nothing was changed (only the kit's folder was made). Run GPU-KIT.cmd when ready.")
                return 0
            if (go or "").strip().lower() == "d":
                kit.state["watch_dashboard"] = True
            kit.state["confirmed"] = True
            kit.save()
        env.say(f"PASS    {kit.label('K0')}: {kit.state['steps']['K0']['line']}")
        with _window_close_is_an_interrupt():
            code = kit.run()
        if unattended:
            return last_line(env, kit, "interrupted" if code == 130 else kit.outcome())
        return code
    except KeyboardInterrupt:
        env.say(stopped)
        return last_line(env, kit, "interrupted", stopped) if unattended else 130
    finally:
        kit.close()


@contextlib.contextmanager
def _window_close_is_an_interrupt() -> Any:
    """Closing the console window (CTRL_CLOSE_EVENT, which the C runtime raises as SIGBREAK) or Ctrl+Break is
    handled like Ctrl+C: Windows then gives the process a few seconds, enough for `Kit.put_back`."""
    import signal

    sig = getattr(signal, "SIGBREAK", None)
    if sig is None:
        yield
        return

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt("the window was closed")

    try:
        before = signal.signal(sig, interrupt)
    except ValueError:  # not the main thread: nothing to install
        yield
        return
    try:
        yield
    finally:
        signal.signal(sig, before)


if __name__ == "__main__":
    utf8_output()
    sys.exit(main())
