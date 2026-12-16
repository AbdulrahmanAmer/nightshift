"""C1: installer/uninstall.ps1 against a temporary home folder (system integration skipped)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNINSTALL = ROOT / "installer" / "uninstall.ps1"
PS = shutil.which("powershell") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(PS is None, reason="PowerShell not available")

ALL_DIRS = ["venvs", "bin", "run", "models", "outbox", "rejected", "data", "imports", "cache"]
ALL_DIRS += ["config", "logs", "stories", "state", "tmp"]


def _make_home(tmp_path: Path) -> Path:
    home = tmp_path / "ns-home"
    for d in ALL_DIRS:
        (home / d).mkdir(parents=True)
        (home / d / "keep.txt").write_text(d, encoding="utf-8")
    return home


def _run(home: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "NIGHTSHIFT_HOME"}
    env["NS_NONINTERACTIVE"] = "1"
    cmd = [str(PS), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(UNINSTALL)]
    cmd += ["-HomeDir", str(home)]
    cmd.extend(extra)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=300, env=env)


def _present(home: Path) -> set[str]:
    return {d for d in ALL_DIRS if (home / d).exists()}


def test_dry_run_deletes_nothing_and_lists_actions(tmp_path: Path):
    home = _make_home(tmp_path)
    # the PC is described (its task, its variable, its toast key) and the Desktop is a folder here: the dry
    # run reads nothing of this PC, and what it lists does not depend on what this PC holds
    machine = tmp_path / "machine.json"
    machine.write_text(json.dumps({"task": None, "userHome": str(home), "toastKey": False}), encoding="utf-8")
    (tmp_path / "desktop").mkdir()
    described = ("-StateFile", str(machine), "-DesktopDir", str(tmp_path / "desktop"))
    proc = _run(home, "-DryRun", "-DeleteModels", "-DeleteData", *described)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _present(home) == set(ALL_DIRS)
    assert "[dry-run] delete folder" in proc.stdout and "venvs" in proc.stdout
    assert "[dry-run] remove user environment variable NIGHTSHIFT_HOME" in proc.stdout
    assert "models" in proc.stdout and "outbox" in proc.stdout


def test_default_removes_venvs_bin_and_run_only(tmp_path: Path):
    home = _make_home(tmp_path)
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _present(home) == set(ALL_DIRS) - {"venvs", "bin", "run", "state", "tmp"}
    assert "Kept in" in proc.stdout and "models" in proc.stdout and "stories" in proc.stdout


def test_second_run_is_idempotent(tmp_path: Path):
    home = _make_home(tmp_path)
    assert _run(home, "-SkipSystem").returncode == 0
    again = _run(home, "-SkipSystem")
    assert again.returncode == 0, again.stdout + again.stderr
    assert _present(home) == set(ALL_DIRS) - {"venvs", "bin", "run", "state", "tmp"}


def test_delete_models_only(tmp_path: Path):
    home = _make_home(tmp_path)
    assert _run(home, "-SkipSystem", "-DeleteModels").returncode == 0
    assert _present(home) == set(ALL_DIRS) - {"venvs", "bin", "run", "models", "state", "tmp"}


def test_delete_data_only(tmp_path: Path):
    home = _make_home(tmp_path)
    assert _run(home, "-SkipSystem", "-DeleteData").returncode == 0
    gone = {"venvs", "bin", "run", "outbox", "rejected", "data", "imports", "cache"}
    gone |= {"state", "tmp"}                  # `stories` stays: it is not "videos and history" (10b-08)
    assert _present(home) == set(ALL_DIRS) - gone


def test_missing_home_is_not_an_error(tmp_path: Path):
    proc = _run(tmp_path / "does-not-exist", "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Nothing was kept" in proc.stdout


def _with_updater_copy(home: Path) -> Path:
    copy = home / "run" / "updater" / "venv-20261103-030000" / "Scripts"
    copy.mkdir(parents=True)
    (copy / "python.exe").write_bytes(b"x" * 1000)
    (home / "run" / "apphost-setup.json").write_text('{"pid": 1}', encoding="utf-8")
    return home / "run" / "updater"


def test_uninstall_removes_the_updaters_private_venv_copy_and_says_so(tmp_path: Path):
    home = _make_home(tmp_path)
    updater = _with_updater_copy(home)
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not updater.exists() and not (home / "run").exists()
    assert "removing" in proc.stdout and str(home / "run" / "updater") in proc.stdout  # the report lists it
    assert str(home / "run") in proc.stdout


def test_the_dry_run_lists_the_run_folder(tmp_path: Path):
    home = _make_home(tmp_path)
    updater = _with_updater_copy(home)
    proc = _run(home, "-SkipSystem", "-DryRun")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert updater.exists()
    assert f"[dry-run] delete folder {updater}" in proc.stdout
    assert f"[dry-run] delete folder {home / 'run'}" in proc.stdout


def test_with_keepbin_the_copy_goes_now_and_the_pid_files_wait_for_the_window(tmp_path: Path):
    """The setup window reads run/apphost-setup.json when the script ends; the deferred script removes run."""
    home = _make_home(tmp_path)
    updater = _with_updater_copy(home)
    proc = _run(home, "-SkipSystem", "-KeepBin")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not updater.exists()                                   # the 150-300 MB are gone at once
    assert (home / "run" / "apphost-setup.json").is_file() and (home / "bin").exists()
    assert "bin and run are removed when the uninstall window closes" in proc.stdout


def _with_program_folders(home: Path) -> list[Path]:
    folders = [home / "app", home / "app.new", home / "app.prev"]
    for f in folders:
        (f / "installer").mkdir(parents=True)
        (f / "VERSION").write_text("0.1.5", encoding="utf-8")
    return folders


def test_the_console_uninstall_removes_the_program_folder_and_the_update_swap_folders(tmp_path: Path):
    home = _make_home(tmp_path)
    folders = _with_program_folders(home)
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any(f.exists() for f in folders)
    assert _present(home) == set(ALL_DIRS) - {"venvs", "bin", "run", "state", "tmp"}


def test_the_console_uninstall_removes_what_an_interrupted_rollback_left_and_the_shortcut_script(
    tmp_path: Path,
):
    """Card 206-carried: app.swap, every app.swap-left-<stamp> and <home>/nightshift-launch.ps1 go too."""
    home = _make_home(tmp_path)
    left = [home / "app.swap", home / "app.swap-left-20261110-0312", home / "app.swap-left-20261110-0312-2"]
    for f in left:
        (f / "ns_common").mkdir(parents=True)
        (f / "VERSION").write_text("0.1.15", encoding="utf-8")
    stub = home / "nightshift-launch.ps1"
    stub.write_text("# stub", encoding="ascii")
    dry = _run(home, "-SkipSystem", "-DryRun")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert all(f"[dry-run] delete folder {f}" in dry.stdout for f in [*left, stub]) and stub.exists()
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any(f.exists() for f in [*left, stub])


def test_the_console_uninstall_removes_the_settings_copy_an_update_keeps_beside_app_prev(tmp_path: Path):
    """F-10a: app.prev-config.zip holds the owner's settings files; it goes with the program backup."""
    home = _make_home(tmp_path)
    folders = _with_program_folders(home)
    copy = home / "app.prev-config.zip"
    copy.write_bytes(b"PK")
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not copy.exists() and not any(f.exists() for f in folders)


