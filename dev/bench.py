r"""Real GPU bench: this checkout on the real models and the real card, beside an install, on its own data.

    python dev/bench.py make   --source C:\Nightshift [--home C:\Nightshift-bench] [--real-footage]
    python dev/bench.py up     --home ...        start the engine and the dashboard (port 18100)
    python dev/bench.py run    --home ... -- ns_studio.cli run --format shorts_only --count 1
    python dev/bench.py prove  --home ...        make one video and say whether every engine took its turn
    python dev/bench.py down   --home ...        stop everything the bench started
    python dev/bench.py check  --home ...        has anything in the source install changed since `make`?
    python dev/bench.py remove --home ...        stop it and delete the bench

Nothing is faked but the stock footage (`fake_footage`, the engine test's switch; `--real-footage` turns that
off): story model, voice, speech recognition, embeddings and the GPU hand-over are the product's own.

The models and the program libraries are hard links to the source install's files: no second copy on the disk,
and deleting the bench never deletes them. Programs (.exe) and designed voices are copies, so a process is
always the bench's or the install's by its path, and a voice made here never lands in the install. The two
Python environments are empty ones that read this checkout first and then the install's packages.

`up` and `run` refuse while the install's own engine answers: the PC has one card. What a bench must not do to
the PC (nightly task, Desktop, commands, updates) is refused in the product itself (`devmode.is_bench`).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ns_common.devmode import BENCH_DASHBOARD_PORT, BENCH_FILE, BENCH_KIND, is_bench  # noqa: E402
from ns_common.paths import Paths, home_env  # noqa: E402

PORTS = {"llama": 18080, "embed": 18081, "tts": 18091}
SUPERVISOR_PORT = 18099
VENVS = ("studio", "supervisor")
#: What `check` watches in the install: everything but its programs (`app`, `bin`, `venvs`).
WATCHED = (
    "config", "data", "outbox", "rejected", "removed", "drafts", "exemplars", "imports", "cache",
    "prompt_overrides", "models", "logs", "run",
)
#: The engine's names of the models a video needs, one after the other on the card (embed is on the CPU).
ENGINES = ("llama", "embed", "tts", "whisper")
PROOF_STORY = """The last bus pulled in at ten past midnight, and nobody got off.

Mara had driven the route for nine years. She knew every stop, every broken lamp, every
dog that barked at the brakes. So she noticed the boy at once. He sat in the back row with
a red umbrella across his knees, and he was completely dry.

"Where to?" she called. He pointed ahead, past the depot, where the road had been closed
since the flood.

She should have said no. Instead she drove. The barrier was already lifted. The water was
gone, and the old houses stood in a row with every window lit. At the third door a woman
was waiting with her hand pressed to her mouth.

The boy walked down the aisle and put the umbrella on the seat behind Mara. "You were late
last time," he said. "Thank you for coming back."

