# ruff: noqa: E501
"""The dashboard pages' decisions, run for real (T14a).

The decisions the pages make (what a failed load shows, what the Create form keeps, what a job row says) are small pure
functions in `ns_dashboard/ui/src/lib`. Each test bundles a few lines of TypeScript that import them with the esbuild that
vite ships, runs the bundle with node and reads the JSON it prints. Nothing is searched for in the source text: the
function is called and its answer is compared.

Needs `ns_dashboard/ui/node_modules` (never installed by a test) and `node`; without them the tests are skipped. CI's test
shards have neither, so its `ui-build` job, which does, runs this file with NS_REQUIRE_UI_TESTS=1: nothing is skipped there.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ns_common.models import CLIP_MAX_S, CLIP_MIN_S, CLIPS_MAX

UI = Path(__file__).resolve().parents[1] / "ns_dashboard" / "ui"
SRC = UI / "src"
ESBUILD = UI / "node_modules" / "esbuild" / "bin" / "esbuild"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(
    (NODE is None or not ESBUILD.exists()) and not os.environ.get("NS_REQUIRE_UI_TESTS"),
    reason="node or ns_dashboard/ui/node_modules/esbuild is missing"
)


def run_ts(tmp_path: Path, body: str) -> Any:
    """Bundle `body` (TypeScript that imports from `@/` = ui/src and ends with `console.log(JSON.stringify(...))`) and run it."""
    assert NODE is not None and ESBUILD.exists(), "node or ns_dashboard/ui/node_modules is missing"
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


# ---------------------------------------------------------------- 09-05 the Create form survives a refresh

MEM = """
const mem = () => { const m = new Map<string, string>(); return { getItem: (k: string) => (m.has(k) ? m.get(k)! : null), setItem: (k: string, v: string) => { m.set(k, v); }, removeItem: (k: string) => { m.delete(k); }, keys: () => [...m.keys()], raw: (k: string) => m.get(k) }; };
"""


def test_a_story_draft_survives_a_reload_until_it_is_cleared(tmp_path: Path):
    got = run_ts(tmp_path, 'import { loadDraft, saveDraft, clearDraft, emptyDraft } from "@/lib/createDraft";' + MEM + """
const st = mem(); const now = new Date(2026, 11, 16, 10, 0, 0);
const d = emptyDraft("story"); d.step = 2; d.channel = "night-desk"; d.format = "shorts_only"; d.title = "The doorbell"; d.text = "Line one.\\nLine two " + "x".repeat(30000);
saveDraft(st, "story", d);
const back = loadDraft(st, "story", now);
const other = loadDraft(st, "clips", now);
clearDraft(st, "story");
const after = loadDraft(st, "story", now);
console.log(JSON.stringify({ same: JSON.stringify(back) === JSON.stringify(d), textLen: back.text.length, other, after, keys: st.keys() }));
""")
    assert got["same"] is True
    assert got["textLen"] > 30000, "a 30 KB story must be kept whole"
    assert got["other"]["text"] == "" and got["other"]["step"] == 0, "the other kind has its own draft"
    assert got["after"]["text"] == "" and got["after"]["title"] == ""
    assert got["keys"] == []


def test_a_clips_draft_keeps_the_choices_and_names_the_file_it_cannot_keep(tmp_path: Path):
    got = run_ts(tmp_path, 'import { loadDraft, saveDraft, emptyDraft } from "@/lib/createDraft";' + MEM + """
const st = mem(); const now = new Date(2026, 11, 16, 10, 0, 0);
const d = emptyDraft("clips"); d.channel = "stream"; d.template = "gaming_facecam"; d.url = "https://youtu.be/abc.def"; d.maxClips = 3; d.minS = 30; d.maxS = 90; d.caption = "boxed_dark"; d.fileName = "stream-2026-12-15.mkv";
saveDraft(st, "clips", d);
const raw = st.raw("ns-create-draft-clips")!;
console.log(JSON.stringify({ back: loadDraft(st, "clips", now), raw }));
""")
    b = got["back"]
    assert (b["channel"], b["template"], b["url"], b["maxClips"], b["minS"], b["maxS"], b["caption"]) == ("stream", "gaming_facecam", "https://youtu.be/abc.def", 3, 30, 90, "boxed_dark")
    assert b["fileName"] == "stream-2026-12-15.mkv"
    assert "rights" not in got["raw"], "the rights confirmation is never kept: it is asked again for each start"


def test_a_broken_or_foreign_draft_is_ignored_and_numbers_are_clamped(tmp_path: Path):
    got = run_ts(tmp_path, 'import { loadDraft, saveDraft, emptyDraft } from "@/lib/createDraft";' + MEM + """
