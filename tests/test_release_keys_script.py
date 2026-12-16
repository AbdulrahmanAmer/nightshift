"""Card update-signing: `dev/release_keys.ps1 -Create`, the owner's one step, run under Windows PowerShell 5.1.

Every outward effect is on a stand-in (`-DryRun -GhExe -KeysFile`): `gh` is a recorder, the keys file is a copy
with no key in it, the backup folder is a temporary one, and Python is called through a wrapper that writes
down its arguments. Without `-DryRun` a test run is refused before anything, so no test reaches the real
GitHub secret or this checkout. The keys made here are thrown away with the folders.
"""
# ruff: noqa: E501

from __future__ import annotations

import base64
import json
import os
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from ns_supervisor import pwsh
from tests.test_update_signing import ROOT, key_of, sigcheck

needs_powershell = pytest.mark.skipif(pwsh.find_powershell() is None, reason="powershell not on PATH")
SCRIPT = ROOT / "dev" / "release_keys.ps1"
BACKUP_NAME = "nightshift-release-backup-key.txt"
#: What the `gh repo view` stand-in answers: the script takes the repository's name from gh, it has no copy.
GH_REPO = "test-owner/nightshift-fork"
SECRET_CALL = ["secret", "set", "NS_RELEASE_SIGNING_KEY", "--repo", GH_REPO]
GH = """import json, os, sys
argv = sys.argv[1:]
given = sys.stdin.read() if argv[:2] == ["secret", "set"] else ""
probe = os.environ.get("GH_PROBE", "")
seen = ""
if argv[:2] == ["secret", "set"] and probe and os.path.isfile(probe):
    with open(probe, encoding="ascii") as fh:
        seen = fh.read()
if argv[:2] == ["repo", "view"] and os.environ.get("GH_FAIL") != "repo":
    print("test-owner/nightshift-fork")
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "gh-calls.jsonl"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv, "stdin": given, "backup_seen": seen}) + "\\n")
sys.exit(1 if os.environ.get("GH_FAIL") == argv[0] else 0)
"""


class Rig:
    """A backup folder, a keys file with no key, and the stand-ins for `gh` and Python."""

    def __init__(self, folder: Path) -> None:
        self.tools, self.backup, self.keys = folder / "tools", folder / "usb", folder / "checkout" / "release_keys.py"
        self.appdata = folder / "appdata"
        for made in (self.tools, self.backup, self.keys.parent, self.appdata):
            made.mkdir(parents=True)
        (self.tools / "gh.py").write_text(GH, encoding="utf-8")
        self.gh, self.py = self.tools / "gh.cmd", self.tools / "py.cmd"
        self.gh.write_text(f'@"{sys.executable}" "{self.tools / "gh.py"}" %*\r\n', encoding="ascii", newline="")
        wrapper = f'@echo off\r\necho %*>>"{self.tools / "py-args.txt"}"\r\n"{sys.executable}" %*\r\n'
        self.py.write_text(wrapper, encoding="ascii", newline="")
        text = (ROOT / "ns_common" / "release_keys.py").read_text(encoding="utf-8") if sigcheck else ""
        empty = re.sub(r"(?s)(# BEGIN TRUSTED[^\n]*\n).*?(# END TRUSTED)", r"\1TRUSTED: dict[str, str] = {}\n\2", text)
        self.keys.write_text(empty, encoding="utf-8", newline="\n")
        self.backup_file = self.backup / BACKUP_NAME

    @property
    def default_folder(self) -> Path:
        """Where the script saves the backup when no folder is named: under the LOCALAPPDATA this run is given."""
        return self.appdata / "Nightshift release key"  # not under `Nightshift`: an uninstall clears that

    def run(self, *, dry: bool = True, backup: Path | None = None, default: bool = False, extra: tuple[str, ...] = (),
            **env: str) -> subprocess.CompletedProcess[str]:
        argv = [str(pwsh.find_powershell()), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                str(SCRIPT), "-Create", *extra]  # fmt: skip
        if not default:
            argv += ["-BackupFolder", str(backup or self.backup)]
        env = {"LOCALAPPDATA": str(self.appdata), **env}
        if dry:
            argv += ["-DryRun", "-GhExe", str(self.gh), "-KeysFile", str(self.keys), "-Python", str(self.py)]
        return subprocess.run(argv, capture_output=True, text=True, timeout=180, env={**os.environ, **env}, check=False)

    def calls(self, what: str | None = None) -> list[dict[str, Any]]:
        log = self.tools / "gh-calls.jsonl"
        made = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
        return [c for c in made if what is None or c["argv"][0] == what]

    def trusted(self) -> dict[str, str]:
        return runpy.run_path(str(self.keys))["TRUSTED"]


def key_in(path: Path) -> bytes:
    lines = [ln for ln in path.read_text(encoding="ascii").splitlines() if ln and not ln.startswith("#")]
    assert len(lines) == 1, lines
    return base64.b64decode(lines[0], validate=True)