In the morning the barrier was down and the road was under water. The depot clock had
stopped at ten past midnight. The umbrella was still on the seat, and it was wet.
"""
SNAPSHOT = "source-snapshot.json"


class BenchError(Exception):
    """A refusal, said in one sentence."""


def _link_tree(src: Path, dst: Path, *, copy: tuple[str, ...] = ()) -> None:
    """`src` under `dst` as hard links; files with a suffix in `copy` are copied."""
    for folder, _dirs, files in os.walk(src):
        into = dst / Path(folder).relative_to(src)
        into.mkdir(parents=True, exist_ok=True)
        for name in files:
            f = Path(folder) / name
            if f.suffix.lower() in copy:
                shutil.copy2(f, into / name)
            else:
                os.link(f, into / name)


def snapshot(source: Path) -> dict[str, list[int]]:
    """Size and modified time of every watched file of the install."""
    out: dict[str, list[int]] = {}
    for top in WATCHED:
        for folder, _dirs, files in os.walk(source / top):
            for name in files:
                f = Path(folder) / name
                try:
                    st = f.stat()
                except OSError:
                    continue
                out[f.relative_to(source).as_posix()] = [st.st_size, st.st_mtime_ns]
    return out


def changed(before: dict[str, list[int]], after: dict[str, list[int]]) -> list[str]:
    """One line per file added, removed or written since `before`."""
    lines = [f"added {f}" for f in after if f not in before]
    lines += [f"removed {f}" for f in before if f not in after]
    lines += [f"changed {f}" for f in after if f in before and after[f] != before[f]]
    return sorted(lines)


def marker(home: Path) -> dict[str, Any]:
    """The marker of the bench at `home`; a folder without a usable one is never run or deleted."""
    try:
        data = json.loads((home / BENCH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise BenchError(f"{home} is not a bench ({BENCH_FILE}: {type(e).__name__})") from e
    if not isinstance(data, dict) or data.get("kind") != BENCH_KIND or not data.get("source"):
        raise BenchError(f"{home} is not a bench ({BENCH_FILE} does not say so)")
    return data


def bench_runtime(source: dict[str, Any], src: Path, home: Path, *, real_footage: bool) -> dict[str, Any]:
    """The install's `runtime.json` with the bench's ports, and the install's paths moved to the bench."""

    def moved(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: moved(v) for k, v in value.items()}
        if isinstance(value, list):
            return [moved(v) for v in value]
        if isinstance(value, str) and os.path.normcase(value).startswith(os.path.normcase(str(src)) + os.sep):
            return str(home) + value[len(str(src)):]
        return value

    data = moved(source)
    for name, port in PORTS.items():
        data[name]["port"] = port
    data["supervisor_port"] = SUPERVISOR_PORT
    data["fake_footage"] = not real_footage
    return data


def make(source: Path, home: Path, *, real_footage: bool = False) -> None:
    """Make the bench at `home` from the install at `source`."""
    source, home = source.resolve(), home.resolve()
    if is_bench(Paths(source)):
        raise BenchError(f"{source} is a bench itself; name the install")
    if home.exists():
        raise BenchError(f"{home} is already there; remove it first or name another folder")
    if home.is_relative_to(source) or source.is_relative_to(home):
        raise BenchError("the bench must be a folder beside the install, not inside it")
    if source.drive.lower() != home.drive.lower():
        raise BenchError(f"the bench must be on the install's drive ({source.drive}): it links the models")
    rt = json.loads((source / "config" / "runtime.json").read_text(encoding="utf-8-sig"))
    if rt.get("dev_mode") or rt.get("profile") != "gpu":
        raise BenchError(f"{source} has no real engines (dev mode or no GPU profile); a bench needs them")
    home.mkdir(parents=True)
    (home / BENCH_FILE).write_text(json.dumps({
        "kind": BENCH_KIND, "source": str(source), "checkout": str(ROOT),
        "dashboard_port": BENCH_DASHBOARD_PORT,
    }, indent=2) + "\n", encoding="utf-8")  # first: a half-made folder is known for what it is
    paths = Paths(home)
    paths.ensure()
    for d in ("run", "tmp"):
        (home / d).mkdir(exist_ok=True)
    for part in ("llama", "qwentts", "yt-dlp"):
        if (source / "bin" / part).is_dir():
            _link_tree(source / "bin" / part, home / "bin" / part, copy=(".exe",))
    for entry in (source / "models").iterdir():
        if entry.name != "tts":
            _link_tree(entry, home / "models" / entry.name)
    for entry in (source / "models" / "tts").iterdir():
        target = paths.models_tts / entry.name
        if entry.name == "voices":
            shutil.copytree(entry, target, dirs_exist_ok=True)
        elif entry.is_dir():
            _link_tree(entry, target)
        else:
            os.link(entry, target)
    for part in ("channels", "formats"):
        if (source / "config" / part).is_dir():
            shutil.copytree(source / "config" / part, paths.config / part, dirs_exist_ok=True)
    (paths.config / "dashboard.json").write_text('{"notifications": false}\n', encoding="utf-8")
    runtime = bench_runtime(rt, source, home, real_footage=real_footage)
    paths.runtime_file.write_text(json.dumps(runtime, indent=2) + "\n", encoding="utf-8")
    for name in VENVS:
        python = source / "venvs" / name / "Scripts" / "python.exe"
        subprocess.run([str(python), "-m", "venv", "--without-pip", str(paths.venvs / name)], check=True)
        packages = paths.venvs / name / "Lib" / "site-packages"
        (packages / "bench.pth").write_text(
            f"{ROOT}\n{source / 'venvs' / name / 'Lib' / 'site-packages'}\n", encoding="utf-8"
        )
    (home / SNAPSHOT).write_text(json.dumps(snapshot(source)), encoding="utf-8")