const now = new Date(2026, 11, 16, 10, 0, 0);
const a = mem(); a.setItem("ns-create-draft-story", "{not json");
const b = mem(); b.setItem("ns-create-draft-clips", JSON.stringify({ step: 99, maxClips: 99, minS: 1, maxS: 9999, format: "weird", text: 5, channel: ["x"] }));
const c = mem(); c.setItem("ns-create-draft-story", JSON.stringify({ step: -3, format: "weird", title: 7 }));
console.log(JSON.stringify({ a: loadDraft(a, "story", now), b: loadDraft(b, "clips", now), c: loadDraft(c, "story", now) }));
""")
    assert got["a"]["text"] == "" and got["a"]["step"] == 0
    assert got["b"]["maxClips"] == 40 and got["b"]["minS"] == 5 and got["b"]["maxS"] == 179
    assert got["b"]["step"] == 5 and got["b"]["channel"] == ""
    assert got["c"]["format"] == "master_first" and got["c"]["title"] == "" and got["c"]["step"] == 0


def test_a_picked_time_that_has_passed_is_not_brought_back(tmp_path: Path):
    got = run_ts(tmp_path, 'import { loadDraft, saveDraft, emptyDraft } from "@/lib/createDraft";' + MEM + """
const st = mem(); const sat = new Date(2026, 11, 19, 20, 0, 0);
const d = emptyDraft("story"); d.whenMode = "later"; d.whenDay = "2026-12-18"; d.whenTime = "21:30";
saveDraft(st, "story", d);
const stillAhead = loadDraft(st, "story", new Date(2026, 11, 16, 9, 0, 0));
const passed = loadDraft(st, "story", sat);
console.log(JSON.stringify({ stillAhead, passed }));
""")
    assert got["stillAhead"]["whenMode"] == "later" and got["stillAhead"]["whenDay"] == "2026-12-18" and got["stillAhead"]["whenTime"] == "21:30"
    assert got["passed"]["whenMode"] == "now" and got["passed"]["whenDay"] == ""


def test_the_clear_button_shows_only_when_the_owner_has_typed_or_chosen_something(tmp_path: Path):
    got = run_ts(tmp_path, 'import { emptyDraft, hasEntries } from "@/lib/createDraft";' + """
