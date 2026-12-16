# ruff: noqa: E501
"""The channel switch in the top bar (T18): the decisions behind it, run for real with node.

`lib/channelChoice.ts` holds what is kept, what each page shows and where Create starts; the pages only call it. Each test
bundles a few lines of TypeScript that import it, runs the bundle and compares the JSON it prints (see
tests/test_dashboard_pages_logic.py for how). The source-reading checks at the end only pin that a page really uses the module.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_dashboard_pages_logic import SRC, pytestmark, run_ts  # noqa: F401  (pytestmark skips these tests without node)

CHANS = """[{ slug: "after-dark", display_name: "After Dark", status: "active" }, { slug: "daylight", display_name: "Daylight", status: "paused" }, { slug: "clips-1", display_name: "Clips One", status: "active" }]"""


def test_the_switch_lists_all_channels_each_channel_and_add(tmp_path: Path):
    got = run_ts(tmp_path, f"""
import {{ choiceOptions, fromSwitch }} from "@/lib/channelChoice";
const three = choiceOptions({CHANS});
const one = choiceOptions([{{ slug: "only", display_name: "Only", status: "active" }}]);
const none = choiceOptions([]);
const unknown = choiceOptions(null);
console.log(JSON.stringify({{ three, one, none, unknown, add: fromSwitch("__add__"), set: fromSwitch("daylight"), all: fromSwitch("") }}));
""")
    assert [o["label"] for o in got["three"]] == ["All channels", "After Dark", "Daylight (paused)", "Clips One", "Add a channel"]
    assert got["three"][0]["value"] == "" and got["three"][-1]["value"] == "__add__"
    # shown with one channel (and with none, and before the status arrives) so that adding one can be found
    assert [o["label"] for o in got["one"]] == ["All channels", "Only", "Add a channel"]
    assert [o["label"] for o in got["none"]] == ["All channels", "Add a channel"]
    assert [o["label"] for o in got["unknown"]] == ["All channels", "Add a channel"]
    assert got["add"] == {"add": True} and got["set"] == {"add": False, "slug": "daylight"} and got["all"] == {"add": False, "slug": ""}


def test_the_choice_is_kept_in_the_browser_and_read_back(tmp_path: Path):
    got = run_ts(tmp_path, """
import { loadChoice, saveChoice } from "@/lib/channelChoice";
const mem: Record<string, string> = {};
const st = { getItem: (k: string) => (k in mem ? mem[k]! : null), setItem: (k: string, v: string) => { mem[k] = v; }, removeItem: (k: string) => { delete mem[k]; } };
const first = loadChoice(st);
saveChoice(st, "daylight");
const second = loadChoice(st);
saveChoice(st, "");
const third = loadChoice(st);
const blocked = { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); }, removeItem: () => { throw new Error("blocked"); } };
let threw = false; try { saveChoice(blocked, "x"); } catch { threw = true; }
mem["ns-channel"] = "__add__";
console.log(JSON.stringify({ first, second, third, blockedRead: loadChoice(blocked), threw, addIsNeverKept: loadChoice(st) }));
""")
    assert got["first"] == "" and got["second"] == "daylight" and got["third"] == ""
    assert got["blockedRead"] == "" and got["threw"] is False
    assert got["addIsNeverKept"] == ""


def test_a_channel_that_no_longer_exists_falls_back_but_loading_or_failing_never_resets(tmp_path: Path):
    got = run_ts(tmp_path, f"""
import {{ effectiveChoice }} from "@/lib/channelChoice";
const chans = {CHANS};
console.log(JSON.stringify({{
  kept: effectiveChoice("daylight", chans),
  gone: effectiveChoice("deleted-one", chans),
  all: effectiveChoice("", chans),
  loading: effectiveChoice("daylight", null),
  loadingUndefined: effectiveChoice("daylight", undefined),
  noChannelsAtAll: effectiveChoice("daylight", []),
}}));
""")
    assert got["kept"] == "daylight"
    assert got["gone"] == ""            # deleted: All channels
    assert got["all"] == ""
    assert got["loading"] == "daylight"  # no status yet: the kept choice stands
    assert got["loadingUndefined"] == "daylight"
    assert got["noChannelsAtAll"] == ""  # the status says there is none


def test_lists_show_the_chosen_channel_only_and_everything_for_all(tmp_path: Path):
    got = run_ts(tmp_path, """
import { filterByChannel, withChannel, pickCounts } from "@/lib/channelChoice";
const items = [{ id: 1, channel: "a" }, { id: 2, channel: "b" }, { id: 3, channel: "a" }, { id: 4, channel: null }, { id: 5 }];
console.log(JSON.stringify({
  a: filterByChannel(items, "a").map((x) => x.id), all: filterByChannel(items, "").map((x) => x.id), none: filterByChannel(items, "zzz").map((x) => x.id),
  plain: withChannel("/outputs?status=pending", ""), one: withChannel("/outputs?status=pending", "a b"), bare: withChannel("/library/ideas", "a"),
  countsAll: pickCounts({ pending: 5 }, { pending: 2 }, ""), countsMine: pickCounts({ pending: 5 }, { pending: 2 }, "a"), countsLoading: pickCounts({ pending: 5 }, null, "a") ?? "none",
}));
""")
    assert got["a"] == [1, 3] and got["all"] == [1, 2, 3, 4, 5] and got["none"] == []
    assert got["plain"] == "/outputs?status=pending"
    assert got["one"] == "/outputs?status=pending&channel=a%20b" and got["bare"] == "/library/ideas?channel=a"
    assert got["countsAll"] == {"pending": 5} and got["countsMine"] == {"pending": 2}
    assert got["countsLoading"] == "none", "while the chosen channel's counts load, no whole-install number is shown beside its list"


def test_a_running_job_and_jobs_without_a_channel_stay_visible_whatever_is_chosen(tmp_path: Path):
    got = run_ts(tmp_path, """