def test_the_dry_run_lists_the_program_folders(tmp_path: Path):
    home = _make_home(tmp_path)
    folders = _with_program_folders(home)
    proc = _run(home, "-SkipSystem", "-DryRun")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert all(f.exists() for f in folders)
    assert all(f"[dry-run] delete folder {f}" in proc.stdout for f in folders)


def test_with_keepbin_the_program_folder_stays_for_the_windows_deferred_cleanup(tmp_path: Path):
    # the setup window runs from <home>\app, so it can only be removed after the window has gone
    home = _make_home(tmp_path)
    folders = _with_program_folders(home)
    proc = _run(home, "-SkipSystem", "-KeepBin")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert all(f.exists() for f in folders)


def _path_probe(
    tmp_path: Path, home: Path, start: str, dry: bool = False, *, kind: str = "ExpandString",
    directory: Path | None = None,
) -> list[str]:
    """Run Remove-UserPathEntry (cut out of uninstall.ps1) against a stand-in for the user's Environment key:
    an object with GetValue, GetValueKind, SetValue and Close that keeps the value and its kind in memory. The
    registry of this PC is never opened (card FN-3; before it, these probes wrote a scratch key below HKCU).
    `directory`: the entry to remove (default: the FFmpeg fallback's)."""
    probe = tmp_path / "path-probe.ps1"
    wanted = directory or home / "bin" / "ffmpeg"
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "Set-StrictMode -Version Latest",
        f"$script:IsDry = ${'true' if dry else 'false'}",
        "function Show-Action { param([string]$Text) Write-Host \"[dry-run] $Text\" }",
        f"$text = Get-Content -LiteralPath '{UNINSTALL}' -Raw",
        "$start = $text.IndexOf('function Remove-UserPathEntry')",
        "$end = $text.IndexOf('# ---- where is the install')",
        "Invoke-Expression $text.Substring($start, $end - $start)",
        "$store = @{ value = [string]$env:NS_PROBE_PATH; kind = [string]$env:NS_PROBE_KIND; writes = 0 }",
        "$k = New-Object psobject",
        "$k | Add-Member ScriptMethod GetValue { param($n, $d, $o) $store.value }",
        "$k | Add-Member ScriptMethod GetValueKind { param($n) "
        "[Microsoft.Win32.RegistryValueKind]$store.kind }",
        "$k | Add-Member ScriptMethod SetValue { param($n, $v, $t) "
        "$store.value = $v; $store.kind = [string]$t; $store.writes++ }",
        "$k | Add-Member ScriptMethod Close { }",
        "$r = Remove-UserPathEntry -Directory $env:NS_PROBE_DIR -Key $k",
        "'result=' + $r",
        "'path=' + $store.value",
        "'kind=' + $store.kind",
        "'writes=' + $store.writes",
    ]
    probe.write_text("\n".join(lines) + "\n", encoding="utf-8")
    env = {**os.environ, "NS_PROBE_PATH": start, "NS_PROBE_KIND": kind, "NS_PROBE_DIR": str(wanted)}
    proc = subprocess.run([str(PS), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
                          capture_output=True, text=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout.splitlines()


def test_uninstall_takes_the_ffmpeg_fallback_out_of_the_user_path(tmp_path: Path):
    home = tmp_path / "ns-home"
    ffmpeg = home / "bin" / "ffmpeg"
    start = rf"C:\Tools;%SystemRoot%\system32;{ffmpeg};C:\Other"
    out = _path_probe(tmp_path, home, start)
    assert "result=True" in out
    assert r"path=C:\Tools;%SystemRoot%\system32;C:\Other" in out     # %SystemRoot% is not expanded
    assert "kind=ExpandString" in out                                  # and the registry kind is kept


def test_uninstall_leaves_a_user_path_alone_that_has_no_such_entry(tmp_path: Path):
    home = tmp_path / "ns-home"
    start = rf"C:\Tools;{home}\bin\ffmpeg-other;C:\Other"
    out = _path_probe(tmp_path, home, start)
    assert "result=False" in out and f"path={start}" in out


def test_the_entry_matches_without_regard_to_case_or_a_trailing_backslash(tmp_path: Path):
    home = tmp_path / "ns-home"
    entry = str(home / "bin" / "ffmpeg").upper() + chr(92)
    out = _path_probe(tmp_path, home, rf"C:\Tools;{entry}")
    assert "result=True" in out and r"path=C:\Tools" in out


def test_the_dry_run_names_the_path_entry_and_changes_nothing(tmp_path: Path):
    home = tmp_path / "ns-home"
    start = rf"C:\Tools;{home}\bin\ffmpeg"
    out = _path_probe(tmp_path, home, start, dry=True)
    assert rf"[dry-run] remove {home}\bin\ffmpeg from the user PATH" in out
    assert f"path={start}" in out


def test_delete_data_keeps_the_stories_and_removes_the_internal_folders(tmp_path: Path):
    """The first dev-mode uninstall left state and tmp under the install folder. Ticking "delete my data" never
    deletes the owner's written stories (10b-08): both uninstall paths keep them, and the script says so."""
    home = _make_home(tmp_path)
    proc = _run(home, "-SkipSystem", "-DeleteData")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _present(home) == {"models", "config", "logs", "stories"}
    assert (home / "stories" / "keep.txt").read_text(encoding="utf-8") == "stories"
    kept_line = next(line for line in proc.stdout.splitlines() if line.startswith("Kept in"))
    assert "stories" in kept_line


def test_the_script_and_the_window_delete_the_same_data_folders(tmp_path: Path):
    """10b-08: one list. The window's `DATA_DIRS` (its sizes, its result) is the script's `-DeleteData` list."""
    import re

    from installer.stage2.web import uninstall

    script = UNINSTALL.read_text(encoding="utf-8")
    block = script[script.index("if ($wipeData) {"):]
    listed = re.search(r"foreach \(\$d in @\(([^)]*)\)\)", block)
    assert listed is not None
    in_script = tuple(re.findall(r"'([a-z]+)'", listed.group(1)))
    assert in_script == uninstall.DATA_DIRS
    assert "stories" not in in_script and "stories" not in uninstall.DATA_DIRS


def test_uninstall_removes_the_secrets_file(tmp_path: Path):
    home = _make_home(tmp_path)
    (home / "config" / "secrets.dpapi").write_text("{}", encoding="utf-8")
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (home / "config" / "secrets.dpapi").exists() and (home / "config").exists()


def test_uninstall_removes_the_wizard_flags_but_keeps_the_choices(tmp_path: Path):
    """D-15: wizard_flags.json kept ``venvs_installed`` and ``smoke: passed`` of the install that was removed,
    so the next setup skipped its venvs and its smoke test. The flags go with the install they describe."""
    home = _make_home(tmp_path)
    flags = {"venvs_installed": True, "smoke": "passed", "smoke_version": "0.1.12", "_install": "2026-11-09"}
    (home / "config" / "wizard_flags.json").write_text(json.dumps(flags), encoding="utf-8")
    (home / "config" / "answers.json").write_text("{}", encoding="utf-8")
    (home / "config" / "runtime.json").write_text("{}", encoding="utf-8")
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (home / "config" / "wizard_flags.json").exists()
    assert "wizard_flags.json" in proc.stdout
    for kept in ("answers.json", "runtime.json"):
        assert (home / "config" / kept).exists(), kept


def test_the_dry_run_names_the_wizard_flags_and_keeps_them(tmp_path: Path):
    home = _make_home(tmp_path)
    flag_file = home / "config" / "wizard_flags.json"
    flag_file.write_text("{}", encoding="utf-8")
    proc = _run(home, "-SkipSystem", "-DryRun")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert flag_file.exists()
    assert f"[dry-run] delete {flag_file}" in proc.stdout


def test_uninstall_removes_the_install_state_but_keeps_the_answers(tmp_path: Path):
    """A setup window over an uninstalled home showed Done (the kept install_state.json said every step was
    done) and Open dashboard failed; the state file goes, the answers and channels stay."""
    home = _make_home(tmp_path)
    (home / "config" / "install_state.json").write_text("{}", encoding="utf-8")
    (home / "config" / "install_state.json.bak").write_text("{}", encoding="utf-8")
    (home / "config" / "answers.json").write_text("{}", encoding="utf-8")
    proc = _run(home, "-SkipSystem")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (home / "config" / "install_state.json").exists()
    assert not (home / "config" / "install_state.json.bak").exists()
    assert (home / "config" / "answers.json").exists()
    assert "install_state.json" in proc.stdout