const e = emptyDraft("story"); const moved = { ...e, step: 3 }; const typed = { ...e, text: "hi" }; const picked = { ...emptyDraft("clips"), maxClips: 4 }; const f = { ...emptyDraft("clips"), fileName: "a.mp4" };
console.log(JSON.stringify([hasEntries("story", e), hasEntries("story", moved), hasEntries("story", typed), hasEntries("clips", picked), hasEntries("clips", f), hasEntries("clips", emptyDraft("clips"))]));
""")
    assert got == [False, False, True, True, True, False]


# ---------------------------------------------------------------- 09-02 Cancel is visible, 09-03 the wait for the card is visible

JOB = """
const job = (o: any) => ({ job_id: "j1", kind: "run", channel: "night-desk", status: "running", schedule_at: null, progress: 40, stage: "voice", step: 10, steps: 22, message: "voice (10/22)", created_at: "2026-12-16T01:00:00Z", started_at: "2026-12-16T01:00:05Z", finished_at: null, params: {}, result: null, cancel_requested: false, ...o });
"""


def test_a_cancelled_running_job_says_it_is_stopping_after_the_stage_it_was_in(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobNow } from "@/lib/jobWords";' + JOB + """
// what the server sends after Cancel: the message is replaced, so stage/step/steps are null and cancel_requested is true
const cancelling = job({ stage: null, step: null, steps: null, message: "Cancelling after the current stage...", cancel_requested: true });
console.log(JSON.stringify({
  before: jobNow(job({}), null),
  withLast: jobNow(cancelling, "voice"),
  noLast: jobNow(cancelling, null),
}));
""")
    assert got["before"]["state"] == "working" and got["before"]["label"] == "Recording narration" and got["before"]["cancelling"] is False
    assert got["withLast"] == {"state": "cancelling", "label": "Stopping after recording narration", "cancelling": True, "note": "It stops when this stage ends, which can take a while"}
    assert got["noLast"]["label"] == "Stopping after the current stage" and got["noLast"]["cancelling"] is True


def test_a_job_waiting_for_the_graphics_card_says_so_and_who_holds_it(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobNow } from "@/lib/jobWords";' + JOB + """
const wait = (m: string) => job({ stage: null, step: null, steps: null, progress: 12, message: m });
console.log(JSON.stringify({
  studio: jobNow(wait("Waiting for GPU (held by studio:ab12)"), "captions"),
  preview: jobNow(wait("Waiting for GPU (held by dashboard:preview-1734)"), null),
  other: jobNow(wait("Waiting for GPU (held by Nightshift Code)"), null),
  bare: jobNow(wait("Waiting for GPU"), null),
  running: jobNow(job({ message: "Waiting for GPU (held by studio:x)" }), null),
  queuedWait: jobNow(job({ status: "queued", stage: null, message: "Waiting for GPU (held by studio:x)" }), null),
}));
""")
    assert got["studio"] == {"state": "gpu_wait", "label": "Waiting for the GPU", "cancelling": False, "note": "Held by a video job"}
    assert got["preview"]["note"] == "Held by a voice sample"
    assert got["other"]["note"] == "Held by Nightshift Code"
    assert got["bare"]["state"] == "gpu_wait" and "note" not in got["bare"]
    # a job that really is in a stage (stage set) is working, whatever its message says
    assert got["running"]["state"] == "working"
    # a queued job has not started: it waits for the engine, not for the card
    assert got["queuedWait"]["state"] == "queued"


def test_cancel_wins_over_the_wait_and_a_scheduled_job_keeps_its_time(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobNow } from "@/lib/jobWords";' + JOB + """
const later = new Date(Date.now() + 3600e3).toISOString();
console.log(JSON.stringify({
  both: jobNow(job({ stage: null, message: "Waiting for GPU (held by studio:x)", cancel_requested: true }), "voice"),
  queued: jobNow(job({ status: "queued", stage: null, message: "" }), null),
  scheduled: jobNow(job({ status: "queued", stage: null, schedule_at: later }), null).state,
}));
""")
    assert got["both"]["state"] == "cancelling"
    assert got["queued"] == {"state": "queued", "label": "Waiting for the engine", "cancelling": False}
    assert got["scheduled"] == "scheduled"


# ---------------------------------------------------------------- 09-08 a raw failure shows its code and says what to do

def test_a_raw_failure_shows_its_code_and_is_explained(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobErrorView } from "@/lib/jobWords";' + JOB + """
const failed = (error: any, message: string) => job({ status: "failed", stage: "voice", message, result: error === undefined ? null : { error } });
console.log(JSON.stringify({
  raw: jobErrorView(failed({ code: "job_failed", hint: null }, "KeyError: 'voice'")),
  unavailable: jobErrorView(failed({ code: "unavailable", hint: null }, "the voice maker is not installed")),
  known: jobErrorView(failed({ code: "NS-E312", hint: "Use a longer recording" }, "That recording is too short")),
  knownNoHint: jobErrorView(failed({ code: "NS-E201", hint: null }, "GPU still held")),
  noResult: jobErrorView(failed(undefined, "Stopped")),
}));
""")
    raw = got["raw"]
    assert raw["code"] == "job_failed", "the code of a raw failure must not be hidden"
    assert raw["explain"] == "Nightshift did not expect this error. This is exactly what it reported"
    assert raw["hint"] == "Make a diagnostics report with the button below and keep it with the text above"
    assert got["unavailable"]["code"] == "unavailable"
    assert got["unavailable"]["explain"] == "A part Nightshift needs is not available in this install"
    assert got["known"] == {"code": "NS-E312", "explain": None, "hint": "Use a longer recording"}
    assert got["knownNoHint"] == {"code": "NS-E201", "explain": None, "hint": None}
    assert got["noResult"] == {"code": None, "explain": None, "hint": None}


def test_the_server_says_what_holds_a_waiting_job_and_since_when_and_the_page_shows_how_long(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobNow, sinceWords } from "@/lib/jobWords";' + JOB + """
const now = Date.parse("2026-12-16T02:00:00Z");
const at = (min: number) => new Date(now - min * 60000).toISOString();
const wait = (o: any) => job({ stage: null, step: null, steps: null, message: "Waiting for GPU", waiting_for: "studio:ab12", waiting_since: at(12), ...o });
console.log(JSON.stringify({
  field: jobNow(wait({}), null, now),
  fieldBeatsMessage: jobNow(wait({ message: "Waiting for GPU (held by Nightshift Code)" }), null, now).note,
  hours: jobNow(wait({ waiting_since: at(65) }), null, now).note,
  fresh: jobNow(wait({ waiting_since: at(0) }), null, now).note,
  noSince: jobNow(wait({ waiting_since: null }), null, now).note,
  cleared: jobNow(job({ waiting_for: null, waiting_since: null }), null, now).state,
  queuedStaysQueued: jobNow(wait({ status: "queued" }), null, now).state,
  words: [sinceWords(at(1), now), sinceWords(at(120), now), sinceWords(null, now), sinceWords("nonsense", now)],
}));
""")
    assert got["field"] == {"state": "gpu_wait", "label": "Waiting for the GPU", "cancelling": False, "note": "Held by a video job for 12 minutes"}
    assert got["fieldBeatsMessage"] == "Held by a video job for 12 minutes", "the server's field is read before the message"
    assert got["hours"] == "Held by a video job for 1 hour 5 minutes"
    assert got["fresh"] == "Held by a video job for less than a minute"
    assert got["noSince"] == "Held by a video job"
    assert got["cleared"] == "working"
    assert got["queuedStaysQueued"] == "queued"
    assert got["words"] == ["1 minute", "2 hours", "", ""]


def test_a_cancelled_job_shows_the_stage_the_server_kept(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobNow } from "@/lib/jobWords";' + JOB + """
// the server now keeps stage/step/steps after Cancel: the page needs no stage of its own memory
console.log(JSON.stringify({ kept: jobNow(job({ message: "Cancelling after the current stage...", cancel_requested: true }), null) }));
""")
    assert got["kept"]["label"] == "Stopping after recording narration" and got["kept"]["cancelling"] is True


def test_an_unexpected_failure_shows_its_details_and_a_clip_job_can_try_again(tmp_path: Path):
    got = run_ts(tmp_path, 'import { errorDetail, jobErrorView, retryView } from "@/lib/jobWords";' + JOB + """