import { filterJobs } from "@/lib/channelChoice";
const jobs = [
  { id: "mine-done", channel: "a", status: "done" }, { id: "other-done", channel: "b", status: "done" },
  { id: "other-running", channel: "b", status: "running" }, { id: "other-queued", channel: "b", status: "queued" },
  { id: "learn", channel: null, status: "done" }, { id: "other-failed", channel: "b", status: "failed" },
];
console.log(JSON.stringify({ a: filterJobs(jobs, "a").map((j) => j.id), all: filterJobs(jobs, "").map((j) => j.id) }));
""")
    assert got["a"] == ["mine-done", "other-running", "other-queued", "learn"]
    assert len(got["all"]) == 6


def test_create_starts_on_the_link_then_the_chosen_channel_then_what_it_remembered(tmp_path: Path):
    got = run_ts(tmp_path, """
import { startChannel, followSwitch } from "@/lib/channelChoice";
const fallback = "first-active";
console.log(JSON.stringify({
  link: startChannel({ link: "from-link", chosen: "chosen", remembered: "kept", fallback }),
  chosen: startChannel({ link: null, chosen: "chosen", remembered: "kept", fallback }),
  allKeepsToday: startChannel({ link: null, chosen: "", remembered: "kept", fallback }),
  allNothingKept: startChannel({ link: null, chosen: "", remembered: "", fallback }),
  emptyLink: startChannel({ link: "", chosen: "chosen", remembered: "", fallback }),
  switchMoves: followSwitch("daylight", "after-dark"), switchToAllStays: followSwitch("", "after-dark"),
}));
""")
    assert got["link"] == "from-link" and got["chosen"] == "chosen"
    assert got["allKeepsToday"] == "kept" and got["allNothingKept"] == "first-active" and got["emptyLink"] == "chosen"
    assert got["switchMoves"] == "daylight" and got["switchToAllStays"] == "after-dark"


def test_the_assistant_gets_the_chosen_channel_unless_the_page_has_one_in_view(tmp_path: Path):
    got = run_ts(tmp_path, """
import { assistantContext } from "@/lib/channelChoice";
console.log(JSON.stringify({
  chosen: assistantContext({ page: "queue" }, "daylight"),
  pageWins: assistantContext({ page: "library", channel: "after-dark" }, "daylight"),
  all: assistantContext({ page: "queue" }, ""),
  keepsTheRest: assistantContext({ page: "library", idea_id: 4 }, "daylight"),
}));
""")
    assert got["chosen"] == {"page": "queue", "channel": "daylight"}
    assert got["pageWins"] == {"page": "library", "channel": "after-dark"}
    assert got["all"] == {"page": "queue"}
    assert got["keepsTheRest"] == {"page": "library", "idea_id": 4, "channel": "daylight"}


def test_the_channels_page_puts_the_chosen_card_first(tmp_path: Path):
    got = run_ts(tmp_path, """
import { chosenFirst } from "@/lib/channelChoice";
const cards = [{ slug: "a" }, { slug: "b" }, { slug: "c" }];
console.log(JSON.stringify({ b: chosenFirst(cards, "b").map((c) => c.slug), all: chosenFirst(cards, "").map((c) => c.slug), gone: chosenFirst(cards, "zz").map((c) => c.slug) }));
""")
    assert got["b"] == ["b", "a", "c"] and got["all"] == ["a", "b", "c"] and got["gone"] == ["a", "b", "c"]


# ---------------------------------------------------------------- the pages really use it


def test_the_pages_follow_the_switch():
    """Pinned by source because the pages are React and not run here: each page asks the server for the chosen channel only."""
    page = lambda n: (SRC / "pages" / n).read_text(encoding="utf-8")  # noqa: E731
    assert "withChannel(" in page("Queue.tsx") and "/outputs/counts" in page("Queue.tsx")
    assert "withChannel(" in page("Results.tsx") and "/learn/summary" in page("Results.tsx")
    lib = page("Library.tsx")
    assert "withChannel(\"/library/ideas\"" in lib and "/library/stories" in lib and "filterByChannel(" in lib
    assert "startChannel(" in page("Create.tsx") and "followSwitch(" in page("Create.tsx")
    assert "chosenFirst(" in page("Channels.tsx") and "Work on this channel" in page("Channels.tsx")
    assert "assistantContext(" in page("Assistant.tsx")
    shell = (SRC / "shell" / "Shell.tsx").read_text(encoding="utf-8")
    assert "ChannelSwitch" in shell and "choiceOptions(" in shell
    app = (SRC / "lib" / "app.tsx").read_text(encoding="utf-8")
    assert "effectiveChoice(" in app and "loadChoice(" in app


def test_the_queue_heading_names_a_channel_only_when_one_is_shown():
    """With All channels the heading named the first active channel, as if that one were chosen."""
    queue = (SRC / "pages" / "Queue.tsx").read_text(encoding="utf-8")
    assert "const owner = chans.length === 1 ? chans[0]!.display_name : undefined;" in queue
