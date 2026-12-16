# ruff: noqa: E501
"""The dashboard pages' decisions, run for real (T14a).

The decisions the pages make (what a failed load shows, what the Create form keeps, what a job row says) are small pure
functions in `ns_dashboard/ui/src/lib`. Each test bundles a few lines of TypeScript that import them with the esbuild that
vite ships, runs the bundle with node and reads the JSON it prints. Nothing is searched for in the source text: the
function is called and its answer is compared.

Needs `ns_dashboard/ui/node_modules` (never installed by a test) and `node`; without them the tests are skipped with the
reason, so an empty check cannot pass for a run that did not happen.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

UI = Path(__file__).resolve().parents[1] / "ns_dashboard" / "ui"
SRC = UI / "src"
ESBUILD = UI / "node_modules" / "esbuild" / "bin" / "esbuild"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    NODE is None or not ESBUILD.exists(), reason="node or ns_dashboard/ui/node_modules/esbuild is missing"
)


def run_ts(tmp_path: Path, body: str) -> object:
    """Bundle `body` (TypeScript that imports from `@/` = ui/src and ends with `console.log(JSON.stringify(...))`) and run it."""
    entry = tmp_path / "entry.ts"
    entry.write_text(body.replace('"@/', f'"{SRC.as_posix()}/'), encoding="utf-8")
    out = tmp_path / "entry.mjs"
    build = subprocess.run(
        [NODE, str(ESBUILD), str(entry), "--bundle", "--platform=node", "--format=esm", f"--outfile={out}", "--log-level=warning"],
        capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    assert build.returncode == 0, build.stderr
    ran = subprocess.run([NODE, str(out)], capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert ran.returncode == 0, ran.stderr
    return json.loads(ran.stdout)


# ---------------------------------------------------------------- 09-04 failed loads are not empty states

def test_failed_load_keeps_the_last_good_data_and_says_so(tmp_path: Path):
    got = run_ts(tmp_path, """
import { loadReduce, loadView, type LoadState } from "@/lib/loadState";
let s: LoadState<string[]> = { data: [], error: null, loading: false, scope: "" };
const step = (e: any) => { s = loadReduce(s, e); return JSON.parse(JSON.stringify(s)); };
const a = step({ type: "start", scope: "", fallback: [] });
const b = step({ type: "ok", data: ["one", "two"] });
const c = step({ type: "start", scope: "", fallback: [] });
const d = step({ type: "fail", error: "The engine did not answer" });
console.log(JSON.stringify({ a, b, c, d, view: loadView(s.error, s.data.length), viewEmpty: loadView(s.error, 0), ok: loadView(null, 2), none: loadView(null, 0) }));
""")
    assert got["b"]["data"] == ["one", "two"]
    assert got["d"]["data"] == ["one", "two"], "the last good list must survive a failed reload"
    assert got["d"]["error"] == "The engine did not answer"
    assert got["d"]["loading"] is False
    assert got["view"] == "stale"      # list kept, banner shown
    assert got["viewEmpty"] == "failed"  # nothing to keep: the error, never "Nothing here"
    assert got["ok"] == "data"
    assert got["none"] == "empty"


def test_a_new_scope_never_shows_the_old_scopes_data_after_a_failure(tmp_path: Path):
    got = run_ts(tmp_path, """
import { loadReduce, type LoadState } from "@/lib/loadState";
let s: LoadState<string[]> = { data: [], error: null, loading: false, scope: "ready" };
s = loadReduce(s, { type: "ok", data: ["a video to review"] });
s = loadReduce(s, { type: "start", scope: "rejected", fallback: [] });
s = loadReduce(s, { type: "fail", error: "boom" });
console.log(JSON.stringify(s));
""")
    assert got["data"] == []
    assert got["error"] == "boom"
    assert got["scope"] == "rejected"


def test_a_success_clears_an_earlier_failure(tmp_path: Path):
    got = run_ts(tmp_path, """
import { loadReduce, type LoadState } from "@/lib/loadState";
let s: LoadState<number[]> = { data: [1], error: "boom", loading: true, scope: "" };
s = loadReduce(s, { type: "ok", data: [2] });
console.log(JSON.stringify(s));
""")
    assert got == {"data": [2], "error": None, "loading": False, "scope": ""}


def test_error_words_are_plain_for_a_call_that_did_not_get_through(tmp_path: Path):
    got = run_ts(tmp_path, """
import { errorWords } from "@/lib/loadState";
import { ApiError } from "@/lib/errors";
console.log(JSON.stringify([
  errorWords(new TypeError("Failed to fetch")),
  errorWords(new ApiError("Job not found. Refresh the list", "NS-E100", "Job not found", "Refresh the list")),
  errorWords(new Error("The engine answered 500")),
  errorWords(undefined),
]));
""")
    assert got[0] == "The engine did not answer"
    assert got[1] == "Job not found. Refresh the list"
    assert got[2] == "The engine answered 500"
    assert got[3] == "Something went wrong"


@pytest.mark.parametrize("page", ["Queue", "Create", "Library", "Results", "Settings", "Channels"])
def test_every_page_that_loads_shows_a_failed_load(page: str):
    """Wiring only (the behaviour is the tests above): a page that calls useLoad also renders <LoadFailure/>."""
    text = (SRC / "pages" / f"{page}.tsx").read_text(encoding="utf-8")
    assert "useLoad" in text
    assert "<LoadFailure" in text, f"{page}.tsx loads data but never shows a failed load"