const failed = (kind: string, error: any, extra: any = {}) => job({ kind, status: "failed", message: "A job stopped on an unexpected problem.", result: { error, ...extra } });
const coded = failed("run", { code: "NS-E327", hint: "Open the log", detail: "KeyError: 'voice_id'" });
console.log(JSON.stringify({
  view: jobErrorView(coded), detail: errorDetail(coded), none: errorDetail(failed("run", { code: "NS-E201" })), blank: errorDetail(failed("run", { code: "x", detail: "  " })),
  clip: retryView(failed("clip", { code: "NS-E327" })), runNoIds: retryView(failed("run", {})), runIds: retryView(failed("run", {}, { studio_job_ids: ["a"] })), learn: retryView(failed("learn", {})),
}));
""")
    assert got["view"] == {"code": "NS-E327", "explain": None, "hint": "Open the log"}
    assert got["detail"] == "KeyError: 'voice_id'" and got["none"] is None and got["blank"] is None
    assert got["clip"] == {"can": True, "label": "Try again"}
    assert got["runNoIds"]["can"] is False and got["learn"]["can"] is False
    assert got["runIds"] == {"can": True, "label": "Retry from where it stopped"}


# ---------------------------------------------------------------- 09-11 dismissing is the server's

def test_a_job_the_server_says_is_dismissed_is_hidden_everywhere_and_a_live_one_never_shows(tmp_path: Path):
    got = run_ts(tmp_path, 'import { visibleEvents } from "@/lib/jobWords";' + JOB + """
const jobs = [
  job({ job_id: "a", status: "failed" }),
  job({ job_id: "b", status: "done", dismissed_at: "2026-12-16T07:00:00Z" }),
  job({ job_id: "c", status: "running" }),
  job({ job_id: "d", status: "queued" }),
  job({ job_id: "e", status: "cancelled" }),
  job({ job_id: "f", status: "done" }),
];
console.log(JSON.stringify({
  server: visibleEvents(jobs).map((j: any) => j.job_id),
  legacy: visibleEvents(jobs, ["f"]).map((j: any) => j.job_id),
}));
""")
    assert got["server"] == ["a", "e", "f"], "dismissed_at hides a job in the bell and in Job events alike"
    assert got["legacy"] == ["a", "e"], "an event hidden in this browser before the server kept it stays hidden"


def test_the_queue_and_the_bell_dismiss_through_the_server():
    """Wiring: the browser-only list is no longer written, the server's dismiss is called, and both places read dismissed_at."""
    queue = (SRC / "pages" / "Queue.tsx").read_text(encoding="utf-8")
    shell = (SRC / "shell" / "Shell.tsx").read_text(encoding="utf-8")
    assert "/dismiss`" in queue and "store.set(\"ns-dismissed-events\"" not in queue
    assert "visibleEvents(" in queue and "visibleEvents(" in shell


# ---------------------------------------------------------------- 09-23 the tab and the selected video follow the address