@needs_powershell
def test_create_hands_the_seed_to_gh_on_stdin_only(tmp_path: Path) -> None:
    assert SCRIPT.is_file() and sigcheck is not None, "dev/release_keys.ps1 is missing"
    rig = Rig(tmp_path)
    done = rig.run()
    said = done.stdout + done.stderr
    assert done.returncode == 0, said
    assert [c["argv"] for c in rig.calls("secret")] == [SECRET_CALL]  # the name and the repository, no value
    primary = base64.b64decode(rig.calls("secret")[0]["stdin"].strip(), validate=True)
    backup = key_in(rig.backup_file)
    assert len(primary) == 32 == len(backup) and primary != backup
    assert [p.name for p in rig.backup.iterdir()] == [BACKUP_NAME]  # written to the folder given, and only there
    assert list(rig.trusted().items()) == [key_of(primary), key_of(backup)]  # the public halves, primary first
    # nothing secret anywhere else: not printed, not an argument of gh or Python, not in the keys file
    secret = [base64.b64encode(k).decode("ascii") for k in (primary, backup)] + [primary.hex(), backup.hex()]
    elsewhere = said + (rig.tools / "py-args.txt").read_text(encoding="ascii", errors="replace")
    elsewhere += rig.keys.read_text(encoding="utf-8") + json.dumps([c["argv"] for c in rig.calls()])
    assert not [s for s in secret if s in elsewhere]
    assert key_of(primary)[0] in said and key_of(backup)[0] in said
    assert "it is the only way to sign a release if the GitHub secret is lost" in said and str(rig.backup_file) in said


@needs_powershell
def test_create_refuses_a_second_run_a_kept_backup_file_and_a_real_run_under_a_test(tmp_path: Path) -> None:
    assert SCRIPT.is_file(), "dev/release_keys.ps1 is missing"
    rig = Rig(tmp_path / "a")
    real = rig.run(dry=False)  # no -DryRun: a test run stops before the real gh and this checkout
    assert real.returncode == 1 and "-DryRun" in real.stdout and rig.calls() == [] and not rig.backup_file.exists()
    assert rig.run().returncode == 0
    state = (rig.keys.read_bytes(), rig.backup_file.read_bytes(), len(rig.calls()))
    again = rig.run()  # run twice: the keys exist
    assert again.returncode == 1 and "already exist" in again.stdout and '"Lost key"' in again.stdout
    assert (rig.keys.read_bytes(), rig.backup_file.read_bytes(), len(rig.calls())) == state
    kept = Rig(tmp_path / "b")
    kept.backup_file.write_text("mine\n", encoding="ascii")  # a file of that name that is no key of ours: never touched
    done = kept.run()
    assert done.returncode == 1 and str(kept.backup_file) in done.stdout and "Nothing was changed" in done.stdout
    assert "never overwrites" in done.stdout
    assert kept.backup_file.read_text(encoding="ascii") == "mine\n" and kept.trusted() == {} and not kept.calls("secret")
    for n, bad in enumerate((tmp_path / "not there", ROOT / "dev")):  # no such folder; one inside the checkout
        try:
            done = Rig(tmp_path / f"c{n}").run(backup=bad)
            assert done.returncode == 1 and "Nothing was changed" in done.stdout and not (bad / BACKUP_NAME).exists()
        finally:
            (bad / BACKUP_NAME).unlink(missing_ok=True)


@needs_powershell
def test_a_failed_secret_step_keeps_the_backup_pins_nothing_and_the_next_run_goes_on_from_it(tmp_path: Path) -> None:
    assert SCRIPT.is_file(), "dev/release_keys.ps1 is missing"
    rig = Rig(tmp_path / "a")
    failed = rig.run(GH_FAIL="secret")  # gh cannot set the secret (no rights, no network)
    said = failed.stdout
    assert failed.returncode == 1 and len(rig.calls("secret")) == 1
    # the refusal says it plainly: the backup is kept, nothing is pinned, and what this GitHub account must have
    assert str(rig.backup_file) in said and "kept" in said and "nothing is pinned" in said
    assert "write access" in said and "repo scope" in said and "gh auth refresh" in said, said
    assert rig.trusted() == {}
    saved = rig.backup_file.read_bytes()
    saved_key = key_in(rig.backup_file)
    again = rig.run()  # a second run goes on from the saved backup: it makes no other backup key
    assert again.returncode == 0, again.stdout + again.stderr
    assert rig.backup_file.read_bytes() == saved and len(rig.calls("secret")) == 2
    primary = base64.b64decode(rig.calls("secret")[1]["stdin"].strip(), validate=True)
    assert list(rig.trusted().items()) == [key_of(primary), key_of(saved_key)] and primary != saved_key
    signed_out = Rig(tmp_path / "b").run(GH_FAIL="auth")  # gh is not signed in: stopped before a key is made
    assert signed_out.returncode == 1 and "gh auth login" in signed_out.stdout and "Nothing was changed" in signed_out.stdout


