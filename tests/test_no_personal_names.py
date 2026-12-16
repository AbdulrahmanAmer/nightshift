"""11-15 and T16: the repository's account name has one configured place in code (`ns_supervisor/releases.py`
`REPO`), and no personal name or profile path of the owner's PC sits in tests, launchers, release tooling or
proofs. Files that still carry the public repository address as a link (the docs, the installer, the manifest)
are listed by name below: a new file that spells it fails here instead of copying it again.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from ns_supervisor import releases

ROOT = Path(__file__).resolve().parents[1]
OWNER = releases.REPO.split("/")[0]
#: the owner's short first name, joined here so this file does not spell it
FIRST_NAME = "Ab" + "do"

#: Files and folders that may name the account: the repository address as a link or a pinned download (the
#: docs, the manifest, the installer's bundle download, the User-Agent of the stock-footage client).
ADDRESS_OK = (
    "docs/", "BUILD_SPEC.md", "BUILD_SPEC_v1.md", "CHANGELOG.md", "manifest.json", "installer/",
    "ns_common/stock_answer.py", "ns_supervisor/releases.py",
)  # fmt: skip
#: Files that may hold the first name as a sample "owner" in a demo (the installer and dashboard demo data).
NAME_OK = ("installer/", "ns_dashboard/", "docs/")


def _tracked() -> list[str]:
    done = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        pytest.skip("not a git checkout")
    skipped = (".lock", ".png", ".ico", ".woff2", ".zip")
    return [p for p in done.stdout.splitlines() if not p.endswith(skipped)]


def _hits(word: str, allowed: tuple[str, ...]) -> list[str]:
    found = []
    for name in _tracked():
        if name.startswith(allowed) or name == Path(__file__).name:
            continue
        try:
            text = (ROOT / name).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if re.search(rf"\b{re.escape(word)}\b", text, re.IGNORECASE):  # a whole word: "abdomen" is none
            found.append(name)
    return found


def test_the_account_name_is_spelled_only_where_the_repository_address_is_needed() -> None:
    assert _hits(OWNER, ADDRESS_OK) == []


def test_the_owners_first_name_is_not_in_tests_tools_or_launchers() -> None:
    assert _hits(FIRST_NAME, NAME_OK) == []