def test_the_tab_is_read_from_the_address_each_time_it_changes(tmp_path: Path):
    got = run_ts(tmp_path, 'import { parseHash, tabFromQuery, libraryHash, queueHash } from "@/lib/route";' + """
const LIB = ["ideas", "stories", "voices", "formats", "footage", "series"];
const at = (h: string) => parseHash(h);
const seen = ["#/library?tab=ideas", "#/library?tab=voices", "#/library", "#/library?tab=nonsense"].map((h) => tabFromQuery(at(h).query.get("tab"), LIB, "stories"));
const q = at(queueHash("posted", "out 1/2"));
console.log(JSON.stringify({
  seen,
  libHash: libraryHash("voices"),
  libName: at(libraryHash("voices")).name,
  queueHashes: [queueHash("ready", null), queueHash("ready", "x"), queueHash("rejected", null), queueHash("posted", "out 1/2")],
  qName: q.name, qTab: q.query.get("tab"), qId: q.query.get("id"),
  design: at("#/design/ref12").name, unknown: at("#/zzz").name, empty: at("").name,
}));
""")
    assert got["seen"] == ["ideas", "voices", "stories", "stories"], "an address with no tab or a wrong one falls back, one with a tab is followed"
    assert got["libHash"] == "#/library?tab=voices" and got["libName"] == "library"
    assert got["queueHashes"] == ["#/", "#/?id=x", "#/?tab=rejected", "#/?tab=posted&id=out%201%2F2"]
    assert (got["qName"], got["qTab"], got["qId"]) == ("queue", "posted", "out 1/2")
    assert (got["design"], got["unknown"], got["empty"]) == ("design-ref12", "queue", "queue")


def test_library_and_queue_follow_the_address():
    """Wiring: both pages take the tab from the route and write a change back into the address (no tab copied from the query once at start)."""
    lib = (SRC / "pages" / "Library.tsx").read_text(encoding="utf-8")
    queue = (SRC / "pages" / "Queue.tsx").read_text(encoding="utf-8")
    assert "tabFromQuery(route.query.get(\"tab\")" in lib and "libraryHash(" in lib
    assert "useState<Tab>((route.query" not in queue and "queueHash(" in queue


# ---------------------------------------------------------------- 09-10 every kind of job has its own title

def test_verify_learn_and_series_part_are_not_story_videos(tmp_path: Path):
    got = run_ts(tmp_path, 'import { jobTitle } from "@/lib/jobWords";' + JOB + """
const name = (s?: string | null) => (s === "night-desk" ? "Night Desk" : s || "");
const t = (o: any) => jobTitle(job(o), name);
console.log(JSON.stringify({
  verifyQuick: t({ kind: "verify", channel: null, params: { quick: true } }),
  verifyFull: t({ kind: "verify", channel: null, params: { quick: false } }),
  verifyBare: t({ kind: "verify", channel: null, params: {} }),
  learnFile: t({ kind: "learn", channel: null, params: { csv_path: "C:/x/y.csv", filename: "Content-Shorts.csv" } }),
  learnBare: t({ kind: "learn", channel: null, params: {} }),
  partTitled: t({ kind: "series_part", params: { title: "The Lighthouse - Part 02", part_n: 2 } }),
  partBare: t({ kind: "series_part", params: {} }),
  run: t({ kind: "run", params: { title: "The Doorbell" } }),
  runBare: t({ kind: "run", params: {} }),
  clip: t({ kind: "clip", params: { title: "Stream night" } }),
  clipBare: t({ kind: "clip", params: {} }),
  voice: t({ kind: "apply_voice", params: { name: "Warm" } }),
  voiceBare: t({ kind: "apply_voice", params: {} }),
}));
""")
    assert got["verifyQuick"] == "Quick self-check" and got["verifyFull"] == "Full self-check" and got["verifyBare"] == "Self-check"
    assert got["learnFile"] == "Reading the results file Content-Shorts.csv" and got["learnBare"] == "Reading the results file"
    assert got["partTitled"] == "The Lighthouse - Part 02"
    assert got["partBare"] == "A series part for Night Desk"
    assert got["run"] == "The Doorbell" and got["runBare"] == "Story video for Night Desk"
    assert got["clip"] == "Clips from Stream night" and got["clipBare"] == "Clips for Night Desk"
    assert got["voice"] == "Making the voice Warm" and got["voiceBare"] == "Making the setup voice"


# ---------------------------------------------------------------- 09-12 a list that is cut says how many are left

