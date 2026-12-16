"""C2 `ns update <zip> | --rollback` (spec J8, ENGINEERING 10): verified, swappable, reversible.

Order: verify VERSION + `.sha256` sidecar (`NS-E701`, nothing touched) and, once this version trusts a
release key, the signature in `<zip>.sig` (`NS-E707`, nothing touched; `_check_package`, card
update-signing) -> stop the engine -> the zip is still the file that was checked -> extract to
`<app>.new` -> carry over `.git`, `config`, `answers.json` and untracked data -> copy the settings files
(`config_snapshot`, F-10a; `NS-E702` and nothing changed when that cannot be done) -> swap with
`<app>.prev` -> the venvs are filled again (`resync_venvs`) -> `ns verify --quick` -> re-register the
scheduled task. Any failure after the swap restores `<app>.prev` and the settings files, and raises `NS-E702`.

The venvs get the packages the new program's `uv.lock` pins (P29a, `installer.stage2.web.deplock`). A package
whose lock is missing or was not made for its `pyproject.toml` is refused with `NS-E124` before the swap
(nothing changed); `ns update --rollback` refuses the same way before it writes its record. A program from
before the lock (0.1.14, the 0.1.15 candidates up to rc3) has no lock and is filled its own way.

`--rollback` swaps `<app>` and `<app>.prev` and puts the settings copy back with the program: the older
version gets the files it wrote, not the ones a newer version saved with fields the older one rejects.
Without a usable copy (an update made by an updater older than 0.1.15 whose first start could not take one,
a copy missing or damaged) it takes out of the settings files every setting the older version does not know
(`ns_common.config_compat`, F-10c: the settings added since 0.1.14) and says which; a file it could not change
is named, as one the older version may refuse. The settings are made ready BEFORE the older program is put in
place, after a record of the rollback is written, so an interrupted rollback never leaves the program in
`<app>` with settings it cannot load (`ns_common.rollback_intent`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

import psutil
import yaml

# (imported here, never inside a function: after the swap `<app>` holds another release's files, and an
# import made then would load that release's module into this updater)
from installer.stage2 import shortcut_owner
from installer.stage2.web import deplock, filesdir, uvpin, venvrepair
from ns_common import (
    __version__,
    config_compat,
    config_snapshot,
    first_start,
    rollback_intent,
    sigcheck,
)
from ns_common.atomic import read_text_retry, write_text_atomic
from ns_common.devmode import is_dev
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import Channel, InstallState, Runtime
from ns_common.paths import Paths
from ns_common.uv import find_uv, home_uv, uv_env
from ns_common.venv_extras import DEV_VENV_EXTRAS, NO_DEPS, VENV_EXTRAS, extras_suffix
from ns_supervisor import check_names as names
from ns_supervisor import modelswap, releases, stopping, update_job
from ns_supervisor.childenv import child_env, window_flags

PRESERVE = (".git", "config", "answers.json")
RELEASE_NOTES_MAX = 20000       # keeps the dashboard's state file small whatever a changelog holds
RENAME_TRIES = 20
RENAME_PAUSE_S = 1.0
BUSY_HINT = (
    "another program still has the Nightshift folder open (a Dashboard, Studio or terminal window?). "
    "Close those windows and run the update again; your previous version is still in place."
)
RESTORE_HINT = (
    "the previous version could not be put back because another program still has the Nightshift "
    "folder open. "
    "Close every Nightshift window, then run `ns update --rollback` (the previous version is in the folder "
    "ending in .prev)."
)
#: Written into a complete program folder (appcopy.MARKER): INSTALL.cmd trusts <home>\app only with it.
APP_MARKER = ".ns-app.done"
UPDATE_VENVS = ("studio", "supervisor", "tts")      # extras: ns_common.venv_extras (shared with setup)
#: Console scripts the app installs into every venv (`[project.scripts]`). A running copy cannot be replaced.
ENTRY_EXES = ("ns.exe", "studio.exe")
OLD_SUFFIX = ".old"
NO_GIT_HINT = (
    "Git is not installed, and `ns update --git` needs it. Install Git for this "
    "(https://git-scm.com/download/win), or update without it: `ns update --github`, or the Update "
    "shortcut with a Nightshift-Update zip."
)
NOTHING_CHANGED = "Nothing was changed: the program and your settings are as they were."
#: A rollback refused over the previous program's lock: said after any note about an earlier, interrupted one.
ROLLBACK_NOT_STARTED = (
    "ns update --rollback did not start: the program, your settings and the Python environments are as they "
    "were. To go back to that version, run INSTALL.cmd from its zip and choose the same folder."
)
#: How a result names a program whose VERSION file is missing or empty (`config_snapshot.program_version`
#: answers `-`): never the version of the code that happens to run the rollback.
UNKNOWN_VERSION = "unknown version"
#: The way out when there is no program folder: no Nightshift command can start then (every venv is an
#: editable install of it), so this is only read by someone running the code from elsewhere.
NO_APP_HINT = (
    "Run INSTALL.cmd from the Nightshift zip (choose the same folder): it puts the program folder back."
)
SETTINGS_REFUSED = (
    f"{NOTHING_CHANGED} Close programs that use the "
    "Nightshift folder, make room on the disk if it is full, and run the update again."
)
GIT_NO_COPY_NOTE = "no settings copy kept for ns update --rollback (a git install has no program backup)"
SETTINGS_BACKUP_HINT = (
    "If Nightshift does not start, restore a backup of your settings: ns restore <backup.zip> --all."
)


#: D-39. After the engine was stopped, how long an update waits for every program that runs from this
#: install's Python environments to end before it refuses (NS-E706): an engine process still exiting ends
#: within seconds; a Studio window, a terminal command or a Python prompt does not, and is named.
HOLDER_WAIT_S = 60.0
#: D-46 review note: when one of Nightshift's own processes could not be ended it keeps the engine's lock, so
#: no shortcut can start Nightshift until it is gone; only a restart of the PC ends it.
OWN_STUCK_WAY_OUT = (
    "Nightshift cannot start again while it runs: restart the PC, then open Nightshift and run the update "
    "again."
)
#: A venv whose refresh failed on a file in use is tried SYNC_TRIES times, SYNC_PAUSE_S apart (the holder
#: check ran before, so this is a program started since); then the update stops and says what is left.
SYNC_TRIES = 3
SYNC_PAUSE_S = 10.0
HELD_SIGNS = ("os error 32", "os error 5", "being used by another process", "access is denied")
WAITING_FOR_PROGRAMS = (
    "Nightshift is stopped; waiting until no program runs from its Python environments any more (a Studio "
    "window, a terminal command, a Python prompt)."
)
#: Every way out below is typed into the program that is in `<app>` at that moment: all venvs are editable
#: installs of `<app>`, so after a rollback `ns` is the OLDER version's code. From 0.1.14 to 0.1.15-rc3 a
#: terminal `ns update` without `--detach` is D-39 itself (it holds its own ns.exe, fails in the re-sync and
#: says "rolled back"), so the commands named are the `--detach` forms, which work in every version that has
#: the flag (`takes_detach` reads the program on disk); a program without it gets INSTALL.cmd.
DETACH_RESULT = (
    "It returns at once; the result is the last line of the log it names (and the entry with that log in "
    "run/update_state.json)."
)
SWAP_STOPPED = (
    "The update to {new} stopped while it was swapping the program folders. If Nightshift does not open "
    "because the program folder is missing, run INSTALL.cmd from the Nightshift {old} zip (or a newer one) "
    "and choose this folder."
)
SYNC_STOPPED = (
    "The update to {new} stopped after {new}'s program was put in place, while it was refreshing or "
    "checking the Python environments. To fill every environment: "
)
RESTORE_STOPPED = (
    "The update to {new} failed, and its process stopped while it was putting {old} back. Open Nightshift "
    "from a Desktop shortcut; if it does not open, run INSTALL.cmd from the Nightshift {old} zip (or a newer "
    "one) and choose this folder."
)
ROLLBACK_PREPARE_STOPPED = (
    "The rollback stopped before the program was changed. Open Nightshift: it puts your settings back."
)
ROLLBACK_SWAP_STOPPED = (
    "The rollback stopped while it was swapping the program folders. Open Nightshift from a Desktop "
    "shortcut: the program in place starts with settings it can read, and a version from 0.1.15 on finishes "
    "or undoes the rollback at its start. If the shortcut says the program folder is missing, run "
    "INSTALL.cmd from the Nightshift zip (this version or newer) and choose this folder, then open "
    "Nightshift."
)
ROLLBACK_SYNC_STOPPED = (
    "The rollback to {old} stopped while it was refreshing the Python environments: {old}'s program is in "
    "place, and the environments may still hold {new}'s packages. To finish it: "
)


@dataclass
class UpdateEnv:
    """Side effects of an update; replaced in tests."""

    stop: Callable[[], None]
    sync: Callable[[Path], None]
    verify: Callable[[Path], bool]
    reregister: Callable[[Path], list[str]]
    untracked: Callable[[Path], list[str]] = field(default=lambda app: git_untracked(app))
    #: Called before a rollback renames folders: waits until the processes `verify` started have exited.
    settle: Callable[[], object] = field(default=lambda: None)
    #: The bound of the wait for programs that run from the Python environments (`wait_no_holders`).
    holder_wait_s: float = HOLDER_WAIT_S
    #: Where a progress line of the waits goes (the worker's log, which its progress window shows).
    say: Callable[[str], None] = field(default=lambda line: None)
    #: The pause before the check is run again because other programs held the card's memory (`_check_new`).
    pause: Callable[[float], None] = time.sleep


@dataclass
class UpdateResult:
    """What changed."""

    old_version: str
    new_version: str
    notes: list[str] = field(default_factory=list)
    #: The `## [<new version>]` section of the new program's CHANGELOG.md; empty when there is none.
    release_notes: str = ""
    #: A rollback's plain sentence about the settings files (restored, which of them lost later changes, or
    #: why they could not be restored). The CLI puts it in the result line the dashboard shows.
    settings: str = ""


def note_headings(version: str) -> list[str]:
    """The changelog headings that hold a version's notes, best first: its own (`[0.1.15-rc5]`), and for a
    release candidate (`X.Y.Z-rcN`, also written `X.Y.ZrcN`) the section of the release it previews
    (`[0.1.15]`): a candidate's changelog describes it under that heading (D-53: an update to a candidate
    showed no notes). Never `[Unreleased]` and never another version's section."""
    names = [version]
    base, mark, number = version.lower().partition("rc")
    release = base.rstrip("-")
    if mark and number.isdigit() and release.count(".") == 2 and all(p.isdigit() for p in release.split(".")):
        names += [f"{release}-rc{number}", release]
    return list(dict.fromkeys(f"[{name}]" for name in names))


def release_notes(app: Path, version: str) -> str:
    """The section of `<app>/CHANGELOG.md` that holds `version`'s notes (heading line included; the first
    heading of `note_headings` that the file has), else an empty string.

    `notes` lists what an update carried over; this is what the owner wants to read afterwards, what changed.
    A missing or unreadable changelog, or one without that version, is not an error: the update worked.
    """
    version = version.strip().removeprefix("v")
    if not version:
        return ""
    try:
        text = (app / "CHANGELOG.md").read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""
    wanted = note_headings(version)
    found: dict[str, list[str]] = {}
    section: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            name = next((w for w in wanted if heading.startswith(w)), None)
            section = found.setdefault(name, []) if name is not None and name not in found else None
        if section is not None:
            section.append(line.rstrip())
    for name in wanted:
        if name in found:
            return "\n".join(found[name]).strip()[:RELEASE_NOTES_MAX]
    return ""