def bench_env(home: Path, source: Path) -> dict[str, str]:
    """The environment of every bench process: its home, no command of the install, the CUDA libraries."""
    inside = os.path.normcase(str(source)) + os.sep
    path = [p for p in os.environ.get("PATH", "").split(os.pathsep)
            if p and not os.path.normcase(p).startswith(inside)]
    nvidia = source / "venvs" / "studio" / "Lib" / "site-packages" / "nvidia"
    dlls = [str(d) for d in (nvidia / "cublas" / "bin", nvidia / "cudnn" / "bin") if d.is_dir()]
    tmp = str(home / "tmp")
    return {**os.environ, **home_env(home), "PATH": os.pathsep.join([*dlls, *path]),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "TEMP": tmp, "TMP": tmp}


def answers(port: int) -> bool:
    """Does an engine answer on this port?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def free_card(source: Path) -> None:
    """Refuse while the install's engine runs: two engines would each think the card is theirs."""
    rt = json.loads((source / "config" / "runtime.json").read_text(encoding="utf-8-sig"))
    port = int(rt.get("supervisor_port") or 8099)
    if answers(port):
        raise BenchError(f"the engine of {source} is running (port {port}); stop it first: one card")


def python_of(home: Path, module: str) -> str:
    venv = "studio" if module.startswith("ns_studio") else "supervisor"
    return str(home / "venvs" / venv / "Scripts" / "python.exe")


def run_module(home: Path, args: list[str]) -> int:
    """Run `python -m <args>` in the bench and wait for it."""
    source = Path(marker(home)["source"])
    free_card(source)
    return subprocess.run(
        [python_of(home, args[0]), "-m", *args], env=bench_env(home, source), cwd=home, check=False
    ).returncode


def faults_of(code: int, events: list[dict[str, Any]], videos: list[str], changes: list[str]) -> list[str]:
    """Why a Short made on the bench does not prove the real engines; empty when it does."""
    had = {str((e.get("data") or {}).get("service")) for e in events if e.get("event") == "acquired"}
    out = [f"the studio ended with exit code {code}"] if code else []
    missing = [s for s in ENGINES if s not in had]
    if missing:
        out.append(f"never took its turn: {', '.join(missing)}")
    if not videos:
        out.append("no video reached the Outbox")
    if changes:
        out.append(f"the install changed: {'; '.join(changes[:5])}")
    return out