def test_a_cut_list_says_how_many_more_there_are(tmp_path: Path):
    got = run_ts(tmp_path, 'import { capList, moreWords, countWords, SERVER_CAPS } from "@/lib/limits";' + """
const nine = Array.from({ length: 9 }, (_, i) => i);
console.log(JSON.stringify({
  cut: capList(nine, 3), exact: capList(nine.slice(0, 3), 3), fewer: capList([1], 3), none: capList([], 3),
  words: [moreWords(0), moreWords(1), moreWords(6)],
  counts: [countWords(12, SERVER_CAPS.stories, "stories"), countWords(50, SERVER_CAPS.stories, "stories"), countWords(60, SERVER_CAPS.footage, "clips cached"), countWords(1, SERVER_CAPS.stories, "story"), countWords(0, SERVER_CAPS.jobs, "jobs")],
  caps: SERVER_CAPS,
}));
""")
    assert got["cut"] == {"shown": [0, 1, 2], "more": 6}
    assert got["exact"] == {"shown": [0, 1, 2], "more": 0}
    assert got["fewer"] == {"shown": [1], "more": 0} and got["none"] == {"shown": [], "more": 0}
    assert got["words"] == ["", "and 1 more", "and 6 more"]
    # a count that reached what the server sends is "N or more", never a number that looks complete
    assert got["counts"] == ["12 stories", "50 or more stories", "60 or more clips cached", "1 story", "0 jobs"]
    assert got["caps"] == {"jobs": 50, "outputs": 100, "stories": 50, "footage": 60, "ideas": 200}


def test_a_list_with_the_servers_total_counts_by_the_total(tmp_path: Path):
    got = run_ts(tmp_path, 'import { countWords, cutNote, emptyList, withTotal, SERVER_CAPS } from "@/lib/limits";' + """
const some = (n: number) => Array.from({ length: n }, (_, i) => i);
console.log(JSON.stringify({
  total: withTotal(some(2), "80").total, none: withTotal(some(2), null).total, junk: withTotal(some(2), "many").total, neg: withTotal(some(2), "-3").total, blank: withTotal(some(2), " ").total, empty: emptyList().total,
  keepsItems: [...withTotal(some(3), "9")],
  words: [countWords(50, 50, "stories", 80), countWords(12, 50, "stories", 12), countWords(50, 50, "stories", 50), countWords(50, 50, "stories", null), countWords(50, 50, "stories"), countWords(0, 50, "stories", 0)],
  cut: [cutNote(withTotal(some(50), "80"), SERVER_CAPS.jobs, "jobs"), cutNote(withTotal(some(50), "50"), SERVER_CAPS.jobs, "jobs"), cutNote(withTotal(some(50), null), SERVER_CAPS.jobs, "jobs"), cutNote(withTotal(some(3), null), SERVER_CAPS.jobs, "jobs"), cutNote(some(50), SERVER_CAPS.jobs, "jobs")],
}));
""")
    assert got["total"] == 80 and got["none"] is None and got["junk"] is None and got["neg"] is None and got["blank"] is None and got["empty"] is None
    assert got["keepsItems"] == [0, 1, 2]
    assert got["words"] == ["50 of 80 stories", "12 stories", "50 stories", "50 or more stories", "50 or more stories", "0 stories"]
    assert got["cut"] == ["Only the newest 50 of 80 jobs are listed", "", "Only the newest 50 jobs are listed", "", "Only the newest 50 jobs are listed"]


def test_api_list_reads_the_total_from_the_header_and_leaves_the_list_a_list(tmp_path: Path):
    got = run_ts(tmp_path, 'import { api } from "@/lib/api";' + """
const answer = (body: unknown, total?: string) => async () => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json", ...(total ? { "X-Total-Count": total } : {}) } });
const out: any = {};
(globalThis as any).fetch = answer([{ a: 1 }, { a: 2 }], "80"); const withHeader: any = await api.list("/jobs?limit=2");
(globalThis as any).fetch = answer([{ a: 1 }]); const without: any = await api.list("/jobs");
(globalThis as any).fetch = async () => new Response("{}", { status: 500, statusText: "Server Error" });
let failed = ""; try { await api.list("/jobs"); } catch (e: any) { failed = e.message; }
console.log(JSON.stringify({ isArray: Array.isArray(withHeader), items: [...withHeader], total: withHeader.total, without: without.total, failed }));
""")
    assert got == {"isArray": True, "items": [{"a": 1}, {"a": 2}], "total": 80, "without": None, "failed": "Server Error"}


def test_the_pages_count_by_the_servers_total():
    create, library, queue = (SRC / "pages" / f"{n}.tsx" for n in ("Create", "Library", "Queue"))
    c, lib, q = (f.read_text(encoding="utf-8") for f in (create, library, queue))
    assert 'api.list<Job>("/jobs")' in c and "cutNote(jobs.data" in c
    assert "api.list<Story>(" in lib and "stories.data.total" in lib and "api.list<Footage>(" in lib and "clips.data.total" in lib
    assert "api.list<Output>(" in q and "cutNote(list.data" in q