def sha256_file(path: Path) -> str:
    """Hex SHA256 of a file."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_sidecar(zip_path: Path) -> str | None:
    """The expected digest from `<zip>.sha256` (`<hex>  <name>` or just `<hex>`), or None."""
    side = zip_path.with_name(zip_path.name + ".sha256")
    try:
        token = side.read_text(encoding="utf-8").split()[0].lower()
    except (OSError, IndexError):
        return None
    return token if len(token) == 64 and all(c in "0123456789abcdef" for c in token) else None


#: Card update-signing: what a refusal says for each reason a package is not one a trusted key signed
#: (`sigcheck.BadSignature.kind`): which it is, that nothing was changed, and what to download. `{zip}` is
#: the package's file name, `{sig}` its `.sig`, `{key}` the key id the `.sig` names.
_THREE = "the .zip, .sha256 and .sig of the same release from the release page"
SIGNATURE_REFUSALS: dict[str, str] = {
    "missing": (
        "{sig} is missing, so Nightshift cannot tell who made this package. Nothing was changed. Download "
        f"{_THREE}, all three, into one folder (in Settings > Updates > From a file, choose all three)."
    ),
    "unreadable": (
        "{sig} cannot be read ({why}), so Nightshift cannot tell who made this package. Nothing was "
        f"changed. Close any program that has that file open, or download {_THREE} again, all three, into "
        "one folder."
    ),
    "format": (
        "{sig} is not a Nightshift signature file, so Nightshift cannot tell who made this package. Nothing "
        f"was changed. Download {_THREE} again, all three, into one folder."
    ),
    "unknown_key": (
        "{zip} is signed with a key this version of Nightshift does not know ({key}). Nothing was changed. "
        "Do not install it; download the package from the release page again. If that one is refused too "
        "and the release notes say that the release key was replaced, update with the Setup zip of that "
        "release instead: run its INSTALL.cmd and choose this folder (it keeps your settings, models and "
        "videos)."
    ),
    "mismatch": (
        "The signature of {zip} does not match the file: it was renamed or changed after it was signed, or "
        "it is not a Nightshift release. Nothing was changed. Do not install it; download it again from the "
        "release page, with its .sha256 and .sig, and do not rename the files."
    ),
}
#: What Settings > Updates says for as long as the running version trusts no key (before the owner's one key
#: step), and the line the worker writes to the update log, once per update, when it accepts such a package.
NO_KEY_SHORT = "This version of Nightshift does not check who made an update yet"
NO_KEY_NOTE = (
    f"{NO_KEY_SHORT}: the package matches its .sha256, which shows that it arrived whole, not who made it."
)
SIGNED_NOTE = "The package is signed with a Nightshift release key this version trusts (key {key})."
CHANGED_SINCE = (
    "{zip} was changed after Nightshift checked it, so it was not installed: the program and the Python "
    "environments are as they were. Do not install that file; download the package again from the release "
    "page and run the update again."
)


@dataclass(frozen=True)
class _Checked:
    """A package that passed the check: its VERSION, member prefix and SHA256, the id of the key that
    signed it (empty: this version trusts no key yet, so only the SHA256 was checked), and the uv it pins
    (`bins.uv` of its manifest.json), read from the same bytes that were hashed (B3: never from the file
    again, which the dashboard can still replace)."""

    version: str
    prefix: str
    sha256: str
    key: str
    uv_pin: dict[str, str] = field(default_factory=dict)


def _check_package(zip_path: Path, say: Callable[[str], None] | None) -> _Checked:
    """The one check of an update package, read-only (card update-signing, G1 to G6).

    G1: the zip against the `.sha256` beside it, and its VERSION (`NS-E701`, as before). G2: the keys this
    program pins (`releases.trusted_keys`: `release_keys.TRUSTED` only, whatever the install or its
    environment says); with none the package is accepted on its SHA256 and `say`
    gets `NO_KEY_NOTE`. G3 to G5: `<zip>.sig` must be there, name a trusted key and be that key's signature
    of this file name, VERSION and SHA256 (`sigcheck.check_package`); otherwise `NS-E707` with the sentence
    of `SIGNATURE_REFUSALS`. G6: `say` gets the line that names the key. `say` is the worker's log; the
    terminal's own first check passes none, so each update says it once.

    B3 (item uv-pin-on-update): the zip is read ONCE into memory (an update zip is a few MB); the SHA256 is
    of those bytes and the uv pin is read from those bytes, so the pin is the signed one whatever happens to
    the file afterwards (the W4b re-check still guards the extraction, which reads the file again)."""
    if not zip_path.is_file():
        raise NsError("NS-E701", f"{zip_path} does not exist")
    want = read_sidecar(zip_path)
    if want is None:
        raise NsError("NS-E701", f"missing or unreadable {zip_path.name}.sha256")
    data = zip_path.read_bytes()
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise NsError("NS-E701", f"SHA256 mismatch for {zip_path.name}: expected {want[:12]}, got {got[:12]}")
    try:
        version, prefix = sigcheck.package_version(zip_path)
    except ValueError as e:
        raise NsError("NS-E701", str(e)) from e
    # (a prefix read from a file exchanged since can only miss the manifest in these bytes: no pin, no uv)
    pin = uvpin.pin_in_bytes(data, prefix)
    del data
    told = say or (lambda line: None)
    keys = releases.trusted_keys()
    if not keys:
        told(NO_KEY_NOTE)
        return _Checked(version, prefix, got, "", pin)
    try:
        key = sigcheck.check_package(zip_path, version, got, keys)
    except sigcheck.BadSignature as e:
        words = SIGNATURE_REFUSALS[e.kind].format(
            zip=zip_path.name, sig=sigcheck.sig_path(zip_path).name, key=e.key, why=e.detail
        )
        raise NsError("NS-E707", words, reason=e.kind) from e
    told(SIGNED_NOTE.format(key=key))
    return _Checked(version, prefix, got, key, pin)


def verify_package(zip_path: Path) -> tuple[str, str]:
    """Check the package before anything is started or changed: its `.sha256` and VERSION (`NS-E701`) and,
    once this program pins a release key, its signature (`NS-E707`). Returns (version, member prefix).
    The keys are the running program's own (`release_keys.TRUSTED`). See `_check_package`."""
    done = _check_package(zip_path, None)
    return done.version, done.prefix


def _still_checked(zip_path: Path, checked: _Checked) -> bool:
    """W4b: the file is still the one `_check_package` judged (same SHA256). False when it was replaced,
    changed or removed since: between the check and the extraction Nightshift is being stopped, and for
    those seconds the dashboard still takes an upload under the same name."""
    try:
        return sha256_file(zip_path) == checked.sha256
    except OSError:
        return False


