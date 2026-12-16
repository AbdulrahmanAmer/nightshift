"""T15b (10b-09, 10b-10, 10b-11, 10b-12): four small launcher faults, each run for real.

* 10b-10: the Studio launcher split a typed command on spaces, so a quoted title or a path with spaces broke.
* 10b-12: the window host took its home from NIGHTSHIFT_HOME alone, so a stale variable sent its run file to
  another install, where Stop All does not look.
* 10b-09: the window closed itself 15 s after its dashboard stopped answering, although the engine behind it
  was fine and only busy.
* 10b-11: the PC check asked ten sites one after the other, each for up to 10 s.
Executables the scripts start are compiled for the test, so they see real arguments and real exit codes.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from ns_supervisor import pwsh

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = ROOT / "launchers"
pytestmark = pytest.mark.skipif(pwsh.find_powershell() is None, reason="powershell not on PATH")

#: Prints each argument it got in brackets, one per line (a stand-in for `studio.exe`).
ECHO_ARGS = (
    "public static class P { public static int Main(string[] a) {"
    " foreach (string s in a) { System.Console.WriteLine(\"ARG[\" + s + \"]\"); } return 0; } }"
)


def compile_exe(dest: Path, source: str) -> Path:
    ps = pwsh.find_powershell()
    assert ps is not None
    built = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command",
         f"Add-Type -TypeDefinition '{source}' -OutputAssembly '{dest}' -OutputType ConsoleApplication"],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert built.returncode == 0 and dest.is_file(), built.stdout + built.stderr
    return dest


def make_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "app" / "launchers").mkdir(parents=True)
    for f in LAUNCHERS.glob("*.ps1"):
        shutil.copy(f, home / "app" / "launchers" / f.name)
    (home / "config").mkdir()
    (home / "config" / "runtime.json").write_text("{}", encoding="utf-8")
    return home


def run_script(home: Path, script: str, *, stdin: str = "\n", **env: str) -> subprocess.CompletedProcess[str]:
    ps = pwsh.find_powershell()
    assert ps is not None
    return subprocess.run(
        [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(home / "app" / "launchers" / script)],
        input=stdin, capture_output=True, text=True, timeout=120, check=False, cwd=home,
        env={**os.environ, "NIGHTSHIFT_HOME": str(home), **env},
    )


def snippet(home: Path, body: str, **env: str) -> subprocess.CompletedProcess[str]:
    common = home / "app" / "launchers" / "_common.ps1"
    return pwsh.run_powershell(
        f". '{common}'\n{body}\n", env_extra={"NIGHTSHIFT_HOME": str(home), **env}, timeout_s=90
    )


# ------------------------------------------------------------------------------------------- 10b-10
@pytest.mark.parametrize(("line", "words"), [
    ("run --format shorts_only --count 1", ["run", "--format", "shorts_only", "--count", "1"]),
    ('run --title "My great story" --count 2', ["run", "--title", "My great story", "--count", "2"]),
    ('run --title "Two  spaces and\ttab"', ["run", "--title", "Two  spaces and\ttab"]),
    ('import "C:\\Program Files\\Clips\\a b.mp4"', ["import", "C:\\Program Files\\Clips\\a b.mp4"]),
    ("  status  ", ["status"]),
])
def test_a_typed_command_is_split_by_windows_rules(tmp_path: Path, line: str, words: list[str]) -> None:
    home = make_home(tmp_path)
    r = snippet(home, "Split-NsCommandLine $env:NS_LINE | ForEach-Object { 'W[' + $_ + ']' }", NS_LINE=line)
    assert r.returncode == 0, r.stdout + r.stderr
    assert [x for x in r.stdout.splitlines() if x] == [f"W[{w}]" for w in words], r.stdout + r.stderr


def test_an_empty_line_gives_no_arguments(tmp_path: Path) -> None:
    home = make_home(tmp_path)
    r = snippet(home, "'N=' + @(Split-NsCommandLine '   ').Count")
    assert r.stdout.strip() == "N=0", r.stdout + r.stderr


def test_the_studio_launcher_passes_a_quoted_title_as_typed(tmp_path: Path) -> None:
    """Windows PowerShell 5.1 joins the split words back into one command line, which hid most of the fault:
    what is lost is the spacing inside the quotes (a run of spaces or a tab became one space)."""
    home = make_home(tmp_path)
    scripts = home / "venvs" / "studio" / "Scripts"
    scripts.mkdir(parents=True)
    compile_exe(scripts / "studio.exe", ECHO_ARGS)
    r = run_script(home, "nightshift-studio.ps1", stdin='run --title "My  great   story" --count 1\n\n')
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith("ARG[")]
    # (the first run of the tool is `status`, the second the typed command)
    expected = ["ARG[status]", "ARG[run]", "ARG[--title]", "ARG[My  great   story]", "ARG[--count]", "ARG[1]"]
    assert lines == expected, lines


# ------------------------------------------------------------------------------------------- 10b-12
def test_the_host_takes_its_home_from_the_install_it_is_in_not_from_a_stale_variable(tmp_path: Path) -> None:
    home = make_home(tmp_path)
    stale = tmp_path / "other-install"
    (stale / "config").mkdir(parents=True)
    (stale / "config" / "runtime.json").write_text("{}", encoding="utf-8")
    text = (LAUNCHERS / "nightshift-host.ps1").read_text(encoding="ascii")
    body = text[text.index("function Get-HostHome"):]
    body = body[: body.index("\n}\n") + 3]
    assert "Get-NsHome" in body and "return $env:NIGHTSHIFT_HOME" not in body, body
    r = snippet(home, "Write-Output ('HOME=' + (Get-NsHome))", NIGHTSHIFT_HOME=str(stale))
    assert f"HOME={home}" in r.stdout, r.stdout + r.stderr          # what Get-HostHome now returns


# ------------------------------------------------------------------------------------------- 10b-09
@pytest.mark.parametrize(("engine", "limit"), [("$true", 24), ("$false", 3)])
def test_a_silent_dashboard_closes_the_window_late_when_the_engine_still_answers(
    tmp_path: Path, engine: str, limit: int
) -> None:
    home = make_home(tmp_path)
    r = snippet(home, f"Write-Output ('L=' + (Get-NsHostMissLimit -EngineAnswers {engine}))")
    assert r.stdout.strip() == f"L={limit}", r.stdout + r.stderr


def test_the_host_asks_the_engine_before_it_closes_the_window(tmp_path: Path) -> None:
    text = (LAUNCHERS / "nightshift-host.ps1").read_text(encoding="ascii")
    tick = text[text.index("$script:serverTimer.add_Tick"):]
    tick = tick[: tick.index("$script:serverTimer.Start()")]
    assert "Get-NsHostMissLimit -EngineAnswers (Test-NsSupervisor)" in tick
    assert tick.index("Get-NsHostMissLimit") < tick.index("$script:win.Close()")
    assert "$ServerMissLimit = 3" in text and "$ServerBusyMissLimit = 24" in text


# ------------------------------------------------------------------------------------------- 10b-11
LOAD_PROBE = r"""
$errs = $null; $tokens = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:NS_STAGE1, [ref]$tokens, [ref]$errs)
$kind = [System.Management.Automation.Language.FunctionDefinitionAst]
$defs = @($ast.FindAll({ param($n) $n -is $kind -and $n.Name -eq 'Get-UnreachableHosts' }, $true))
if ($defs.Count -ne 1) { Write-Output 'MISSING FUNCTION'; exit 9 }
. ([scriptblock]::Create($defs[0].Extent.Text))
"""


class Site:
    """A local web server that answers `status` to every request."""

    def __init__(self, status: int) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:  # noqa: N802
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class BlackHole:
    """Accepts connections and never answers (a network that swallows the request)."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/"
        self.held: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        try:
            while True:
                conn, _ = self.sock.accept()
                self.held.append(conn)
        except OSError:
            return

    def close(self) -> None:
        for c in self.held:
            c.close()
        self.sock.close()