def test_the_server_limits_in_limits_ts_are_the_servers():
    """The page's caps are the defaults the dashboard server really uses (read from server.py, not retyped from memory)."""
    server = (UI.parent / "server.py").read_text(encoding="utf-8")
    for needle in ('query_int(request, "limit", 50)', 'query_int(request, "limit", 100)', 'query_int(request, "limit", 60)'):
        assert needle in server, needle


# ---------------------------------------------------------------- 09-21 the posting calendar uses publish_after

def test_a_video_is_placed_on_the_day_it_may_be_published_and_unknown_is_said(tmp_path: Path):
    got = run_ts(tmp_path, 'import { placement } from "@/lib/calendar";' + """
const today = new Date(2026, 11, 16, 10, 0, 0);
console.log(JSON.stringify({
  later: placement("2026-12-18T21:30:00", today),
  sameDay: placement("2026-12-16T18:00:00", today),
  past: placement("2026-12-10T09:00:00", today),
  anytime: placement(null, today),
  blank: placement("", today),
  unknown: placement(undefined, today),
  junk: placement("not a date", today),
}));
""")
    assert got["later"] == {"day": "2026-12-18", "known": True, "time": "21:30"}
    assert got["sameDay"] == {"day": "2026-12-16", "known": True, "time": "18:00"}
    assert got["past"] == {"day": "2026-12-16", "known": True, "time": None}, "a time that has passed is today, with no time to show"
    assert got["anytime"] == {"day": "2026-12-16", "known": True, "time": None} and got["blank"] == got["anytime"]
    assert got["unknown"] == {"day": "2026-12-16", "known": False, "time": None}, "what the list did not say is not made into 'any time'"
    assert got["junk"]["known"] is False


def test_two_channels_with_the_same_posting_window_get_different_keys(tmp_path: Path):
    got = run_ts(tmp_path, 'import { slotKey } from "@/lib/calendar";' + """
const slots = [{ id: "night-desk", time: "18:00 – 21:00" }, { id: "true-crime", time: "18:00 – 21:00" }, { time: "09:00" }];
const keys = slots.map((s, i) => slotKey(s, i));
console.log(JSON.stringify({ keys, unique: new Set(keys).size === keys.length }));
""")
    assert got["unique"] is True


def test_the_calendar_uses_the_slot_key_and_the_known_publish_time():
    cal = (SRC / "components" / "ref12" / "CalendarCard.tsx").read_text(encoding="utf-8")
    queue = (SRC / "pages" / "Queue.tsx").read_text(encoding="utf-8")
    assert "key={s.time}" not in cal and "slotKey(" in cal
    assert "placement(" in queue


# ---------------------------------------------------------------- 09-24 the views chart with one day

def test_chart_positions_are_numbers_for_one_day_and_none_and_many(tmp_path: Path):
    got = run_ts(tmp_path, 'import { chartX, hoverIndex } from "@/visuals/chartMath";' + """
const L = 44, W = 828;
console.log(JSON.stringify({
  one: chartX(0, 1, L, W), none: chartX(0, 0, L, W),
  two: [chartX(0, 2, L, W), chartX(1, 2, L, W)],
  many: [chartX(0, 14, L, W), chartX(13, 14, L, W), chartX(7, 15, L, W)],
  hoverOne: [hoverIndex(10, 1, L, W), hoverIndex(900, 1, L, W)],
  hoverMany: [hoverIndex(0, 14, L, W), hoverIndex(10000, 14, L, W), hoverIndex(L + W / 2, 15, L, W)],
}));
""")
    assert got["one"] == 44 + 828 / 2, "one day sits in the middle, not at NaN"
    assert got["none"] == 44 + 828 / 2
    assert got["two"] == [44, 872]
    assert got["many"][0] == 44 and got["many"][1] == 872 and got["many"][2] == 44 + 828 / 2
    assert got["hoverOne"] == [0, 0]
    assert got["hoverMany"] == [0, 13, 7]


# ---------------------------------------------------------------- 09-14 (page half) footage count and orientation are the owner's; clip limits are the server's