def safe_extract(zip_path: Path, dest: Path, prefix: str) -> None:
    """Extract members under `prefix` into `dest`, refusing anything that would land outside it."""
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename
            if not name.startswith(prefix) or name == prefix:
                continue
            rel = PurePosixPath(name[len(prefix) :])
            if rel.is_absolute() or ".." in rel.parts or (rel.parts and ":" in rel.parts[0]):
                raise NsError("NS-E701", f"unsafe path in zip: {name}")
            target = (dest / Path(*rel.parts)).resolve()
            if root != target and root not in target.parents:
                raise NsError("NS-E701", f"unsafe path in zip: {name}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)


def git_untracked(app: Path) -> list[str]:
    """Top-level entries git does not track (ignored included); empty when git or the repo is absent."""
    git = shutil.which("git")
    if git is None or not (app / ".git").exists():
        return []
    try:
        r = subprocess.run(
            [git, "-C", str(app), "ls-files", "--others", "--directory", "--no-empty-directory"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=child_env(),
            creationflags=window_flags(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    tops = {line.strip().strip("/").split("/")[0] for line in r.stdout.splitlines() if line.strip()}
    return sorted(t for t in tops if t and t != "__pycache__")


def carry_over(old: Path, new: Path, extra: list[str]) -> list[str]:
    """Copy `.git`, `config`, `answers.json` and untracked data from the old tree into the new one."""
    carried: list[str] = []
    for name in dict.fromkeys([*PRESERVE, *extra]):
        src = old / name
        dst = new / name
        if not src.exists() or dst.exists():
            continue
        if src.is_dir():
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
        carried.append(name)
    return carried


def _sibling(app: Path, suffix: str) -> Path:
    return app.with_name(app.name + suffix)


def app_fingerprint(folder: Path) -> str:
    """Version plus short hashes of manifest.json and pyproject.toml (same text as appcopy.fingerprint and
    `config_snapshot.program_fingerprint`, which the first start compares with the settings copy)."""
    return config_snapshot.program_fingerprint(folder)


def write_app_marker(app: Path, log: NsLogger) -> None:
    """Mark `app` as a finished program folder so a later INSTALL.cmd run swaps it instead of deleting it."""
    try:
        (app / APP_MARKER).write_text(app_fingerprint(app), encoding="utf-8")
    except OSError as e:     # the update itself worked; the next INSTALL.cmd just copies the folder again
        log.warn("app_marker_failed", error=str(e))


def current_version(app: Path) -> str:
    """VERSION file of the app tree, else the package version."""
    try:
        return (app / "VERSION").read_text(encoding="utf-8").strip() or __version__
    except OSError:
        return __version__


def _shown_version(folder: Path) -> str:
    """How a result names the program in `folder`: its VERSION, `UNKNOWN_VERSION` when that is missing or
    empty (never the version of the code that runs)."""
    return UNKNOWN_VERSION if config_snapshot.program_version(folder) == "-" else current_version(folder)


def leave_app(app: Path, paths: Paths) -> None:
    """Move this process out of `app` (to the install home, else the temp dir) before it is renamed.

    Windows refuses to rename a directory that is any process's working directory (WinError 32); the
    shortcuts start `ns.exe` with `<app>` as cwd, so without this every update fails with `NS-E702`.
    """
    try:
        here = Path.cwd().resolve()
    except OSError:
        here = None
    root = app.resolve()
    if here is not None and here != root and root not in here.parents:
        return
    target = paths.home if paths.home.is_dir() else Path(tempfile.gettempdir())
    os.chdir(target)


def rename_with_retry(
    src: Path, dst: Path, *, tries: int | None = None, pause_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Rename a folder, retrying while Windows still reports it in use (WinError 32 or 5).

    Processes that were just told to stop (the engine, the dashboard service, a closing window) release the
    folder a moment later, so the first attempt can fail although nothing is wrong.
    """
    tries = RENAME_TRIES if tries is None else tries
    pause_s = RENAME_PAUSE_S if pause_s is None else pause_s
    for attempt in range(1, tries + 1):
        try:
            src.rename(dst)
            return
        except OSError:
            if attempt >= tries:
                raise
            sleep(pause_s)


def _restore(app: Path, prev: Path, log: NsLogger, settle: Callable[[], object] | None = None) -> None:
    """Put `<app>.prev` back in place of a failed new tree.

    The failure that brought us here is usually `ns verify --quick` failing: the engine it started (and its
    llama-server and TTS children) may still be exiting with the new tree open, so wait for them first and
    retry both renames like the forward swap does.
    """
    if settle is not None:
        try:
            settle()
        except Exception as e:  # waiting is best effort; the retrying renames below are the safety net
            log.warn("rollback_settle_failed", error=str(e))
    failed = _sibling(app, ".failed")
    shutil.rmtree(failed, ignore_errors=True)
    if app.exists():
        rename_with_retry(app, failed)
    rename_with_retry(prev, app)
    shutil.rmtree(failed, ignore_errors=True)
    log.warn("update_restored", app=str(app))


# --------------------------------------------------------------------------------------------------------
# the settings copy (F-10a): config_snapshot.py says what is copied and why
# --------------------------------------------------------------------------------------------------------
def _names(names: list[str]) -> str:
    return ", ".join(names) if names else "none"


@dataclass
class _UpdateCopy:
    """The settings side of an update, decided before anything is swapped."""

    files: dict[str, bytes]  # the settings files when the update started (a failed update puts these back)
    wrote: bool  # this update wrote the copy: it goes again when the update does not happen
    had_backup_copy: bool  # the copy it replaced was the one of the program backup it replaces
    notes: list[str]


def _save_settings_copy(app: Path, prev: Path, paths: Paths, log: NsLogger) -> _UpdateCopy:
    """Copy the settings files beside the program backup BEFORE anything is swapped.

    An update that could not be undone completely is not started: `NS-E702`, nothing changed, and a copy that
    is already there is left whole. A copy is written over only together with its own program (the one in
    `<app>.prev`), when it is damaged, or when it is the leaving program's own and no rollback recorded that
    its restore failed. A copy a rollback could not put back stays as the copy for the leaving program. A
    whole copy of any other program is never written over: the update goes on, keeps no copy of its own and
    says whose copy that is and where (`config_snapshot.before_update`).
    """
    zip_path = config_snapshot.path_for(app)
    leaving = app_fingerprint(app)
    backup = app_fingerprint(prev) if prev.is_dir() else None
    try:
        action, slot = config_snapshot.before_update(zip_path, leaving=leaving, backup=backup)
    except config_snapshot.SnapshotError as e:
        log.error("settings_copy_not_replaced", str(e))
        raise NsError("NS-E702", f"{e}. {NOTHING_CHANGED}") from e
    try:
        files = config_snapshot.capture(paths.config)
        if action == config_snapshot.SAVE:
            config_snapshot.save(
                zip_path, files, version=current_version(app), fingerprint=leaving, taken_by="update"
            )
    except config_snapshot.SnapshotError as e:
        log.error("settings_copy_failed", str(e))
        raise NsError(
            "NS-E702",
            f"could not save a copy of your settings files before the update ({e}). {SETTINGS_REFUSED}",
        ) from e
    kept = slot.copy
    if action == config_snapshot.KEEP and kept is not None:
        made = kept.created.replace("T", " ")
        log.warn("settings_copy_kept", copy=str(zip_path), made=made)
        note = (
            f"the settings copy for {current_version(app)} (made {made}) is kept in {zip_path} for "
            "ns update --rollback, not replaced by the settings files as they are now: the last rollback "
            "could not put it back, so those may be a newer version's"
        )
        return _UpdateCopy(files, False, False, [note])
    if action == config_snapshot.FOREIGN and kept is not None:
        note = config_snapshot.foreign_note(zip_path, kept, leaving=leaving, backup=backup)
        log.warn("settings_copy_foreign", copy=str(zip_path), belongs_to=kept.version)
        return _UpdateCopy(files, False, False, [note])
    log.info("settings_copy_saved", files=sorted(files), copy=str(zip_path))
    notes = [f"settings files saved for ns update --rollback: {_names(sorted(files))}"]
    if slot.damaged:
        notes.append(f"the damaged settings copy that was in {zip_path} was replaced ({slot.problem})")
    had_backup = kept is not None and backup is not None and kept.fingerprint == backup
    return _UpdateCopy(files, True, had_backup, notes)


def _put_settings_back(paths: Paths, files: dict[str, bytes], log: NsLogger, copy: Path | None) -> str:
    """After a failed update: the settings files as they were before it (`ns verify` ran the new version,
    which may have saved them again). `copy` is the saved zip of them, if the update saved one (a git update
    does not). Returns the sentence that goes into the error."""
    try:
        live = config_snapshot.capture(paths.config)
        # (a settings file only the failed new version made goes too: the rollback does the same)
        done = config_snapshot.restore(paths.config, files, live=live, remove_extra=True)
    except config_snapshot.SnapshotError as e:
        log.error("settings_restore_failed", str(e))
        where = (
            f" The copy made before the update is {copy} (a zip: copy the files in its config folder over "
            f"{paths.config})."
            if copy is not None
            else ""
        )
        return f" Your settings files could not be put back ({e}).{where}"
    if copy is not None:
        config_snapshot.discard(copy)       # its program backup is gone: the old program is back in place
    log.info(
        "settings_restored_after_failed_update",
        files=done.written,
        changed=done.changed,
        removed=done.removed,
    )
    return " Your settings files were put back as they were before the update."


def _read_settings_copy(
    app: Path, prev: Path
) -> tuple[config_snapshot.Snapshot | None, str, config_snapshot.Slot]:
    """The copy that belongs to the program in `prev`, else (None, why not); and what the zip holds."""
    slot = config_snapshot.look(config_snapshot.path_for(app))
    snap, problem = slot.copy, slot.problem
    if snap is None:
        why = str(problem)
        if problem is not None and problem.missing:
            why = (
                "no copy of them was saved when the version you are leaving was installed "
                "(an update made by an older updater does not save one)"
            )
        return None, why, slot
    if snap.fingerprint != app_fingerprint(prev):
        why = (
            f"the saved copy belongs to {snap.version}, "
            f"not to the program that was kept ({current_version(prev)})"
        )
        return None, why, slot
    return snap, "", slot


def _copy_left_alone(
    slot: config_snapshot.Slot, zip_path: Path, left_fingerprint: str, left_version: str
) -> str:
    """Why a rollback did not replace the copy in `zip_path` with the settings as they are now."""
    snap = slot.copy
    if snap is None:
        return (
            f"the settings copy {zip_path} could not be read and was left as it is, as it may still be "
            f"whole ({slot.problem})"
        )
    made = snap.created.replace("T", " ")
    if snap.fingerprint == left_fingerprint:  # its restore never finished: it is still that program's copy
        return (
            f"the settings copy for {left_version} (made {made}) stays in {zip_path}: ns update --rollback "
            f"again goes back to {left_version} with the settings files it wrote"
        )
    return (
        f"the settings copy in {zip_path} belongs to {snap.version} (made {made}), another program, and was "
        "left as it is: it may be the only copy of those settings files"
    )


def _live_settings(paths: Paths, log: NsLogger) -> tuple[dict[str, bytes] | None, str]:
    try:
        return config_snapshot.capture(paths.config), ""
    except config_snapshot.SnapshotError as e:
        log.warn("settings_read_failed", str(e))
        return None, str(e)


def _unreadable(config: Path, names: Iterable[str]) -> list[str]:
    """The files among `names` that the models of the RUNNING code cannot load (empty: all of them load).

    A sanity check on what was just put back: a rollback must not leave a file that the program doing the
    rollback (and so the one that rolls forward again) cannot read. It never blocks anything; it only reports.
    """
    bad: list[str] = []
    for name in names:
        if name.endswith(".bak"):
            continue
        try:
            text = config.joinpath(*name.split("/")).read_text(encoding="utf-8-sig")
            if name == "runtime.json":
                Runtime.model_validate_json(text)
            elif name == "install_state.json":
                InstallState.model_validate_json(text)
            elif name.startswith("channels/"):
                Channel.model_validate(yaml.safe_load(text))
            elif name.endswith(".json"):
                if not isinstance(json.loads(text), dict):
                    raise ValueError("not an object")
            elif not isinstance(yaml.safe_load(text), dict):
                raise ValueError("not a mapping")
        except Exception:
            bad.append(name)
    return bad


def _readable_by(config: Path, version: str, log: NsLogger) -> tuple[list[str], list[str]]:
    """Take out of every settings file the settings `version` does not know (F-10c, `config_compat`).

    The older version's models are strict: one key it never had makes it refuse the whole file, and
    runtime.json refused means it cannot start. Every file is read back afterwards and checked again. Returns
    (what was taken out, as `file (key, key)`, the files that still hold such a setting: they could not be
    written, or did not read back clean). A file that does not parse is left as it is.
    """
    dropped: list[str] = []
    failed: list[str] = []
    for name in config_snapshot.tracked_names(config):
        if config_compat.model_for(name) is None:
            continue
        path = config.joinpath(*name.split("/"))
        is_yaml = name.endswith(".yaml")
        try:
            text = read_text_retry(path, "utf-8-sig")
            data = yaml.safe_load(text) if is_yaml else json.loads(text)
        except (OSError, ValueError, yaml.YAMLError):
            continue
        keys = config_compat.for_version(name, data, version)
        if not keys:
            continue
        out = (
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
            if is_yaml
            else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        )
        try:
            write_text_atomic(path, out)
            back = read_text_retry(path, "utf-8-sig")
            again = yaml.safe_load(back) if is_yaml else json.loads(back)
        except (OSError, ValueError, yaml.YAMLError) as e:
            log.error("settings_unknown_to_older_not_removed", str(e), file=name, keys=keys)
            failed.append(name)
            continue
        if config_compat.for_version(name, again, version):  # the check: what is on disk now
            log.error("settings_unknown_to_older_not_removed", "not clean on disk", file=name, keys=keys)
            failed.append(name)
            continue
        dropped.append(f"{name} ({', '.join(keys)})")
    if dropped:
        log.info("settings_unknown_to_older_removed", version=version, removed=dropped)
    return dropped, failed


def _for_older_sentence(
    version: str,
    dropped: list[str],
    failed: list[str],
    *,
    restored: bool,
    readable_as: str | None = None,
    prev_name: str = "app.prev",
) -> str:
    """What the rollback did to make the files readable by `version` (empty when it had nothing to do).
    `readable_as` is what the older program's VERSION file holds, when that is not the name `version`: one
    that is no version number (missing, empty, any other text) is always said, with what follows from it."""
    parts: list[str] = []
    known = bool(config_compat.version_key(version if readable_as is None else readable_as))
    if not known:
        found = "" if dropped or failed else " None of your settings files holds one."
        parts.append(
            f"Because the version of the program in {prev_name} could not be read, it was treated as older "
            f"than every release: every setting added since {config_compat.BASE_VERSION} is taken out for "
            f"it.{found}"
        )
    if dropped:
        where = "The copy held settings" if restored else "They held settings"
        parts.append(
            f"{where} that {version} does not know; they were removed (what you set in them is lost): "
            f"{'; '.join(dropped)}."
        )
    if failed:
        parts.append(
            f"These hold settings {version} does not know and could not be changed, so {version} may refuse "
            f"them: {_names(failed)}."
        )
    if (
        known
        and (dropped or not restored)
        and config_compat.version_key(version) < config_compat.version_key(config_compat.BASE_VERSION)
    ):
        parts.append(f"(Only the settings added since {config_compat.BASE_VERSION} are checked.)")
    return " ".join(parts)


@dataclass
class _Prepared:
    """What a rollback did to the settings BEFORE the swap, and what is left for after it."""

    sentence: str
    notes: list[str]
    after: rollback_intent.AfterSwap
    damaged_slot: bool = False  # (no copy put back) the zip was damaged: the forward copy replaces it


def _not_restored_sentence(
    why: str, version: str, dropped: list[str], failed: list[str], *, no_copy: bool
) -> str:
    """The first sentence when no copy was put back. With no copy at all and nothing for `version` to
    refuse, nothing failed: it says so instead of "could not be restored"."""
    if no_copy and not dropped and not failed:
        return (
            f"There was no copy of your settings files to put back ({why}). They stay as they are, and none "
            f"of them holds a setting {version} does not know."
        )
    no = f"Your settings files could not be restored: {why}. They stay as they are now"
    if dropped:
        return no + ", except for the settings below."
    if failed:  # (named by `_for_older_sentence`)
        return no + "."
    return no + f" (none of them holds a setting {version} does not know)."


def _prepare_settings(
    paths: Paths,
    copy: config_snapshot.Snapshot | None,
    why_not: str,
    live: dict[str, bytes] | None,
    live_error: str,
    *,
    slot: config_snapshot.Slot,
    zip_path: Path,
    restored_version: str,
    left_version: str,
    left_fingerprint: str,
    can_go_forward: bool,
    log: NsLogger,
    readable_as: str | None = None,
    prev_name: str = "app.prev",
) -> _Prepared:
    """BEFORE a rollback puts the older program in place: make the settings files ones it loads. The older
    program may have no rollback code (0.1.14 has none), so what it finds when it starts must already be
    right; the newer program, still in `<app>`, reads both shapes. Puts `copy` back, else (or when that
    fails) takes out what `restored_version` does not know (`_readable_by`, which also checks the result).
    Returns the sentence for the result line, detail lines, and what is left for after the swap (the copy
    for going forward, files to set aside, a failed restore to record). Never raises (but BaseException).

    Without a `copy` to put back, the zip (`slot`) is replaced after the swap only when nothing in it can be
    used (there is none, or it is damaged). A complete copy of another program stays: when it belongs to the
    program that goes to `<app>.prev` (its last restore failed), the live files are not that program's, and
    saving them under its name would make the next rollback "restore" a newer version's files.

    `restored_version` is the name the sentences use; `readable_as` is what the older program's VERSION file
    holds (`config_snapshot.program_version`: `-` when it is missing or empty) and decides what is taken
    out: a version that cannot be read is older than every release (`config_compat.for_version`)."""
    notes: list[str] = []
    after = rollback_intent.AfterSwap()
    readable_as = restored_version if readable_as is None else readable_as

    def for_older(dropped: list[str], failed: list[str], *, restored: bool) -> str:
        return _for_older_sentence(
            restored_version, dropped, failed, restored=restored, readable_as=readable_as, prev_name=prev_name
        )

    if copy is None or live is None:
        own = slot.copy is not None and slot.copy.fingerprint == left_fingerprint
        if copy is None and (slot.free or (own and not config_snapshot.is_unrestored(zip_path))):
            # no copy there, a damaged one, or the leaving program's own copy that no failed restore holds
            # (the live files are that program's): nothing in it to lose
            after.publish_forward = can_go_forward
        elif copy is None:  # a whole copy of another program, or one that could not be read: never replaced
            notes.append(_copy_left_alone(slot, zip_path, left_fingerprint, left_version))
        else:  # the live files could not be read: the copy is the restored program's and goes unused
            after.mark_unrestored = True
        why = why_not if copy is None else live_error
        log.warn("settings_not_restored", why)
        dropped, failed = _readable_by(paths.config, readable_as, log)
        no_copy = copy is None and slot.problem is not None and slot.problem.missing
        no = _not_restored_sentence(why, restored_version, dropped, failed, no_copy=no_copy)
        older = for_older(dropped, failed, restored=False)
        hint = "" if no_copy and not dropped and not failed else SETTINGS_BACKUP_HINT
        sentence = " ".join(p for p in (no, older, hint) if p)
        return _Prepared(sentence, notes, after, damaged_slot=copy is None and slot.damaged)
    try:
        done = config_snapshot.restore(paths.config, copy.files, live=live, remove_extra=False)
    except config_snapshot.SnapshotError as e:
        log.error("settings_restore_failed", str(e))
        after.mark_unrestored = True
        dropped, failed = _readable_by(paths.config, readable_as, log)
        no = _not_restored_sentence(str(e), restored_version, dropped, failed, no_copy=False)
        left = (
            f"The copy made for {restored_version} is still in {zip_path} "
            f"(a zip: the files in its config folder are what {restored_version} wrote)."
        )
        older = for_older(dropped, failed, restored=False)
        return _Prepared(" ".join(p for p in (no, older, left, SETTINGS_BACKUP_HINT) if p), notes, after)
    # files the older version never had leave only after the swap, once they are saved for going forward
    after.publish_forward = can_go_forward
    after.keep_only = sorted(copy.files)
    log.info("settings_restored", files=done.written, changed=done.changed)
    back = "back as " + (
        f"{restored_version} had them when you went back"
        if copy.taken_by == "rollback"
        else f"{restored_version} left them"
    )
    sentence = (
        f"Your settings files are {back} (copy made {copy.created.replace('T', ' ')}): "
        f"{_names(done.written)}."
    )
    if not done.written:
        sentence = (
            f"No settings files were saved with {restored_version} (there were none when the copy was "
            "made), so none were restored."
        )
    elif done.changed:
        sentence += (
            " These were different from the copy and went back to it (the update itself saved some of them "
            f"again; anything you changed in them is lost): {_names(done.changed)}."
        )
    else:
        sentence += " None of them was different from the copy."
    # A copy taken late (a first start whose earlier try failed) can hold a setting the older version lacks;
    # a file the copy does not hold (one the newer version made) may too: it stays until it is set aside.
    dropped, failed = _readable_by(paths.config, readable_as, log)
    older = for_older(dropped, failed, restored=True)
    if older:
        sentence += " " + older
    bad = _unreadable(paths.config, done.written)
    if bad:
        log.warn("settings_unreadable_after_restore", files=bad)
        notes.append(f"warning: this version cannot read {_names(bad)} as they are now")
    return _Prepared(sentence, notes, after)


def _after_swap_notes(
    prepared: _Prepared,
    finished: rollback_intent.Finished,
    *,
    zip_path: Path,
    restored_version: str,
    left_version: str,
    log: NsLogger,
) -> list[str]:
    """The detail lines for what `rollback_intent.finish` did once the older program was in place."""
    notes = list(finished.problems)
    for problem in finished.problems:
        log.warn("settings_copy_failed", problem)
    if finished.stayed:
        notes.append(f"could not set aside (still there): {_names(finished.stayed)}")
    if finished.removed:
        log.info("settings_set_aside", files=finished.removed)
        notes.append(f"set aside, because {restored_version} never had them: {_names(finished.removed)}")
    if finished.kept_forward and prepared.damaged_slot:
        notes.append(
            f"the damaged settings copy in {zip_path} was replaced: ns update --rollback again goes "
            f"forward to {left_version} with the settings as they were just before this rollback"
        )
    elif finished.kept_forward:
        notes.append(
            f"ns update --rollback again goes forward to {left_version} with the settings as they were "
            "just before this rollback"
        )
    return notes


def _swap_programs(app: Path, prev: Path, tmp: Path) -> None:
    """The three renames that swap `<app>` and `<app>.prev` through `<app>.swap`.

    `OSError`: the folders were put back as they were when that could be done (the caller looks at `<app>`
    to know). Any other interruption (Ctrl+C, the process told to end): the folders are left in a state the
    next start understands (`_settle_folders`) and the interruption goes on.

    Nothing is ever deleted to make room: `rollback_app` has settled a leftover `<app>.swap`
    (`rollback_intent.settle_swap`) or refused to start, so the name is free; if something takes it after
    that, this fails before the first rename and the folders are as they were."""
    if os.path.lexists(tmp):
        raise FileExistsError(f"{tmp} is in the way")
    try:
        rename_with_retry(app, tmp)
        try:
            rename_with_retry(prev, app)
        except OSError:
            rename_with_retry(tmp, app)
            raise
        try:
            rename_with_retry(tmp, prev)
        except OSError:
            rename_with_retry(app, prev)
            rename_with_retry(tmp, app)
            raise
    except OSError:
        raise
    except BaseException:
        _settle_folders(app, prev, tmp)
        raise


def _settle_folders(app: Path, prev: Path, tmp: Path) -> None:
    """After an interruption in the middle of the swap: a program in `<app>` whenever a rename can do it.
    Without `<app>` the leaving program goes back (the next start of it undoes the settings); with the older
    program already in `<app>` the swap is finished (its settings are ready). Best effort, one try each."""
    try:
        if not app.exists() and tmp.is_dir():
            os.rename(tmp, app)
        elif app.is_dir() and tmp.is_dir() and not prev.exists():
            os.rename(tmp, prev)
    except OSError:
        pass


def _settle_swap(app: Path, log: NsLogger, *, for_update: bool = False) -> str:
    """Give a leftover `<app>.swap` its place (`rollback_intent.settle_swap`; the caller holds the copy's
    lock) and log what was said. Returns the sentence (empty: there was none)."""
    said = rollback_intent.settle_swap(app, for_update=for_update)
    if said:
        log.warn(
            first_start.SWAP_EVENT,
            said,
            folder=str(rollback_intent.swap_for(app)),
            settled=not rollback_intent.swap_waits(app),
        )
    return said


def _left_notes(app: Path, said: Iterable[str]) -> list[str]:
    """One line for every program folder an earlier interrupted rollback left beside `app` that `said` does
    not name yet: the owner is told at every update and rollback until the folder is gone."""
    told = " ".join(said)
    return [
        rollback_intent.left_sentence(f) for f in rollback_intent.left_folders(app) if str(f) not in told
    ]


def _recover_rollback(app: Path, paths: Paths, log: NsLogger) -> list[str]:
    """Before an update looks at the settings, under the copy's lock: a folder a rollback left in the middle
    of its renames gets its place (`rollback_intent.settle_swap`), then an interrupted rollback is finished
    or undone (`rollback_intent.recover`). Returns what was done and what is left beside the program, one
    sentence each (empty: nothing)."""
    notes: list[str] = []
    if rollback_intent.path_for(app).exists() or rollback_intent.swap_waits(app):
        with config_snapshot.locked(config_snapshot.path_for(app)) as held:
            if not held:
                raise NsError(
                    "NS-E702",
                    f"another Nightshift program is using the settings copy. Close Nightshift windows and "
                    f"try again. {NOTHING_CHANGED}",
                )
            settled = _settle_swap(app, log, for_update=True)
            rec = rollback_intent.recover(app, paths.config)
        _refuse_if_pending(rec, log, settled)
        if rec.sentence:
            log.warn("rollback_recovered", rec.sentence)
        notes += [s for s in (settled, rec.sentence) if s]
    return notes + _left_notes(app, notes)


def _refuse_if_pending(rec: rollback_intent.Recovery, log: NsLogger, settled: str = "") -> None:
    """`NS-E702` when an interrupted rollback could not be finished or undone: the settings may be half put
    back, and an update or a new rollback from there would save or overwrite them (its record stays for the
    next try). `settled` is what `_settle_swap` said just before: a folder may have been renamed, and the
    error then says so instead of "nothing was changed"."""
    if rec.pending:
        log.error("rollback_recovery_failed", rec.sentence)
        nothing = f"{settled} Nothing else was changed." if settled else NOTHING_CHANGED
        raise NsError(
            "NS-E702",
            f"{rec.sentence} {nothing} Close every Nightshift window (and anything that has a file "
            "in the config folder open), then try again.",
        )


def _voice_notes(paths: Paths) -> list[str]:
    """The sentences about a designed or cloned voice that did not speak in the verify step just run.

    That voice is a warning, never a reason to roll back (`verify.talker_warning`); the same sentence is
    already waiting as a morning note (`verify.leave_voice_notes`); here it is part of the update's result.
    """
    try:
        from ns_supervisor import verify

        return verify.read_talker_warnings(paths)
    except Exception:  # a note must never turn a good update into a rollback
        return []


# --------------------------------------------------------------------------------------------------------
# D-39: nothing rewrites a Python environment a program runs from, and every failure says what is in place
# --------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Holder:
    """A running program that keeps files of a Python environment of this install in use."""

    pid: int
    program: str
    started: str

    def __str__(self) -> str:
        return f"{self.program} (process {self.pid}, started {self.started})"


def holders(paths: Paths, venv: str | None = None, *, root: Path | None = None) -> list[Holder]:
    """The programs on this PC that run from `<home>\\venvs` (or from one venv of it).

    A program counts when its image is in there (a venv's `python.exe`, `ns.exe`, `studio.exe`) or when a
    path in there is on its command line. The second is how the process that really holds the file is
    found: a console command runs as `<the base interpreter> <venv>\\Scripts\\ns.exe ...`, an image outside
    the venvs, and keeps that `ns.exe` open without delete sharing for as long as it lives (pydantic's
    plugin lookup opens every `sys.path` entry as a zip through `importlib.metadata`; found on QA's route,
    D-39). The update worker itself is not exempt: its copy lives under `run\\updater`, and one that had to
    fall back to the venv's own interpreter must not rewrite that venv. A process that cannot be read
    (another user's) is not ours and is skipped."""
    base = root if root is not None else (paths.venvs / venv if venv else paths.venvs)  # (`root`: bin\uv)
    prefix = os.path.normcase(os.path.abspath(base)) + os.sep
    found: list[Holder] = []
    for proc in psutil.process_iter(["pid", "exe", "cmdline", "create_time"]):
        exe = str(proc.info.get("exe") or "")
        args = [str(a) for a in proc.info.get("cmdline") or []]
        inside = [t for t in (exe, *args) if t and os.path.normcase(os.path.abspath(t)).startswith(prefix)]
        if not inside:
            continue
        image = Path(exe or (args[0] if args else "a program")).name
        script = Path(inside[0]).name
        try:
            started = datetime.fromtimestamp(float(proc.info.get("create_time") or 0)).strftime("%H:%M:%S")
        except (OSError, ValueError, OverflowError):
            started = "at an unknown time"
        program = image if script.lower() == image.lower() else f"{image} running {script}"
        found.append(Holder(int(proc.info["pid"]), program, started))
    return sorted(found, key=lambda h: h.pid)


def wait_no_holders(
    paths: Paths,
    wait_s: float = HOLDER_WAIT_S,
    *,
    earlier: Iterable[str] = (),
    find: Callable[[], list[Holder]] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    say: Callable[[str], None] | None = None,
    nightshift: Callable[[], set[int]] | None = None,
) -> None:
    """Return once no program runs from this install's Python environments; `NS-E706`, naming each one,
    when some still do after `wait_s`. Called after Nightshift was stopped (`stopping`: what is ours was
    waited for and, when it did not end, ended) and before anything on disk is changed, so the refusal is
    true as written: nothing was changed (`earlier`: what an interrupted rollback's recovery already said in
    this run). `say` gets "Waiting for ..." when the programs waited for change. A holder that is still
    Nightshift's own (`nightshift`: the pids `stopping.ours` finds; one that could not be ended) is named as
    Nightshift's, not as a program the owner has to close."""
    look = find or (lambda: holders(paths))
    try:
        own = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    except psutil.Error:
        own = {os.getpid()}
    deadline = clock() + wait_s
    said = ""
    while True:
        found = look()
        if not found:
            return
        line = "Waiting for these programs to end (they run from Nightshift's Python environments): " + (
            "; ".join(str(h) for h in found if h.pid not in own)
        )
        if say is not None and line != said and any(h.pid not in own for h in found):
            say(line)
            said = line
        if any(h.pid in own for h in found):    # waiting cannot help: it is this process (or its starter)
            raise NsError(
                "NS-E706",
                " ".join([
                    *earlier,
                    "The update's own process runs from Nightshift's Python environments, so it cannot "
                    "replace their files: its private copy of the supervisor environment could not be made "
                    f"({'; '.join(str(h) for h in found if h.pid in own)}). Nothing was changed. Free disk "
                    "space on the drive of the Nightshift folder, close other Nightshift windows and run "
                    "the update again.",
                ]),
                holders=[h.pid for h in found],
            )
        if clock() >= deadline:
            break
        sleep(0.25)
    try:
        theirs = (nightshift or (lambda: {o.pid for o in stopping.ours(paths)}))()
    except Exception:  # noqa: BLE001 - the names below are then said as programs to close
        theirs = set()
    mine = [h for h in found if h.pid in theirs]
    others = [h for h in found if h.pid not in theirs]
    said_mine = (
        "Nightshift's own processes did not stop when asked and could not be ended: "
        f"{'; '.join(str(h) for h in mine)}. Nothing was changed. {OWN_STUCK_WAY_OUT}"
    ) if mine else ""
    said_others = (
        "These programs still run from Nightshift's Python environments, and Windows would not let the "
        f"update replace their files: {'; '.join(str(h) for h in others)}. Nothing was changed. Close "
        "them and run the update again."
    ) if others else ""
    raise NsError(
        "NS-E706",
        " ".join([*earlier, *(s for s in (said_others, said_mine) if s)]),
        holders=[h.pid for h in found],
        own_left=bool(mine),        # (no restart can work while it holds the engine's lock: update_job)
    )


def installed(paths: Paths) -> dict[str, list[str]]:
    """venv -> the versions of the `nightshift` package installed in it (one, unless a sync broke off)."""
    out: dict[str, list[str]] = {}
    for venv in UPDATE_VENVS:
        have = venvrepair.installed(paths.home, venv)
        if have is not None:
            out[venv] = have
    return out


def where_now(paths: Paths, app: Path) -> str:
    """One sentence, read from the disk at this moment: which program is in `app`, and what each Python
    environment has installed. It closes every NS-E702 of an update or rollback and describes a worker
    that died without a word (`update_job.where`), so no message has to claim an outcome from memory."""
    if not app.is_dir():
        return f"In place now: no program folder at {app}."
    here = _shown_version(app)
    have = installed(paths)
    odd: list[str] = []
    for venv, versions in have.items():
        if not versions:
            odd.append(f"the Python environment '{venv}' has no Nightshift package installed")
        elif [deplock.version_key(v) for v in versions] != [deplock.version_key(here)]:
            odd.append(f"the Python environment '{venv}' has Nightshift {' and '.join(versions)} installed")
    if odd:
        return f"In place now: the program of Nightshift {here}, but {'; '.join(odd)}."
    return f"In place now: Nightshift {here}" + (", program and Python environments." if have else ".")


def _sentence(text: str) -> str:
    """`text` ending as a sentence does (a cause quoted in front of what happened next)."""
    text = text.rstrip()
    return text if text.endswith((".", "!", "?", ")")) else text + "."


def _closed(run: Callable[[], UpdateResult], paths: Paths, app: Path) -> UpdateResult:
    """Run an update or rollback; an NS-E702 that does not end with what is in place yet gets `where_now`
    (the one place: whatever raised it, and wherever, the owner reads the state of the disk)."""
    try:
        return run()
    except NsError as e:
        if e.code != "NS-E702" or e.data.get("where"):
            raise
        where = where_now(paths, app.absolute())
        said = f"{_sentence(e.detail)} {where}" if e.detail.strip() else where
        raise NsError(e.code, said, **{**e.data, "where": where}) from (e.__cause__ or e)


def _unfinished(
    lead: str, cause: Exception, *, target: str, other: str, way_out: str, paths: Paths
) -> NsError:
    """The NS-E702 of a re-sync that failed with `target`'s program already in place: which environments
    are left, uv's own last line, that Nightshift was not started on them, and the way out. `venvs_left`
    in its data keeps the worker from starting Nightshift (`update_job.run_worker`)."""
    data = cause.data if isinstance(cause, NsError) else {}
    names = [str(v) for v in data.get("left") or []] or list(installed(paths))
    tail = " ".join(str(data.get("tail") or (cause.detail if isinstance(cause, NsError) else cause)).split())
    using = [str(h) for h in data.get("holders") or []]
    one = len(names) == 1
    which = "the Python environment" if one else "the Python environments"
    quoted = " " + ", ".join(f"'{n}'" for n in names) if names else ""
    closing = (
        f"{which}{quoted} could not be refreshed for {target} ({tail.rstrip('.')}); "
        f"{'it' if one else 'they'} may still hold {other}'s packages. {update_job.NOT_STARTED} To finish "
        f"it: close {', '.join(using) if using else 'every Nightshift window, terminal and Python prompt'}, "
        f"then {way_out}"
    )
    return NsError("NS-E702", f"{lead}{closing}", where=closing, venvs_left=names or ["unknown"])


def takes_detach(program: Path) -> bool:
    """True when the `ns` of the program in this folder knows `ns update --detach` (0.1.14 and later): read
    from its own source, because a way out is typed into that program, not into the one that runs now."""
    try:
        text = (program / "ns_supervisor" / "cli.py").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return '"--detach"' in text


def _setup_from(first: str, second: str) -> str:
    """`run INSTALL.cmd from the Nightshift <first> zip ...`, for when no `ns` command can be used, and the
    `<second>` zip as the next thing to try. Setup's environment step fills the environments again only for
    a version other than the one it last ran for (`S04Venvs.check`: the flag `venvs_version` against the
    zip's version); which one that was is setup's own record (no `ns_*` module reads its flags file), and
    of two different versions at least one is another one."""
    return (
        f"run INSTALL.cmd from the Nightshift {first} zip and choose this folder; if Nightshift still does "
        f"not start after that, do the same with the Nightshift {second} zip (setup fills the Python "
        "environments again only for a version other than the one it last filled them for)"
    )


def rollback_way_out(paths: Paths, app: Path, here: str, other: str) -> str:
    """How to finish when `here`'s program is in `app` on environments that were not refreshed: go to
    `other` and come back, each run refreshing every environment. The first command is typed into `here`'s
    program and the second into `other`'s (`<app>.prev`), so both must have `--detach`. The sentence is
    stored (the update's result and state, an error, a note) with the plain words; whoever shows it renders
    them for this install (`ns_common.commandline.render`, FN-3). `paths`: the install it is said for."""
    setup = _setup_from(other, here)
    if not (takes_detach(app) and takes_detach(_sibling(app, ".prev"))):
        return f"{setup}."
    return (
        f"run 'ns update --rollback --detach'. {DETACH_RESULT} When it says 'Now on "
        f"{other}', run the same "
        f"command again: that run comes back to {here} and fills every environment. If 'ns' does not "
        f"start, {setup}."
    )


def update_way_out(paths: Paths, app: Path, here: str, other: str, command: str = "ns update <zip>") -> str:
    """How to fill the environments when `here`'s program is in `app` after an update to or from `other`
    broke off: run the update again, by a route the program in place has. Stored with the plain words, like
    `rollback_way_out`'s."""
    setup = _setup_from(other, here)
    if not takes_detach(app):
        return f"{setup}."
    return (
        f"run the update again with the 'Nightshift - Update' shortcut or "
        f"'{command} --detach'. "
        f"{DETACH_RESULT} If 'ns' does not start, {setup}."
    )


#: D-39b: the first half of every way out of a re-sync that is left unfinished WITH a record, while the home's
#: launch script replays records (`venvrepair.stub_ready`). The commands that follow it keep the program
#: backup: running the update again after a forward sync broke off would replace `<app>.prev` (the older
#: version) with the newer program, and the way back would be gone.
FINISH_AT_START = (
    "open Nightshift from a Desktop shortcut: it finishes the Python environments before anything else "
    "starts. If that does not work, "
)


def finish_way_out(paths: Paths, recorded: bool, fallback: str) -> str:
    """`fallback` (a command the program in place has), preceded by the next-start repair when this run's
    record is on disk and the home's launch script replays it."""
    return FINISH_AT_START + fallback if recorded and venvrepair.stub_ready(paths.home) else fallback


def rollback_refusal(app: Path) -> str | None:
    """Read-only: why `ns update --rollback` has nothing to go back to; None when it may start (a previous
    version, or a record or folder of an interrupted rollback that it would finish)."""
    app = app.absolute()
    prev = _sibling(app, ".prev")
    if prev.is_dir() or rollback_intent.path_for(app).exists() or rollback_intent.swap_waits(app):
        return None
    return f"no previous version at {prev}. Nothing was changed."


def update_app(zip_path: Path, app: Path, env: UpdateEnv, *, paths: Paths) -> UpdateResult:
    """Apply a release zip to `app`. `NS-E701` (damaged) or `NS-E707` (not signed by a key this version
    trusts) before any change; `NS-E706` when a program still runs from the Python environments (nothing
    changed); `NS-E702` after, ending with what is in place."""
    return _closed(lambda: _update_app(zip_path, app, env, paths=paths), paths, app)


def _update_app(zip_path: Path, app: Path, env: UpdateEnv, *, paths: Paths) -> UpdateResult:
    zip_path, app = zip_path.resolve(), app.absolute()
    log = NsLogger("update", paths.logs)
    try:    # W4 (card update-signing): the package is judged first, before anything below is settled,
        checked = _check_package(zip_path, env.say)             # recovered, stopped or written
    except NsError as e:
        log.warn("update_package_refused", e.detail, code=e.code, zip=str(zip_path))
        raise
    new_version, prefix = checked.version, checked.prefix
    first_start.settled(paths.config)  # this process makes the settings copy itself
    leave_app(app, paths)
    earlier = _recover_rollback(app, paths, log)  # an interrupted rollback goes first (rollback_intent)
    if not app.is_dir():
        # (a leftover app.swap that could not be put back is named in `earlier`. Going on would delete the
        # program backup to make room and then fail: the last program folder would be gone.)
        why = f"there is no program folder at {app}: the update did not start. {NO_APP_HINT}"
        raise NsError("NS-E702", " ".join([*earlier, why]))
    old_version = current_version(app)
    new, prev = _sibling(app, ".new"), _sibling(app, ".prev")
    replaced = current_version(prev) if prev.is_dir() else ""
    signed = checked.key or "no key trusted yet: sha256 only"
    log.info("update_start", old=old_version, new=new_version, zip=str(zip_path), signed_by=signed)
    uv = uv_for(    # NS-E708, NS-E706: before Nightshift is stopped; the pin of the bytes checked (B3)
        checked.uv_pin, paths, log, env.say, zip_path=zip_path, earlier=earlier, older=uvpin.pin_of(prev)
    )
    try:
        env.stop()
        update_job.step(paths, WAITING_FOR_PROGRAMS, update_job.unchanged_sentence(old_version))
        wait_no_holders(paths, env.holder_wait_s, earlier=earlier, say=env.say)
    except BaseException:
        uv_undo(uv, log)      # (a refusal here, NS-E706, leaves no bin\uv.next behind)
        raise
    names = {"old": old_version, "new": new_version}
    saved: _UpdateCopy | None = None
    recorded = False

    def drop_copy() -> None:  # only a copy this update wrote goes with it; a kept one stays with its program
        if saved is not None and saved.wrote:
            config_snapshot.discard(config_snapshot.path_for(app))
        if recorded:          # (the new program never got to <app>: its record would be stale)
            drop_record(paths, log)
        uv_undo(uv, log)      # (and its uv goes with it: U6)

    try:
        if not _still_checked(zip_path, checked):   # W4b: the bytes installed are the bytes that were checked
            # (NS-E702, not NS-E707: Nightshift was stopped by now, so "nothing was changed" would be untrue;
            # `_closed` ends the sentence with what is in place)
            raise NsError("NS-E702", " ".join([*earlier, CHANGED_SINCE.format(zip=zip_path.name)]))
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir(parents=True)
        safe_extract(zip_path, new, prefix)
        stale = deplock.refusal(new)  # the last refusal that needs the package's files: before the swap
        if stale is not None:
            raise NsError("NS-E124", f"{stale} The update did not start. {NOTHING_CHANGED}")
        notes = list(earlier)
        notes += [f"kept {n}" for n in carry_over(app, new, env.untracked(app))]
        write_app_marker(new, log)
        saved = _save_settings_copy(app, prev, paths, log)  # last step before <app>.prev is replaced
        drop_stale_record(paths, app, log)
        uv_swap(uv, paths, log, env.say, UV_UPDATE_STOPPED.format(**names))  # U5: before the record
        try:        # W5: what the next start replays if the sync after the swap does not finish
            recorded = write_record(paths, new, app, by="update", log=log)
        except OSError as e:
            log.error("venv_record_failed", str(e))
            raise NsError(
                "NS-E702", f"could not record the update before starting it ({e}). {NOTHING_CHANGED}"
            ) from e
        update_job.step(paths, f"Putting {new_version}'s program in place.", SWAP_STOPPED.format(**names))
        shutil.rmtree(prev, ignore_errors=True)
        rename_with_retry(app, prev)
    except NsError as e:
        shutil.rmtree(new, ignore_errors=True)
        drop_copy()
        said = uv_not_back(e.detail, uv)    # U6: a uv that could not be put back is said, never only logged
        if said != e.detail:
            raise NsError(e.code, said, **e.data) from e
        raise
    except OSError as e:
        shutil.rmtree(new, ignore_errors=True)
        drop_copy()  # <app>.prev is gone, so the copy this update made for it belongs to nothing
        raise NsError("NS-E702", uv_not_back(f"could not stage the update: {e}. {BUSY_HINT}", uv)) from e
    try:
        rename_with_retry(new, app)
    except OSError as e:
        try:
            rename_with_retry(prev, app)
        except OSError as e2:
            raise NsError("NS-E702", f"could not swap directories: {e}; {RESTORE_HINT}") from e2
        drop_copy()
        raise NsError("NS-E702", uv_not_back(f"could not swap directories: {e}", uv)) from e
    uv.finish(uvpin.pin_of(prev))  # B1: the uv kept for the program that left <app>.prev goes only now
    # D-39a review note 3: "run the update again" here would replace <app>.prev, the only way back to the
    # older version; going there and back with --rollback keeps it, and the next start replays the record
    # before either
    update_job.step(
        paths, "Refreshing the Python environments.",
        SYNC_STOPPED.format(**names)
        + finish_way_out(paths, recorded, rollback_way_out(paths, app, new_version, old_version)),
    )
    at = "the refresh of the Python environments"
    try:
        env.sync(app)
        clear_record(paths, app, log)    # W7: every venv holds the new program
        at = "the check of the new version"
        notes += _check_new(paths, app, env, log)
        at = "the re-registration of the nightly task"
        notes += env.reregister(app)
        notes += _voice_notes(paths)
    except RecordLeft as e:     # the update itself is good: it is not rolled back, and nothing is started
        raise record_left_error(
            f"The update to {new_version} was applied (was {old_version}). ", e, updated=True
        ) from e
    except Exception as e:  # any step failing after the swap puts the previous version back
        log.error("update_failed", str(e))
        detail = e.detail if isinstance(e, NsError) else f"{type(e).__name__}: {e}"
        update_job.step(paths, f"Putting {old_version} back.", RESTORE_STOPPED.format(**names))
        uv_back = uv_undo(uv, log)      # U7: the old program's uv first; the restore's re-sync runs with it
        try:        # the record now says what the OLD program needs, before it is put back
            recorded = write_record(paths, prev, app, by="restore", log=log)
        except OSError as e4:
            recorded = False
            log.error("venv_record_failed", str(e4))
        try:
            _restore(app, prev, log, env.settle)
        except OSError as e3:   # keep the cause of the failure: it is what the owner has to report
            raise NsError("NS-E702", f"{detail}. {RESTORE_HINT} ({e3})") from e
        put_back = ""
        if saved is not None:  # (a copy this update did not write is not its to discard: None keeps it)
            copy_path = config_snapshot.path_for(app) if saved.wrote else None
            put_back = _put_settings_back(paths, saved.files, log, copy_path)
        failed = f"The update to {new_version} failed at {at}: {_sentence(detail)}{put_back}{uv_back} "
        try:
            env.sync(app)
            clear_record(paths, app, log)
        except RecordLeft as e2:
            raise record_left_error(
                f"{failed}{old_version}'s program is in place again. ", e2, updated=False
            ) from e
        except Exception as e2:  # the program is back, an environment is not: said, and nothing is started
            log.error("rollback_sync_failed", str(e2))
            raise _unfinished(
                f"{failed}{old_version}'s program is back, but ", e2, target=old_version, other=new_version,
                way_out=finish_way_out(paths, recorded, update_way_out(paths, app, old_version, new_version)),
                paths=paths,
            ) from e
        back = f"{old_version}'s program is in place again, with its Python environments."
        raise NsError("NS-E702", failed + back, where=back) from e
    had_copy = False
    if saved is not None:
        notes += saved.notes
        had_copy = saved.had_backup_copy
    if replaced:
        notes.append(
            f"the earlier program backup ({replaced})"
            + (" and its settings copy were" if had_copy else " was")
            + f" replaced: ns update --rollback now goes back to {old_version} only"
        )
    log.info("update_done", old=old_version, new=new_version)
    return UpdateResult(old_version, new_version, notes, release_notes(app, new_version))


def rollback_app(app: Path, env: UpdateEnv, *, paths: Paths) -> UpdateResult:
    """`_rollback_app`, with every NS-E702 ending in what is in place (`_closed`)."""
    return _closed(lambda: _rollback_app(app, env, paths=paths), paths, app)


def _rollback_app(app: Path, env: UpdateEnv, *, paths: Paths) -> UpdateResult:
    """Swap `<app>` and `<app>.prev` (so a second rollback rolls forward), put the settings copy back with the
    program (F-10a: the older version gets the files it wrote) and re-sync the venvs.

    What the owner changed in the settings between the update and the rollback is lost, and the result says
    which files it was. Without a usable copy (an update made by an older updater, a damaged copy, one that
    belongs to another program) the settings stay, minus what the older version does not know (F-10c), and
    the result says they were not restored; a copy that reads back complete is then left where it is (it may
    be the only copy of another program's settings), and the result says whose it is and where.

    Crash-safe (F-10c, `ns_common.rollback_intent`): the record `<app>.rollback-pending.json` is written
    first; the settings are made readable by the older program BEFORE it is put in place (it may have no
    rollback code at all); then the programs are swapped; then the copy for going forward is kept and the
    record goes. Interrupted anywhere, the program then in `<app>` finds settings it loads, and the next start
    of a program with this code (or this command run again) finishes or undoes the rest.

    D-39: nothing starts while a program runs from the Python environments (`wait_no_holders`, NS-E706), and
    a re-sync that fails after the swap is said as it is: the older program is in place, which environment
    is left, Nightshift not started, the way to finish (`_unfinished`). It never swaps back: that would need
    a second re-sync against the same held file.
    """
    app = app.absolute()
    first_start.settled(paths.config)  # the rollback manages the copy itself (see first_start.settled)
    leave_app(app, paths)
    log = NsLogger("update", paths.logs)
    prev, tmp = _sibling(app, ".prev"), rollback_intent.swap_for(app)
    nothing = rollback_refusal(app)
    if nothing is not None:
        raise NsError("NS-E702", nothing)
    env.stop()
    update_job.step(paths, WAITING_FOR_PROGRAMS, update_job.unchanged_sentence(current_version(app)))
    wait_no_holders(paths, env.holder_wait_s, say=env.say)
    zip_path = config_snapshot.path_for(app)
    with config_snapshot.locked(zip_path) as held:
        if not held:
            raise NsError(
                "NS-E702",
                f"another Nightshift program is using the settings copy ({zip_path}). Close Nightshift "
                f"windows and try again. {NOTHING_CHANGED}",
            )
        notes: list[str] = []
        no_backup = not os.path.lexists(prev)
        settled = _settle_swap(app, log)  # a folder an interrupted rollback left gets its place first
        if settled:
            notes.append(settled)
        earlier = rollback_intent.recover(app, paths.config)  # a rollback that was interrupted, if any
        _refuse_if_pending(earlier, log, settled)
        if earlier.sentence:
            log.warn("rollback_recovered", earlier.sentence)
            notes.append(earlier.sentence)
        if rollback_intent.swap_waits(app):  # (said by `settled`: held open, or not a program folder)
            # the swap needs that name, and nothing is ever deleted to make room for it
            raise NsError("NS-E702", " ".join([*notes, "ns update --rollback did not start."]))
        if not prev.is_dir():
            raise NsError("NS-E702", " ".join([*notes, f"no previous version at {prev}"]))
        if not app.is_dir():  # (the first rename would fail after the settings were already prepared)
            raise NsError("NS-E702", " ".join([*notes, f"no program folder at {app}. {NO_APP_HINT}"]))
        notes += _left_notes(app, notes)
        if earlier.outcome == "finished" or no_backup:
            # This run completed an EARLIER rollback (its last rename, or its step 4): the program that
            # rollback went to is in place. Swapping now would undo it in the same breath, so this run
            # stops here and says so; the owner decides whether to go back. (The interrupted run never
            # synced the venvs for the program now in place: that is done here, still under the lock.)
            here, back = _shown_version(app), _shown_version(prev)
            uv = uv_for(  # (of the program in place)
                uvpin.pin_of(app), paths, log, env.say, target=here, older=uvpin.pin_of(prev)
            )
            uv_swap(uv, paths, log, env.say, "", soft=True)
            uv.finish(uvpin.pin_of(prev))   # (no program swap follows: the uv swap is the whole swap)
            try:
                recorded = write_record(paths, app, app, by="rollback", log=log)
            except OSError as e:     # (the earlier rollback is finished already: said by the way out)
                recorded = False
                log.error("venv_record_failed", str(e))
            twice = finish_way_out(paths, recorded, rollback_way_out(paths, app, here, back))
            update_job.step(
                paths, "Refreshing the Python environments.",
                ROLLBACK_SYNC_STOPPED.format(old=here, new=back) + twice,
            )
            try:
                env.sync(app)
                clear_record(paths, app, log)
            except RecordLeft as e:
                raise record_left_error(
                    f"An interrupted rollback had put {here}'s program in place, and it was finished now. ",
                    e, updated=False,
                ) from e
            except Exception as e:
                log.error("rollback_sync_failed", str(e))
                raise _unfinished(
                    f"An interrupted rollback had put {here}'s program in place, but ", e, target=here,
                    other=back, way_out=twice, paths=paths,
                ) from e
            log.info("rollback_finished_only", now=here, backup=back)
            return UpdateResult(
                here,
                here,
                ["finished an interrupted rollback; no program was swapped", *notes],
                settings=(
                    f"An earlier ns update --rollback was interrupted after it had put {here} in place. "
                    f"It was finished now, and nothing else was done: {here} is the program. Run ns update "
                    f"--rollback again if you want to go to {back}."
                ),
            )
        # (a program whose lock is gone could not get its venvs after the swap: refuse before the record)
        stale = deplock.refusal(prev)
        if stale is not None:
            raise NsError(
                "NS-E702",
                " ".join([*notes, f"the previous version cannot be used: {stale}", ROLLBACK_NOT_STARTED]),
            )
        old_version, restored_version = current_version(app), current_version(prev)
        # One rule for a version that cannot be read (VERSION missing, empty or not a number): it is older
        # than every release, so everything added since BASE_VERSION is taken out. (`current_version` would
        # answer the RUNNING version for a missing or empty file, and nothing would be taken out.)
        readable_as = config_snapshot.program_version(prev)
        if readable_as == "-":
            restored_version = UNKNOWN_VERSION
        # U8 (B2): U1 to U4 (a check, maybe a download) BEFORE the rollback record and before the settings
        # are prepared, so that every failure in it leaves nothing changed; only the swap (U5) stays below,
        # before the venv record, which names the uv. From here to the program swap every way out puts the
        # uv back (`uv_undo`: no bin\uv.next is left, and a swapped uv goes back with the program that stays)
        uv = uv_for(
            uvpin.pin_of(prev), paths, log, env.say, target=restored_version, older=uvpin.pin_of(prev)
        )
        try:
            left_fingerprint = app_fingerprint(app)  # the program that is about to become <app>.prev
            copy, why_not, slot = _read_settings_copy(app, prev)
            live, live_error = _live_settings(paths, log)
            forward: bytes | None = None  # the settings now: kept for undoing, then the copy to go forward
            live_problem = f"they could not be read: {live_error}" if live is None else ""
            if live is not None:
                try:
                    forward = config_snapshot.build(
                        live, version=old_version, fingerprint=left_fingerprint, taken_by="rollback"
                    )
                except config_snapshot.SnapshotError as e:
                    log.warn("settings_copy_failed", str(e))
                    notes.append(
                        f"could not keep a copy of the current settings for going forward again: {e}"
                    )
                    live_problem = f"they were read, but a copy of them could not be made: {e}"
            intent = rollback_intent.Intent(
                old_version,
                left_fingerprint,
                restored_version,
                app_fingerprint(prev),
                forward,
                from_stamp=config_snapshot.install_stamp(app),
                live_problem=live_problem,
            )
            try:
                rollback_intent.write(app, intent)  # FIRST: nothing has changed yet
            except OSError as e:
                log.error("rollback_record_failed", str(e))
                raise NsError(
                    "NS-E702", f"could not record the rollback before starting it ({e}). {SETTINGS_REFUSED}"
                ) from e
            update_job.step(
                paths, f"Preparing your settings files for {restored_version}.", ROLLBACK_PREPARE_STOPPED
            )
            prepared = _prepare_settings(
                paths, copy, why_not, live, live_error,
                slot=slot, zip_path=zip_path, restored_version=restored_version, left_version=old_version,
                left_fingerprint=left_fingerprint, can_go_forward=forward is not None, log=log,
                readable_as=readable_as, prev_name=prev.name,
            )
            intent.stage, intent.after = rollback_intent.PREPARED, prepared.after
            try:
                intent.prepared_digest = rollback_intent.settings_digest(paths.config)
            except config_snapshot.SnapshotError as e:  # (only a sentence of a later undo uses it)
                log.warn("settings_read_failed", str(e))
            write_app_marker(prev, log)  # (it becomes <app>: a later INSTALL.cmd trusts it)
            intent.to_stamp = config_snapshot.install_stamp(prev)  # (the marker just written: this install)
            try:
                rollback_intent.write(app, intent)
            except OSError as e:
                log.error("rollback_record_failed", str(e))
                raise NsError(
                    "NS-E702",
                    f"could not record the rollback ({e}). {_undo_settings(app, paths, intent, log)}",
                ) from e
            uv_swap(uv, paths, log, env.say, ROLLBACK_PREPARE_STOPPED, soft=True)  # U5
            try:        # W5: what the next start replays if the sync after the swap does not finish
                recorded = write_record(paths, prev, app, by="rollback", log=log)
            except OSError as e:
                log.error("venv_record_failed", str(e))
                raise NsError(
                    "NS-E702",
                    f"could not record the rollback before starting it ({e}). "
                    f"{_undo_settings(app, paths, intent, log)}",
                ) from e
            update_job.step(
                paths, f"Putting {restored_version}'s program in place.", ROLLBACK_SWAP_STOPPED
            )
        except BaseException as e:
            uv_undo(uv, log)    # (the older program did not get to <app>: the uv of the one there goes back)
            if isinstance(e, NsError):
                said = uv_not_back(e.detail, uv)    # (and when it could not go back, the refusal says so)
                if said != e.detail:
                    raise NsError(e.code, said, **e.data) from e
            raise
        try:
            _swap_programs(app, prev, tmp)
        except OSError as e:
            if app.is_dir() and app_fingerprint(app) == left_fingerprint:  # the folders are as they were
                uv_undo(uv, log)
                drop_record(paths, log)
                undone = _undo_settings(app, paths, intent, log)
                raise NsError(
                    "NS-E702", uv_not_back(f"could not swap directories: {e}. {BUSY_HINT} {undone}", uv)
                ) from e
            raise NsError(
                "NS-E702",
                f"could not swap directories: {e}; {RESTORE_HINT} The record "
                f"{rollback_intent.path_for(app)} says what to do.",
            ) from e
        uv.finish(uvpin.pin_of(prev))  # B1: <app>.prev is the newer program now
        try:
            finished = rollback_intent.finish(app, paths.config, intent)
        except OSError as e:  # the record stays: the next start of a program with this code deletes it
            log.warn("rollback_record_left", str(e))
            left = rollback_intent.path_for(app)
            finished = rollback_intent.Finished(problems=[f"could not delete {left}"])
        notes += prepared.notes
        notes += _after_swap_notes(
            prepared,
            finished,
            zip_path=zip_path,
            restored_version=restored_version,
            left_version=old_version,
            log=log,
        )
    # (the result line: a program whose VERSION is missing or empty is not named after the running code)
    now = _shown_version(app)
    twice = finish_way_out(paths, recorded, rollback_way_out(paths, app, now, old_version))
    update_job.step(
        paths, "Refreshing the Python environments.",
        ROLLBACK_SYNC_STOPPED.format(old=now, new=old_version) + twice,
    )
    try:
        env.sync(app)
        clear_record(paths, app, log)
    except RecordLeft as e:
        raise record_left_error(
            f"The rollback to {now} was applied. {prepared.sentence} {now}'s program is in place. ",
            e, updated=True,
        ) from e
    except Exception as e:  # the older program and its settings are in place: finish forward, never swap back
        log.error("rollback_sync_failed", str(e))
        raise _unfinished(
            f"The rollback to {now} is not finished. {prepared.sentence} {now}'s program is in place, but ",
            e, target=now, other=old_version, way_out=twice, paths=paths,
        ) from e
    log.info("rollback_done", old=old_version, restored=now)
    said = (prepared.sentence + uv.stays).lstrip()   # (a uv that could not be had is said with the settings)
    return UpdateResult(old_version, now, ["rolled back", *notes], settings=said)


def _undo_settings(app: Path, paths: Paths, intent: rollback_intent.Intent, log: NsLogger) -> str:
    """The rollback stops before the older program is in place: the settings go back to the ones in the
    record. Returns the sentence for the error."""
    try:
        said = rollback_intent.undo(app, paths.config, intent)
    except (config_snapshot.SnapshotError, OSError) as e:
        log.error("settings_restore_failed", str(e))
        return (
            f"Your settings files could not be put back as they were ({e}); the next start of Nightshift "
            "tries again."
        )
    log.info("rollback_undone", said)
    if intent.live is None:
        return (
            "The program was not changed. Your settings files were not saved before the rollback "
            f"({intent.live_problem}), so they stay as they are now."
        )
    return "Nothing else was changed: the program and your settings files are as they were."


def free_entry_points(venv: Path) -> list[tuple[Path, Path]]:
    """Move `ns.exe` and `studio.exe` of `venv` out of the way so uv can write fresh ones.

    Windows refuses to delete or overwrite a running program, but it does allow renaming one. A terminal that
    is following `ns update` (or any Studio window) still runs the old `Scripts\\ns.exe`; without this, uv
    fails with "Access is denied" while replacing it. Returns (original, moved-to) pairs.
    """
    scripts = venv / "Scripts"
    moved: list[tuple[Path, Path]] = []
    for name in ENTRY_EXES:
        exe = scripts / name
        if not exe.is_file():
            continue
        away = scripts / (name + OLD_SUFFIX)
        try:
            away.unlink(missing_ok=True)          # left by the last update; fails while that one still runs
        except OSError:
            away = scripts / f"{name}{OLD_SUFFIX}-{os.getpid()}"
        try:
            os.replace(exe, away)
        except OSError:
            continue                              # not renamable either: uv will report it
        moved.append((exe, away))
    return moved


def restore_entry_points(moved: list[tuple[Path, Path]]) -> None:
    """Put moved launchers back where uv did not write a new one (the install failed half way)."""
    for exe, away in moved:
        if not exe.exists() and away.exists():
            try:
                os.replace(away, exe)
            except OSError:
                pass


def discard_entry_points(moved: list[tuple[Path, Path]]) -> None:
    """Delete the moved launchers; one that is still running stays until the next update."""
    for _exe, away in moved:
        try:
            away.unlink(missing_ok=True)
        except OSError:
            pass


def finish_entry_points(moved: list[tuple[Path, Path]]) -> None:
    """After a successful install: a launcher uv did not write again (nothing to reinstall) comes back, the
    others lose their moved-aside copy."""
    restore_entry_points(moved)
    discard_entry_points(moved)


# --------------------------------------------------------------------------------------------------------
# the uv a program pins (item uv-pin-on-update): `installer.stage2.web.uvpin` holds the steps U1 to U8
#: `if_stopped_here` of an update's uv swap (with `UV_STOPPED`): true until the program swap's own step.
UV_UPDATE_STOPPED = "The update stopped before it changed the program or your settings: {old} is in place."
#: What the owner does when the install's uv is running or held open by another program (NS-E706).
UV_HELD_WAY_OUT = (
    "Wait a minute (ns doctor and setup's Repair run uv for a short time) and close the program that holds "
    "it, then run the update again. If it is still held then, restart the PC and run the update again."
)
#: Added to the sentence in force when the process dies between the uv swap and the program swap.
UV_STOPPED = (
    " Its tool for installing Python packages (uv) may now be version {want} instead of {was}: run the same "
    "command again and it puts the right one in place first, or run INSTALL.cmd again and choose Repair."
)


def uv_for(
    pin: dict[str, str], paths: Paths, log: NsLogger, say: Callable[[str], None], *,
    zip_path: Path | None = None, target: str = "", earlier: Iterable[str] = (),
    older: Mapping[str, str] | None = None,
) -> uvpin.Plan:
    """U1 to U4: the uv that the program about to be in `<app>` pins, checked and ready to swap in, before
    anything is changed. An update (`zip_path`) that cannot have it is refused with NS-E708, before Nightshift
    is stopped; a rollback keeps the uv there is and says so in its last sentence (`Plan.stays`), also for an
    error nobody foresaw (a rollback is never refused for its uv). Every way out leaves no `bin\\uv.next`.
    `older`: the pin of the program in `<app>.prev` (`uvpin.settle` keeps the uv it needs)."""
    want = pin.get("version", "")
    try:
        return _uv_plan(pin, paths, say, zip_path=zip_path, older=older)
    except uvpin.Held as e:     # held or running is "could not look or replace", never "damaged"
        log.warn("uv_held", str(e))
        if zip_path is not None:
            # (`earlier`: what the recovery of an interrupted rollback already did in this run, said first,
            # as `wait_no_holders` does: "Nothing was changed" alone would be untrue after it)
            said = f"{e} {NOTHING_CHANGED} Nightshift was not stopped. {UV_HELD_WAY_OUT}"
            raise NsError("NS-E706", " ".join([*earlier, said])) from e
        return uvpin.Plan(paths.home, stays=f" uv stays as it is: {e}")
    except uvpin.NotHad as e:
        log.warn("uv_pin_not_had", str(e))
        if zip_path is not None:
            said = f"This update needs uv {want}. {e} {NOTHING_CHANGED}"
            raise NsError("NS-E708", " ".join([*earlier, said])) from e
        now = uvpin.report(home_uv(paths.home))[1] or "the version it has"
        why = f"{target} pins {want} and it could not be had"
        return uvpin.Plan(paths.home, stays=f" uv stays at {now} ({why}); {target} runs with it.")
    except Exception as e:      # (psutil inside `holders`, an OSError outside `prepare`'s own handlers)
        if zip_path is not None:
            raise               # (an update: before Nightshift is stopped and before any change)
        log.warn("uv_check_failed", f"{type(e).__name__}: {e}")
        now = uvpin.report(home_uv(paths.home))[1] or "the version it has"
        why = f"{target} pins {want or 'no version'}, and looking for it failed: {type(e).__name__}: {e}"
        return uvpin.Plan(paths.home, stays=f" uv stays at {now} ({why}); {target} runs with it.")


def _uv_plan(
    pin: dict[str, str], paths: Paths, say: Callable[[str], None], *,
    zip_path: Path | None, older: Mapping[str, str] | None,
) -> uvpin.Plan:
    """`uv_for` without its sentences: `uvpin.prepare` and the holder check of `bin\\uv`. Whatever it raises,
    `bin\\uv.next` is gone first (nothing was swapped yet, so `undo` only clears)."""
    # the `files` folder beside the zip as the updater has it, there or not (its path goes into NS-E708). The
    # Dashboard's "From a file" uploads the zip into <home>\data\updates (`svc_library.update_apply_file`: a
    # browser hands over bytes, not a path) and `--github` downloads into the same folder, so on those two
    # routes it is <home>\data\updates\files, never a folder beside the file the owner picked
    files = zip_path.parent / filesdir.FILES_DIR if zip_path is not None else None
    plan = uvpin.Plan(paths.home, older=older)
    try:
        plan = uvpin.prepare(
            pin, paths.home, fetch=releases.fetch_uv, files_root=files, say=say, older=older
        )
        # D-39a's holder check for `bin\uv`: a uv that still runs cannot be renamed. Looked at here, before
        # Nightshift is stopped, so the refusal (NS-E706) leaves everything running as it was
        dirs = [uvpin.uv_dir(paths.home, s) for s in (("", ".prev") if plan.how == "prev" else ("",))]
        busy = [h for d in dirs for h in holders(paths, root=d)] if plan.how else []
        if busy:
            raise uvpin.Held(f"uv is still running from {dirs[0]}: {'; '.join(str(h) for h in busy)}.")
        return plan
    except BaseException:
        plan.undo()
        raise


def uv_swap(
    plan: uvpin.Plan, paths: Paths, log: NsLogger, say: Callable[[str], None], stopped: str, *,
    soft: bool = False,
) -> None:
    """U5: the prepared uv into `bin\\uv`, before the repair record and the program swap. `stopped` is the
    sentence in force, which stays true with `UV_STOPPED` added. A rename that stays refused is `NS-E702`
    with its own words for an update (program and settings unchanged) and, with `soft` (a rollback), leaves
    the uv."""
    if not plan.how:
        return
    was = plan.was or "none"
    if_stopped = stopped + UV_STOPPED.format(want=plan.want, was=was)
    update_job.step(paths, f"Putting uv {plan.want} in place.", if_stopped.strip())
    try:
        said = plan.swap(rename_with_retry)
    except OSError as e:
        back = plan.undo()
        log.warn("uv_swap_refused", f"{e}{back}")
        if not soft:
            # NS-E702, not NS-E706: Nightshift was stopped by now, so "was not stopped" would be untrue; the
            # caller drops what this update wrote and `_closed` ends the sentence with what is in place
            raise NsError(
                "NS-E702",
                f"uv {plan.want} could not be put in place: Windows refused to rename a folder of "
                f"{uvpin.uv_dir(paths.home).parent} ({e}), so a program probably still holds it.{back} "
                f"The program and your settings were not changed. {UV_HELD_WAY_OUT}",
            ) from e
        plan.stays = f" uv stays at {was} (uv {plan.want} could not be put in place: {e})."
        if plan.not_back:       # (it is not as it was either: "stays" would be untrue, so said as it is)
            plan.stays = f" uv {plan.want} could not be put in place ({e}).{plan.not_back}"
        return
    say(said)
    log.info("uv_swapped", said, want=plan.want, was=was)


def uv_undo(plan: uvpin.Plan, log: NsLogger) -> str:
    """U6, U7: the uv that was there before the swap, back in `bin\\uv`; the sentence for the error ("" when
    nothing had been swapped). Never raises. A uv that could NOT be put back stays in `plan.not_back`: the
    caller's refusal carries it (`uv_not_back`)."""
    back = plan.undo(rename_with_retry)
    if back:
        log.warn("uv_put_back", back.strip())
    return back


def uv_not_back(detail: str, plan: uvpin.Plan) -> str:
    """`detail` of a refusal, made true for a uv that was swapped in and could not be put back by the
    `uv_undo` before it (`uvpin.Plan.not_back`): "Nothing was changed" would be untrue then, so the sentence
    keeps what is true (the program and the settings are as they were) and ends with what became of the uv and
    the way out (Repair; the same update or rollback run again also puts the right uv in place first).
    `detail` itself when the uv is as it was, or when the refusal already says it (`uv_swap`)."""
    left = plan.not_back
    if not left or left.strip() in detail:
        return detail
    # (the leads of NOTHING_CHANGED and of `_undo_settings`: what follows them stays true)
    for lead in ("Nothing was changed: the ", "Nothing else was changed: the "):
        detail = detail.replace(lead, "The ")
    return f"{_sentence(detail)}{left}"


@dataclass
class SyncPlan:
    """The uv command lines that fill every venv with the program in `app` (`resync_venvs` runs them, and
    the repair record holds exactly these, `write_record`): the exports first, then each venv's installs."""

    exports: list[tuple[str, list[str]]]
    installs: list[tuple[str, list[list[str]]]]

    def commands(self) -> list[tuple[str, list[str]]]:
        return [*self.exports, *((venv, cmd) for venv, cmds in self.installs for cmd in cmds)]


def sync_plan(program: Path, app: Path, paths: Paths, uv: str) -> SyncPlan:
    """The plan for the venvs that exist. `program` is the folder whose rule decides (it may still be
    `<app>.new` or `<app>.prev` when the record is written before the swap); every path in the commands is
    `app`, where that program will be when they run. Reads no lock and runs nothing."""
    dev = is_dev(paths)         # a dev install re-syncs the dev extras (no speech or GPU wheels)
    table = DEV_VENV_EXTRAS if dev else VENV_EXTRAS
    locked = deplock.follows_lock(program)
    plan = SyncPlan([], [])
    for venv in UPDATE_VENVS:
        py = paths.venvs / venv / "Scripts" / "python.exe"
        if not py.exists():
            continue
        if locked and venv not in NO_DEPS and venv in table:
            out = deplock.pins_file(paths.logs, venv)
            plan.exports.append((venv, [uv, *deplock.export_args(app, table[venv], out)]))
            cmds = [[uv, *deplock.install_args(py, out)], [uv, *deplock.app_args(py, app)]]
        elif locked:                # (tts, or a dev install's venv without a row: the program only)
            cmds = [[uv, *deplock.app_args(py, app)]]
        else:
            cmd = [uv, "pip", "install", "-e", f"{app}{extras_suffix(venv, dev=dev)}", "--python", str(py)]
            cmds = [[*cmd, "--no-deps"] if venv in NO_DEPS else cmd]
        plan.installs.append((venv, cmds))
    return plan


def write_record(
    paths: Paths, program: Path, app: Path, *, by: str, log: NsLogger, match: str | None = None
) -> bool:
    """W5 (D-39b): the repair record for the program now in `program` that will be in `app`, written before
    anything is changed for it. First the home's launch script is brought to the newest format either
    program has (it replays the record at the next start). True when a record is on disk; False when there
    is no venv to fill (an earlier record is deleted then). `OSError` when it cannot be written: the caller
    refuses, nothing changed."""
    for folder in dict.fromkeys([program, app]):
        try:
            shortcut_owner.install_stub(folder, paths.home)
        except OSError as e:    # the record still helps setup's checks; the sentences then name no stub route
            log.warn("launch_script_not_copied", str(e), program=str(folder))
    plan = sync_plan(program, app, paths, find_uv(paths) or str(home_uv(paths.home)))
    if not plan.installs:
        venvrepair.clear(paths.home)
        return False
    if match is None:       # the marker every updater and INSTALL.cmd write; a clone is matched by VERSION
        match = "marker" if (program / APP_MARKER).is_file() else "version"
    venvrepair.write(
        paths.home, app=app, for_app=app_fingerprint(program), version=current_version(program),
        uv=plan.installs[0][1][0][0], env=uv_env(paths.home), commands=plan.commands(), by=by, match=match,
    )
    log.info("venv_record_written", by=by, app=str(app), venvs=[v for v, _ in plan.installs])
    return True


class RecordLeft(OSError):
    """W7 could not end the record: its delete stayed refused and marking it finished failed too. Every
    start refuses while it is there, so the run stops here (before any check that starts the engine), and
    `sentence` says so with the way out."""

    def __init__(self, sentence: str) -> None:
        super().__init__(sentence)
        self.sentence = sentence


def clear_record(paths: Paths, app: Path, log: NsLogger) -> None:
    """W7: every venv is filled for the program in place, so the record goes (`venvrepair.clear`: the delete
    retried, then marked finished). `RecordLeft` when neither worked: the caller must not go on to
    `ns verify --quick` (refused by the record) as if it were gone, and must not take it for a failed
    sync either (that would roll a good update back)."""
    try:
        how = venvrepair.clear(paths.home)
    except OSError as e:
        log.error("venv_record_left", str(e), record=str(venvrepair.record_path(paths.home)))
        raise RecordLeft(venvrepair.left_sentence(paths.home, app, str(e))) from e
    if how == "marked":
        log.warn("venv_record_marked_finished", "its delete was refused; marked finished",
                 record=str(venvrepair.record_path(paths.home)))


def drop_record(paths: Paths, log: NsLogger) -> None:
    """The record of a program that never got to `<app>` (a swap that failed back) is stale: the gates
    ignore it, and the next writer replaces it. A clear that fails is only logged."""
    try:
        venvrepair.clear(paths.home)
    except OSError as e:
        log.warn("venv_record_stale", f"not deleted: {e}")


def record_left_error(lead: str, e: RecordLeft, *, updated: bool) -> NsError:
    """The NS-E702 of a run whose program and environments are in place but whose record could not be
    ended: nothing was checked or started (`record_left` keeps the worker from a start that would be
    refused). `updated`: the program in place is the one this run went to."""
    return NsError("NS-E702", f"{lead}{e.sentence} {update_job.NOT_STARTED}", where=e.sentence,
                   record_left=True, updated=updated)


def drop_stale_record(paths: Paths, app: Path, log: NsLogger) -> None:
    """A record written for another program than the one in `app` (a later INSTALL.cmd or update) is
    stale: deleted, with one log line (card D-39 S2). One for this program stays until this run replaces
    it."""
    try:
        record = venvrepair.read(paths.home)
    except ValueError as e:
        record, why = {}, str(e)
    else:
        if record is None or venvrepair.matches(record, app):
            return
        why = f"written for {record.get('version') or 'another program'} at {record.get('app')}"
    try:
        venvrepair.clear(paths.home)
    except OSError as e:
        log.warn("venv_record_stale", f"not deleted: {e}", why=why)
        return
    log.info("venv_record_stale", f"deleted: {why}")


def resync_venvs(
    app: Path,
    paths: Paths,
    *,
    uv: str | None = None,
    run: Callable[[list[str]], tuple[int, str]] | None = None,
    free: Callable[[Path], list[tuple[Path, Path]]] | None = None,
    tries: int = SYNC_TRIES,
    pause_s: float = SYNC_PAUSE_S,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] | None = None,
) -> list[str]:
    """Fill every venv that exists with the packages of the program in `app`; `NS-E702` on failure.

    A venv whose install fails on a file in use (uv's text says so, or a program runs from that venv:
    `holders`) is tried `tries` times, `pause_s` apart, each wait told through `say` with the programs
    named; any other failure is not retried. The NS-E702 carries `left` (that venv and the ones after it),
    `done`, `tail` (uv's last lines) and `holders` in its data, for the caller's sentence.

    By the rule of the program in `app` (`deplock.follows_lock`), which need not be this updater's own:

    - it has a lock (every release from the first locked one): each venv's extras are exported from `uv.lock`
      with hashes (`logs/pins-<venv>.txt`), installed with `--require-hashes`, and the program is added with
      `--no-deps`. The lock is checked and every venv's set is exported BEFORE the first venv is touched, so
      a missing or stale lock changes no environment;
    - it is older (0.1.14, the 0.1.15 candidates up to rc3): `uv pip install -e <app>[extras]`, as that
      release installed itself.

    The `tts` venv is outside the lock in both cases (its packages are the manifest's pins): only the program
    is installed again, `--no-deps`. A failure in one venv stops there: venvs filled before it stay filled,
    and running the command again fills every venv again (uv skips what is already in place).
    """
    runner = run or (lambda cmd: _run(cmd, uv_env(paths.home)))
    free_up = free or free_entry_points
    exe = uv if uv is not None else find_uv(paths)
    venvs = [v for v in UPDATE_VENVS if (paths.venvs / v / "Scripts" / "python.exe").exists()]
    if not venvs:
        return []
    if exe is None:
        raise NsError(
            "NS-E702", f"uv was not found at {home_uv(paths.home)} or on PATH; cannot re-sync the venvs"
        )
    if deplock.follows_lock(app):
        stale = deplock.problem(app)
        if stale is not None:
            raise NsError("NS-E702", f"{stale} {deplock.NO_VENV_CHANGED}")
    plan = sync_plan(app, app, paths, exe)     # (the same commands the repair record holds)
    if plan.exports:
        paths.logs.mkdir(parents=True, exist_ok=True)
    for venv, cmd in plan.exports:
        rc, tail = runner(cmd)
        if rc != 0:
            raise NsError(
                "NS-E702",
                f"uv could not read the locked packages of venv {venv} from {app / deplock.LOCK_NAME}: "
                f"{tail}. {deplock.NO_VENV_CHANGED}",
            )
    done: list[str] = []
    for venv, cmds in plan.installs:
        for attempt in range(1, max(1, tries) + 1):
            moved = free_up(paths.venvs / venv)
            failed: str | None = None
            for cmd in cmds:
                rc, tail = runner(cmd)
                if rc != 0:
                    restore_entry_points(moved)
                    failed = tail
                    break
            if failed is None:
                finish_entry_points(moved)
                break
            using = [str(h) for h in holders(paths, venv)]
            in_use = bool(using) or any(sign in failed.lower() for sign in HELD_SIGNS)
            if attempt >= tries or not in_use:
                raise NsError(
                    "NS-E702", f"uv pip install failed for venv {venv}: {failed}",
                    left=venvs[venvs.index(venv):], done=list(done), tail=failed, holders=using,
                )
            who = "; ".join(using) or "a file in it is held open"
            line = (
                f"The Python environment '{venv}' is in use ({who}): trying again in {pause_s:g} s "
                f"(try {attempt} of {tries})."
            )
            NsLogger("update", paths.logs).warn("sync_retry", line, venv=venv, attempt=attempt)
            if say is not None:
                say(line)
            sleep(pause_s)
        done.append(venv)
    return done


def _run(cmd: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1800, check=False, env=child_env(env),
            creationflags=window_flags(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return r.returncode, " | ".join((r.stderr or r.stdout).strip().splitlines()[-3:])


def _failed_rows(paths: Paths, since: float) -> list[dict[str, Any]]:
    """The failed rows of the verify step just run (`logs\\verify-report.json`, written at or after `since`:
    an older report is not this run's). Empty when there is none to read."""
    f = paths.logs / "verify-report.json"
    try:
        if f.stat().st_mtime < since - 1:
            return []
        data = json.loads(read_text_retry(f, "utf-8-sig"))
    except (OSError, ValueError):
        return []
    checks = data.get("checks") if isinstance(data, dict) else None
    rows = checks if isinstance(checks, list) else []
    return [c for c in rows if isinstance(c, dict) and c.get("passed") is False]


#: How often, and after what pause, the check of a new version is run again when nothing but the graphics
#: card's memory, held by other programs, failed it.
MEMORY_TRIES, MEMORY_PAUSE_S = 2, 45.0
_IDLE_ROWS = (names.VRAM_IDLE, "bench.idle_vram_mb")


def only_memory(rows: list[dict[str, Any]]) -> bool:
    """08a-02: every failed row is about the card's memory and none about the program: a model that other
    programs left no room for (NS-E208), the rows that only lacked that model, and the memory in use after
    the unload, which another program's use moves as well."""
    full = {str(c.get("name")) for c in rows if str(c.get("log") or "").startswith("NS-E208")}

    def is_memory(c: dict[str, Any]) -> bool:
        if c.get("name") in full or c.get("name") in _IDLE_ROWS:
            return True
        lacked = re.search(r" is not available \(see the (\S+) check\)", str(c.get("log") or ""))
        return lacked is not None and lacked[1] in full

    return bool(rows) and all(is_memory(c) for c in rows)


def _check_new(paths: Paths, app: Path, env: UpdateEnv, log: NsLogger) -> list[str]:
    """The check of the version just put in place: what to tell the owner, or the error that puts the
    previous version back.

    A card whose memory a game or a browser holds says nothing about the new version (08a-02): the check is
    run again, and when only that still fails the update stays. Not when this update changed the story model:
    then the card may be too small for it, and only the former model is known to run here."""
    first = since = time.time()
    good = env.verify(app)
    for _ in range(MEMORY_TRIES):
        if good or not only_memory(_failed_rows(paths, since)):
            break
        log.warn("update_check_memory", verify_failed(paths, since))
        env.say(f"Other programs use the graphics card's memory. The check runs again in "
                f"{MEMORY_PAUSE_S:.0f} seconds: close games and browsers with many tabs.")
        env.pause(MEMORY_PAUSE_S)
        since = time.time()
        good = env.verify(app)
    swap = modelswap.result_since(paths, first)
    notes = [swap.said] if swap.said else []
    if good:
        return notes
    if swap.state == modelswap.MOVED or not only_memory(_failed_rows(paths, since)):
        raise _verify_error(paths, since)
    log.warn("update_kept_memory", verify_failed(paths, since))
    return [*notes, "warning: the new version is in place, but its check could not finish because other "
            "programs used the graphics card's memory. Close them and run 'ns verify --quick': "
            f"{verify_failed(paths, since)}"]


def verify_failed(paths: Paths, since: float) -> str:
    """F67: which checks of the verify step just run failed, with their numbers and log line, from the report
    it wrote (`logs\\verify-report.json`, written at or after `since`: an older report is not this run's).
    "" when there is none to read (the step then failed before writing it)."""
    out: list[str] = []
    for c in _failed_rows(paths, since):
        line = str(c.get("name") or "a check")
        measured = [f"{c['value']}"] if c.get("value") is not None else []
        if c.get("limit"):
            measured.append(f"limit {c['limit']}")
        if measured:
            line += f" ({', '.join(measured)})"
        if c.get("log"):
            line += f": {str(c['log']).strip()[:400]}"      # (one check's own words, not a whole traceback)
        out.append(line)
    return "; ".join(out)


def _verify_error(paths: Paths, since: float) -> NsError:
    failed = verify_failed(paths, since)
    tail = f": {failed}" if failed else " (it wrote no report: see logs\\verify-*.log)"
    return NsError("NS-E702", f"ns verify --quick failed on the new version{tail}")


def verify_quick(app: Path, python: str | None = None) -> bool:
    """`ns verify --quick` with the new code (a fresh interpreter in the app directory).

    `python` is the supervisor venv's interpreter, which the re-sync just brought up to date. The default,
    this process's own interpreter, is wrong in the update worker: that runs from a copy of the venv made
    before the re-sync and would not see a dependency the new version added.
    """
    r = subprocess.run(
        [python or sys.executable, "-m", "ns_supervisor.cli", "verify", "--quick"],
        cwd=str(app),
        check=False,
        env=child_env(),
        creationflags=window_flags(),   # a terminal: 0, its lines are seen; the update worker: no window
    )
    return r.returncode == 0


# --------------------------------------------------------------------------------------------------------
# a cloned-repo install: `ns update --git [--channel stable|main]`
# --------------------------------------------------------------------------------------------------------
CHANNELS = ("stable", "main")
GitRun = Callable[[list[str]], tuple[int, str]]


def _git_run(app: Path) -> GitRun:
    exe = shutil.which("git")

    def run(args: list[str]) -> tuple[int, str]:
        if exe is None:
            return 127, "git was not found on PATH"
        try:
            r = subprocess.run(
                [exe, "-C", str(app), *args], capture_output=True, text=True, timeout=900, check=False,
                env=child_env(), creationflags=window_flags(),
            )
        except (OSError, subprocess.SubprocessError) as e:
            return 1, str(e)
        return r.returncode, (r.stdout.strip() or r.stderr.strip())

    return run


def git_update(
    app: Path,
    env: UpdateEnv,
    *,
    paths: Paths,
    channel: str = "stable",
    latest_tag: Callable[[], str] | None = None,
    git: GitRun | None = None,
) -> UpdateResult:
    """`_git_update`, with every NS-E702 ending in what is in place (`_closed`)."""
    return _closed(
        lambda: _git_update(app, env, paths=paths, channel=channel, latest_tag=latest_tag, git=git),
        paths,
        app,
    )


def _git_update(
    app: Path,
    env: UpdateEnv,
    *,
    paths: Paths,
    channel: str = "stable",
    latest_tag: Callable[[], str] | None = None,
    git: GitRun | None = None,
) -> UpdateResult:
    """Update a cloned-repo install: fetch, move to the newest release tag (`stable`) or `origin/main`
    (`main`), re-sync the venvs, verify, and go back to the previous commit if any step fails (`NS-E702`).

    Refuses when the working tree has local changes to tracked files (nothing is touched then).
    """
    if channel not in CHANNELS:
        raise NsError("NS-E702", f"unknown channel {channel!r}; choose stable or main")
    app = app.absolute()
    if not (app / ".git").exists():
        raise NsError("NS-E702", f"{app} is not a git clone; use --github or an update zip instead")
    if git is None and shutil.which("git") is None:
        raise NsError("NS-E702", NO_GIT_HINT)
    run = git or _git_run(app)
    log = NsLogger("update", paths.logs)
    first_start.settled(paths.config)  # a failed git update puts the settings back itself
    old_version = current_version(app)
    code, head = run(["rev-parse", "HEAD"])
    if code != 0:
        raise NsError("NS-E702", f"git rev-parse failed: {head}")
    code, dirty = run(["status", "--porcelain", "--untracked-files=no"])
    if code != 0 or dirty:
        raise NsError("NS-E702", "this copy has local changes to tracked files; commit or discard them first")
    code, out = run(["fetch", "--tags", "--prune", "origin"])
    if code != 0:
        raise NsError("NS-E105", f"git fetch failed: {out}")
    if channel == "stable":
        tag = (latest_tag or (lambda: _latest_release_tag()))()
        target = ["checkout", "--detach", tag]
    else:
        target = ["checkout", "--detach", "origin/main"]
    leave_app(app, paths)
    log.info("git_update_start", channel=channel, old=old_version, head=head[:12])
    env.stop()
    wait_no_holders(paths, env.holder_wait_s, say=env.say)
    try:        # a failed update puts these back (a git install has no program backup to pair a copy with)
        before = config_snapshot.capture(paths.config)
    except config_snapshot.SnapshotError as e:
        log.error("settings_copy_failed", str(e))
        raise NsError(
            "NS-E702", f"could not read your settings files before the update ({e}). {SETTINGS_REFUSED}"
        ) from e
    code, out = run(target)
    if code != 0:
        raise NsError("NS-E702", f"git {' '.join(target)} failed: {out}")
    again = f"run 'ns update --git --detach'. {DETACH_RESULT}"
    try:        # (after the checkout: the commands follow the commit's own rule; a clone has no marker)
        recorded = write_record(paths, app, app, by="git", log=log, match="version")
    except OSError as e:
        log.error("venv_record_failed", str(e))
        run(["checkout", "--detach", head])
        raise NsError(
            "NS-E702",
            f"could not record the update before refreshing the Python environments ({e}). The previous "
            f"commit ({old_version}) is checked out again; nothing else was changed.",
        ) from e
    update_job.step(
        paths, "Refreshing the Python environments.",
        "The update stopped after the newer program was checked out, while it was refreshing or checking "
        "the Python environments. To fill every environment: " + finish_way_out(paths, recorded, again),
    )
    at = "the refresh of the Python environments"
    try:
        env.sync(app)
        clear_record(paths, app, log)
        at = "the check of the new version"
        checked = _check_new(paths, app, env, log)
        at = "the re-registration of the nightly task"
        notes = checked + env.reregister(app) + _voice_notes(paths)
    except RecordLeft as e:     # the commit and its environments are good: not undone, nothing started
        raise record_left_error(
            f"The update to {current_version(app)} was applied (was {old_version}). ", e, updated=True
        ) from e
    except Exception as e:  # any step failing after the move goes back to the previous commit
        log.error("git_update_failed", str(e))
        run(["checkout", "--detach", head])
        try:
            recorded = write_record(paths, app, app, by="git", log=log, match="version")
        except OSError as e4:
            recorded = False
            log.error("venv_record_failed", str(e4))
        put_back = _put_settings_back(paths, before, log, None)
        detail = e.detail if isinstance(e, NsError) else f"{type(e).__name__}: {e}"
        failed = f"The update failed at {at}: {_sentence(detail)}{put_back} "
        try:
            env.sync(app)
            clear_record(paths, app, log)
        except RecordLeft as e2:
            raise record_left_error(
                f"{failed}The previous commit ({old_version}) is checked out again. ", e2, updated=False
            ) from e
        except Exception as e2:  # the commit is back, an environment is not: said, and nothing is started
            log.error("rollback_sync_failed", str(e2))
            raise _unfinished(
                f"{failed}The previous commit ({old_version}) is checked out again, but ", e2,
                target=old_version, other="the newer version",
                way_out=finish_way_out(
                    paths, recorded, f"run 'ns update --git --detach' again. {DETACH_RESULT}"
                ),
                paths=paths,
            ) from e
        back = f"The previous commit ({old_version}) is checked out again, with its Python environments."
        raise NsError("NS-E702", failed + back, where=back) from e
    new_version = current_version(app)
    log.info("git_update_done", old=old_version, new=new_version)
    return UpdateResult(
        old_version,
        new_version,
        [f"channel {channel}", *notes, GIT_NO_COPY_NOTE],
        release_notes(app, new_version),
    )


def _latest_release_tag() -> str:
    from ns_supervisor import releases

    return releases.fetch_latest().tag