@pytest.fixture
def sites() -> Iterator[dict[str, str]]:
    ok, missing = Site(200), Site(404)
    holes = [BlackHole() for _ in range(3)]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{s.getsockname()[1]}/"
    yield {"ok": ok.url, "missing": missing.url, "hole1": holes[0].url, "hole2": holes[1].url,
           "hole3": holes[2].url, "closed": closed}
    ok.close()
    missing.close()
    for h in holes:
        h.close()


def test_the_pc_check_asks_every_site_at_once_and_waits_one_deadline(sites: dict[str, str]) -> None:
    urls = [sites[k] for k in ("ok", "missing", "hole1", "hole2", "hole3", "closed")]
    started = time.monotonic()
    out = pwsh.run_powershell(
        LOAD_PROBE
        + "Get-UnreachableHosts -Urls $env:NS_URLS.Split(',') -TimeoutSec 4 | ForEach-Object { 'U=' + $_ }",
        env_extra={"NS_STAGE1": str(ROOT / "installer" / "stage1.ps1"), "NS_URLS": ",".join(urls)},
        timeout_s=90,
    )
    took = time.monotonic() - started
    assert "MISSING" not in out.stdout, out.stdout + out.stderr
    got = sorted(ln for ln in out.stdout.splitlines() if ln.startswith("U="))
    # the sites that answered (a 404 is an answer) are reachable; the three that swallow the request and the
    # closed port are not. All of them share ports on 127.0.0.1, so the host name alone is not told apart:
    assert len(got) == 4 and set(got) == {"U=127.0.0.1"}, got
    assert took < 14, f"the sites were asked one after the other ({took:.0f} s)"


def test_the_probe_of_stage_one_calls_the_parallel_check_not_one_site_after_the_other() -> None:
    text = (ROOT / "installer" / "stage1.ps1").read_text(encoding="ascii")
    assert "Get-UnreachableHosts -Urls" in text
    assert "-Method Head -UseBasicParsing -TimeoutSec 10" not in text
