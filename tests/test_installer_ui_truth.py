"""10b-05, 10b-06, 10b-07: what the setup window shows is true of the server it talks to.

The window is a React bundle (installer/ui/src, built by the lead into installer/ui/static); the repo has no
JavaScript test runner, so these read the source, as the other installer tests do. They pin the rules the
code must keep; the behaviour in a browser is for the lead to see on the rebuilt bundle.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "installer" / "ui" / "src"


def source(*parts: str) -> str:
    return SRC.joinpath(*parts).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------------- 10b-05: the fake installer
def test_a_reply_from_a_server_never_switches_the_window_to_the_fake_installer():
    hook = source("api", "useSetup.tsx")
    assert "loadDemoApi()" in hook                     # the demo is still there for ?demo / ?screen
    uses = [m.start() for m in re.finditer(r"loadDemoApi\(\)", hook)]
    assert len(uses) == 1, "the demo transport is loaded once, for the explicit flag only"
    boot = hook[hook.index("const a: Api = "):][:80]
    assert "wantsDemo ? await loadDemoApi() : httpApi" in boot
    assert "isNoServer" not in hook and "NotJsonError" not in hook.split("export function")[1], (
        "no answer of a server (404, an error page, any non-JSON) may mean 'run the scripted install'")


def test_the_window_says_when_it_cannot_reach_setup_instead_of_pretending():
    hook = source("api", "useSetup.tsx")
    assert hook.count("fail()") >= 2 and 'setConn("lost")' in hook
    app = source("App.tsx")
    assert "lost" in app                               # the lost-connection notice exists


def test_the_fake_host_bridge_is_only_for_the_demo():
    main = source("main.tsx")
    assert 'params.has("host") && !window.chrome?.webview' in main
    assert "wantsDemo && params.has" in main, (
        "?host=1 must not fake the WebView2 bridge in a production window")


# ---------------------------------------------------------------------------------- 10b-06: locked answers
LOCKED_CONTROLS = (
    "label={t.more.perWeek} value={String(d.mastersPerWeek)",
    "checked={d.installCode}",
    "label={t.more.theme} value={d.theme}",
    "label={t.run.label}",
    "label={t.voice.label}",
    "label={t.more.drive}",
)


def test_every_choice_the_server_refuses_after_setup_started_is_disabled_then():
    page = source("screens", "Choices.tsx")
    for needle in LOCKED_CONTROLS:
        at = page.index(needle)
        opening = page.rfind("<Frozen locked={locked}>", 0, at)
        closing = page.rfind("</Frozen>", 0, at)
        line_start = page.rfind("\n", 0, at)
        on_the_line = page[line_start:page.index("\n", at)]
        assert (opening > closing) or "disabled={locked}" in on_the_line, f"{needle} stays editable when locked"
    assert "function Frozen(" in page and "<fieldset disabled={locked}" in page


# ---------------------------------------------------------------------------------- 10b-07: optional key
def test_a_key_that_could_not_be_checked_does_not_block_install():
    page = source("screens", "Choices.tsx")
    assert '"idle" | "checking" | "ok" | "bad" | "unchecked"' in page
    block = page[page.index("const keyBlocking"):page.index("const valid")]
    assert "keys[k].status === \"bad\"" in block and "unchecked" not in block.split("return")[1]
    assert "keys[k].status !== \"ok\"" not in block, "any status but ok (including 'could not check') blocked Install"
    catch = page[page.index("const checkKey"):page.index("const install")]
    assert 'status: "unchecked"' in catch and "Setup could not check the key\", checked: val" not in catch
    assert 'status: "bad", message: "Setup could not check the key"' not in catch
    assert "notChecked" in source("copy.ts")
    assert "t.keys.notChecked" in page