@needs_powershell
def test_with_no_backup_folder_the_backup_is_saved_by_itself_and_read_back_before_the_secret(tmp_path: Path) -> None:
    """11-12: no step of the owner. The default folder is outside the repository, only this Windows account can
    read it, and the backup is on disk (and read back) before gh is asked to set the secret."""
    assert SCRIPT.is_file(), "dev/release_keys.ps1 is missing"
    rig = Rig(tmp_path)
    probe = rig.default_folder / BACKUP_NAME
    done = rig.run(default=True, GH_PROBE=str(probe))
    said = done.stdout + done.stderr
    assert done.returncode == 0, said
    assert [p.name for p in rig.default_folder.iterdir()] == [BACKUP_NAME] and not list(rig.backup.iterdir())
    assert not str(rig.default_folder).lower().startswith(str(ROOT).lower())  # outside the repository
    call = rig.calls("secret")[0]
    assert call["argv"] == SECRET_CALL and call["backup_seen"] == probe.read_text(encoding="ascii")  # there before gh
    primary = base64.b64decode(call["stdin"].strip(), validate=True)
    backup = key_in(probe)
    assert list(rig.trusted().items()) == [key_of(primary), key_of(backup)]
    secret = [base64.b64encode(k).decode("ascii") for k in (primary, backup)] + [primary.hex(), backup.hex()]
    elsewhere = said + (rig.tools / "py-args.txt").read_text(encoding="ascii", errors="replace") + rig.keys.read_text(encoding="utf-8")
    elsewhere += json.dumps([c["argv"] for c in rig.calls()])
    assert not [s for s in secret if s in elsewhere]
    leftovers = [p for p in (tmp_path).rglob("*") if p.is_file() and p.suffix in (".tmp", ".new")]
    assert leftovers == []  # no temporary file with a key (or anything)
    assert str(probe) in said and "Nothing for you to do" in said
    # only this Windows account can read the folder: its access list is its own (not inherited), one rule, this user
    listed = subprocess.run([str(pwsh.find_powershell()), "-NoProfile", "-NonInteractive", "-Command",
                             "$a = Get-Acl -LiteralPath $env:ACL_OF; $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
                             "$r = @($a.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])); "
                             "Write-Output ($a.AreAccessRulesProtected.ToString() + ' ' + $r.Count + ' ' + ($r[0].IdentityReference.Value -eq $me) + ' ' + $r[0].AccessControlType)",
                            ], capture_output=True, text=True, timeout=120, check=False, env={**os.environ, "ACL_OF": str(rig.default_folder)})  # fmt: skip
    assert listed.stdout.split() == ["True", "1", "True", "Allow"], listed.stdout + listed.stderr


@needs_powershell
def test_an_existing_key_or_backup_is_never_overwritten_and_if_missing_only_says_so(tmp_path: Path) -> None:
    assert SCRIPT.is_file(), "dev/release_keys.ps1 is missing"
    rig = Rig(tmp_path / "a")
    assert rig.run(default=True).returncode == 0
    state = (rig.keys.read_bytes(), (rig.default_folder / BACKUP_NAME).read_bytes(), len(rig.calls()))
    noop = rig.run(default=True, extra=("-IfMissing",))  # the release preparation asks again: nothing to do
    assert noop.returncode == 0 and "already exist" in noop.stdout and "Nothing to do" in noop.stdout, noop.stdout
    refused = rig.run(default=True)  # a plain second run still refuses
    assert refused.returncode == 1 and "already exist" in refused.stdout
    assert (rig.keys.read_bytes(), (rig.default_folder / BACKUP_NAME).read_bytes(), len(rig.calls())) == state
    other = Rig(tmp_path / "b")  # a file that is not a key of ours sits in the default folder: kept as it is
    other.default_folder.mkdir(parents=True)
    (other.default_folder / BACKUP_NAME).write_text("# not ours\nmine\n", encoding="ascii")
    done = other.run(default=True)
    assert done.returncode == 1 and "never overwrites" in done.stdout and other.calls("secret") == []
    assert (other.default_folder / BACKUP_NAME).read_text(encoding="ascii") == "# not ours\nmine\n" and other.trusted() == {}


@needs_powershell
def test_the_repository_name_comes_from_gh_and_not_from_the_script(tmp_path: Path) -> None:
    """11-15: no account name is written in the script. When gh cannot say which repository this checkout is,
    the script stops before it makes a key, says so, and changes nothing."""
    assert not re.search(r'\$Repo\s*=\s*"[^"]*/', SCRIPT.read_text(encoding="ascii")), "a repository name is written in the script"
    rig = Rig(tmp_path / "a")
    unknown = rig.run(GH_FAIL="repo")  # gh does not know the repository (no remote, no network)
    assert unknown.returncode == 1 and "Nothing was changed" in unknown.stdout, unknown.stdout
    assert "repository" in unknown.stdout and "gh repo view" in unknown.stdout, unknown.stdout
    assert rig.calls("secret") == [] and not rig.backup_file.exists() and rig.trusted() == {}
    done = rig.run()  # told the name, it uses it and nothing else
    assert done.returncode == 0, done.stdout
    assert rig.calls("secret")[0]["argv"][-1] == GH_REPO and GH_REPO in done.stdout