def test_the_footage_request_carries_the_owners_count_and_orientation(tmp_path: Path):
    got = run_ts(tmp_path, 'import { footageRequest, fetchLabel, FOOTAGE_MAX } from "@/lib/footage";' + """
console.log(JSON.stringify({
  dflt: footageRequest("  rain on glass ", undefined, undefined),
  three: footageRequest("harbour", 3, "portrait"),
  tooMany: footageRequest("x", 40, "landscape"), tooFew: footageRequest("x", 0, "landscape"), junk: footageRequest("x", NaN, "sideways" as any),
  labels: [fetchLabel(1), fetchLabel(2), fetchLabel(5)], max: FOOTAGE_MAX,
}));
""")
    assert got["dflt"] == {"q": "rain on glass", "count": 2, "orientation": "landscape"}, "the old fixed request stays the default"
    assert got["three"] == {"q": "harbour", "count": 3, "orientation": "portrait"}
    assert got["tooMany"]["count"] == 5 and got["tooFew"]["count"] == 1
    assert got["junk"] == {"q": "x", "count": 2, "orientation": "landscape"}
    assert got["labels"] == ["Fetch 1 clip", "Fetch 2 clips", "Fetch 5 clips"] and got["max"] == 5


def test_the_clip_option_limits_are_the_servers(tmp_path: Path):
    """The Create steppers may go as far as POST /jobs/clip accepts (ns_common/models.py), not narrower."""
    got = run_ts(tmp_path, 'import { CLIP_LIMITS } from "@/lib/createDraft";console.log(JSON.stringify(CLIP_LIMITS));')
    assert got["maxClips"] == [1, CLIPS_MAX]
    assert got["minS"] == [CLIP_MIN_S, CLIP_MAX_S - 1] and got["maxS"] == [CLIP_MIN_S + 1, CLIP_MAX_S]


def test_the_length_of_the_video_decides_the_number_of_clips_unless_the_owner_does(tmp_path: Path):
    got = run_ts(tmp_path, 'import { emptyDraft } from "@/lib/createDraft";import { clipLimit, clipCountWords } from "@/lib/clipReport";'
                 'const e = emptyDraft("clips").maxClips;console.log(JSON.stringify([e, clipLimit(e), clipLimit(12), clipCountWords(e), clipCountWords(1), clipCountWords(12)]));')
    assert got == [0, None, 12, "As many as the video is good for", "1 at most", "12 at most"]


def test_a_finished_clip_job_says_what_it_made_and_what_it_left_out(tmp_path: Path):
    got = run_ts(tmp_path, """import { clipReportWords } from "@/lib/clipReport";
const row = { k: 1, title: "The door", start_s: 3725, end_s: 3760 };
const r = { target: 12, duration_s: 7200, kept: [row, row], dropped: [{ ...row, why: "too short" }], unused: [row], lost_windows: [{ start_s: 0, end_s: 600, why: "the answer could not be read" }], framing_notes: {} };
console.log(JSON.stringify([clipReportWords(r), clipReportWords({ ...r, target: 2, dropped: [], lost_windows: [] }), clipReportWords(null), clipReportWords({})]));""")
    assert got[0] == {"made": "2 of 12 clips made", "left": ["1:02:05 to 1:02:40, The door: too short", "0:00:00 to 0:10:00 was not searched: the answer could not be read"]}
    assert got[1] == {"made": "2 of 2 clips made", "left": []}
    assert got[2] is None and got[3] is None


# ---------------------------------------------------------------- 09-06, 09-07 the narrator that is heard, and what it waits for

def test_hear_a_sample_asks_for_the_chosen_narrator_and_says_what_it_waits_for(tmp_path: Path):
    got = run_ts(tmp_path, """
import { narratorOf, voiceJobWords } from "@/lib/voiceJob";
const j = (o: any) => voiceJobWords({ status: "running", stage: null, message: "", schedule_at: null, cancel_requested: false, ...o });
console.log(JSON.stringify({
  own: narratorOf({ mode: "design", speaker: "Ryan", name: "Hollow" }),
  preset: narratorOf({ mode: "preset", speaker: "Aiden", name: "Hollow" }),
  none: narratorOf({ mode: "clone", speaker: "Ryan", name: null }),
  behind: j({ status: "queued", message: "Waiting for the video that is being made" }),
  next: j({ status: "queued", message: "Queued" }),
  card: j({ message: "Waiting for GPU (held by studio:after-dark-1)" }),
  making: j({ message: "Making the voice Deep" }),
  stop: j({ message: "Cancelling after the current stage...", cancel_requested: true }),
}));
""")
    assert got["own"] == "Hollow", "an own voice was heard as the built-in one chosen before it"
    assert got["preset"] == "Aiden" and got["none"] is None
    assert got["behind"] == "Waiting for the video that is being made" and got["next"] == "Waiting to start"
    assert got["card"] == "Waiting for the graphics card (held by a video job)"
    assert got["making"] == "Making the voice Deep" and got["stop"] == "Stopping"