def prove(home: Path, story: Path | None = None) -> int:
    """One short video with the real story model, voice and speech recognition, judged by what the engine
    handed out and by the install staying as it was. The story is a fixed one: this proves the engines, and
    a written story the critic refuses would end the run before the voice ever loads. A bench that has made
    it once refuses it as a repeat: `story` is another text for the next proof. The answer is also in
    `logs\\bench-proof.json`."""
    began = datetime.now(UTC).isoformat()
    t0 = time.time()
    script = home / "tmp" / "bench-proof.txt"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(story.read_text(encoding="utf-8") if story else PROOF_STORY, encoding="utf-8")
    code = run_module(home, ["ns_studio.cli", "run", "--format", "shorts_only", "--script", str(script),
                             "--title", story.stem if story else "The Last Bus"])
    events = []
    for f in sorted((home / "logs").glob("studio-*.jsonl")):
        for line in f.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            if e["ts"] >= began and e["event"] in ("acquired", "stage_end"):
                events.append(e)
    videos = [str(p.relative_to(home)) for p in (home / "outbox").rglob("*.mp4") if p.stat().st_mtime >= t0]
    faults = faults_of(code, events, videos, check(home))
    report = {"started": began, "seconds": round(time.time() - t0), "faults": faults, "videos": videos,
              "stages": [e["data"] for e in events if e["event"] == "stage_end"]}
    (home / "logs" / "bench-proof.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print("\n".join(f"FAIL: {f}" for f in faults) or f"PASS in {report['seconds']} s: {videos[0]}")
    return 1 if faults else 0


def up(home: Path, wait_s: float = 90) -> None:
    """Start the engine with its dashboard and wait until it answers."""
    source = Path(marker(home)["source"])
    free_card(source)
    if answers(SUPERVISOR_PORT):
        return
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen(
        [python_of(home, "ns_supervisor"), "-m", "ns_supervisor.app"], env=bench_env(home, source), cwd=home,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags,
    )
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        if answers(SUPERVISOR_PORT):
            return
        time.sleep(0.5)
    raise BenchError(f"the bench engine did not answer within {wait_s:.0f} s; see {home / 'logs'}")


def down(home: Path) -> int:
    """`ns stop` of the bench: its engine, its services and nothing else."""
    source = Path(marker(home)["source"])
    return subprocess.run(
        [python_of(home, "ns_supervisor"), "-m", "ns_supervisor.cli", "stop"],
        env=bench_env(home, source), cwd=home, check=False,
    ).returncode


def check(home: Path) -> list[str]:
    """What changed in the install since the bench was made."""
    source = Path(marker(home)["source"])
    return changed(json.loads((home / SNAPSHOT).read_text(encoding="utf-8")), snapshot(source))


def remove(home: Path) -> None:
    """Stop the bench and delete its folder (hard links: the install keeps every file)."""
    marker(home)
    if down(home) != 0:
        raise BenchError(f"the bench at {home} did not stop, so nothing was deleted")
    shutil.rmtree(home)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="dev/bench.py", description="Real GPU bench beside an install")
    ap.add_argument("action", choices=("make", "up", "run", "prove", "down", "check", "remove"))
    ap.add_argument("--home", type=Path, default=Path("C:/Nightshift-bench"))
    ap.add_argument("--source", type=Path, help="make: the install whose models are used")
    ap.add_argument("--story", type=Path, help="prove: a text file to tell instead of the fixed story")
    ap.add_argument("--real-footage", action="store_true", help="make: search and download stock footage")
    ap.add_argument("args", nargs="*", help="run: the module and its arguments, after --")
    a = ap.parse_args(argv)
    home = a.home.resolve()
    try:
        if a.action == "make":
            if a.source is None:
                raise BenchError("make needs --source, the folder of the install")
            make(a.source, home, real_footage=a.real_footage)
        elif a.action == "up":
            up(home)
        elif a.action == "run":
            if not a.args:
                raise BenchError("run needs a module after --, for example: -- ns_studio.cli status")
            return run_module(home, a.args)
        elif a.action == "prove":
            return prove(home, a.story)
        elif a.action == "down":
            return down(home)
        elif a.action == "check":
            lines = check(home)
            print("\n".join(lines) if lines else "the install is unchanged")
            return 1 if lines else 0
        else:
            remove(home)
    except BenchError as e:
        print(f"bench: {e}", file=sys.stderr)
        return 2
    print(f"bench: {a.action} done ({home})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
