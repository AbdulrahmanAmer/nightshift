"""s01_questions: home folder, channel, voice, API keys, schedule and options (component C1, spec 5).

Every question is answered from answers.json when the key is present; missing ones are asked when a person
is at the keyboard and fall back to their defaults (or fail for required values) when nobody is.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

import httpx

from installer.stage2 import commands, reinstall
from installer.stage2.answers import (
    AnswersError,
    InstallerAnswers,
    build_answers,
    default_voice_name,
    load_raw,
    slugify,
    wants_voicedesign,
    write_answers,
)
from installer.stage2.base import Step
from installer.stage2.context import StepContext
from installer.stage2.diskplan import ctx_need, free_bytes_of
from installer.stage2.downloader import human_bytes
from installer.stage2.errors import make_error
from installer.stage2.secrets import KEY_NAMES, PEXELS_KEY, PIXABAY_KEY, any_key_stored
from installer.stage2.steps.s09_shortcuts_scheduler import desktop, home_var_now
from installer.stage2.sysinfo import (
    choose_default_home,
    drive_type,
    drives_from_preflight,
    local_drives,
    recommended_tier,
)
from installer.stage2.web import shortcuts_view
from installer.stage2.web.pathcheck import FOLDER_FOREIGN, folder_kind, foreign_warning, layout_problem
from installer.stage2.winenv import HOME_VAR, run_ps, set_user_env, user_path
from ns_common import diskneed, story_model
from ns_common import stock_answer as sa
from ns_common.errors import NsError
from ns_common.pathrules import ascii_problem
from ns_supervisor import schedule
from ns_supervisor.schedule_cfg import MODE_DISABLED, read_schedule_mode, schedule_file

PRESET_VOICES = ("Ryan", "Aiden", "Serena", "Vivian")
PEXELS_URL = "https://www.pexels.com/api/"
PIXABAY_URL = "https://pixabay.com/api/docs/"
NO_KEY_NOTICE = "No stock footage key yet. Setup continues; add a Pixabay key (free) later in Settings"
RUN_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
#: Setup's one optional question (owner, 2026-11-10). Enter is no; an unattended install without the answer
#: `nightly` is no. Asked on a first install only: later runs leave Automatic runs as Settings has them.
NIGHTLY_QUESTION = "Run Nightshift by itself every night? You can turn this on later in Settings."
#: Wizard flag: True while this install has not decided about Automatic runs yet (see `first_install`).
FIRST_INSTALL = "first_install"


def _look_at_task(ctx: StepContext) -> schedule.TaskState | None:
    """Setup's own look at the 'Nightshift Daily' task, through the wizard's runner (the programs that hold
    `ns` may not exist yet). `ScheduleError` unless Windows answered: an empty answer is not "no task"."""
    try:
        res = run_ps(
            ctx.runner, schedule.build_read_script(), tag="ps:task-read", timeout=schedule.READ_TIMEOUT_S
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise schedule.ScheduleError(f"{type(e).__name__}: {e}") from e
    if not res.ok or not res.stdout.strip():
        raise schedule.ScheduleError(res.text[-200:] or "PowerShell gave no answer")
    return schedule.parse_task_state(res.stdout)


def desktop_of_another(ctx: StepContext) -> list[str]:
    """The other Nightshift folders the Desktop shortcuts open now, seen from this install's home (card
    second-install-takeover); empty when they are this install's, nobody's, or the Desktop cannot be found
    (the scheduler step says that)."""
    try:
        folder = desktop(ctx)
    except NsError:
        return []
    seen = shortcuts_view.look(folder, ctx.paths.home, ctx.app_path)
    return list(seen["paths"]) if seen["state"] in shortcuts_view.KEPT else []


def first_install(ctx: StepContext) -> bool:
    """Whether this run is the first install for setup's question about Automatic runs. Decided once per
    install and kept in the wizard flag `first_install` (a resumed run keeps the answer; the scheduler step
    sets it False when it has acted).

    First means: setup never recorded a scheduler decision here (wizard flag `schedule`; the uninstaller
    deletes the flag file, and flags of a removed install read as unset) and no record says Automatic runs are
    on. Before that is read, a record is settled against Windows, quietly: 0.1.14's uninstall removed the task
    and left `config/schedule.json` saying on, which is nobody's choice and must not reach `ns verify` (its
    note "switched off outside Nightshift" would be untrue). When Windows does not answer, nothing is
    changed and the record is believed: such a home counts as installed, and setup changes nothing there.
    A dev install's `disabled` record is not a choice either.
    """
    known = ctx.flag(FIRST_INSTALL)
    if isinstance(known, bool):
        return known
    if not ctx.dev_mode and schedule_file(ctx.paths).exists():
        schedule.sync_record(ctx.paths, log=ctx.log, quiet=True, read=lambda: _look_at_task(ctx))
    first = ctx.flag("schedule") is None and read_schedule_mode(ctx.paths) in ("none", MODE_DISABLED)
    ctx.set_flag(FIRST_INSTALL, first)
    ctx.log.info("nightly_first_install", first=first)
    return first


# ---------------------------------------------------------------------------------------------------------
# live key validation (1-result query)
# ---------------------------------------------------------------------------------------------------------
def _httpx_fetch(client: httpx.Client) -> sa.Fetch:
    """The one key-check request (`stock_answer.key_check_request`) sent through the wizard's own client."""

    def fetch(req: urllib.request.Request) -> tuple[int, dict[str, str], bytes]:
        try:
            r = client.get(req.full_url, headers=dict(req.header_items()), timeout=sa.TIMEOUT_S)
        except httpx.HTTPError as e:  # its message can carry the address, which carries a Pixabay key
            raise OSError(type(e).__name__) from None
        return r.status_code, dict(r.headers), r.content

    return fetch


def _validate(provider: str, client: httpx.Client, key: str) -> sa.Answer:
    """The classified answer of one key check (`ns_common.stock_answer`). Raises the key's code (NS-E501,
    NS-E502) only when the site said the key is wrong; any other answer is returned for the caller to tell."""
    answer = sa.check_key(provider, key, fetch=_httpx_fetch(client))
    if answer.kind == sa.KEY_WRONG:
        raise make_error(answer.code or sa.KEY_CODES[provider], answer.sentence)
    return answer


def validate_pexels(client: httpx.Client, key: str) -> sa.Answer:
    """Pexels video search with one result, at the documented path."""
    return _validate("pexels", client, key)


def validate_pixabay(client: httpx.Client, key: str) -> sa.Answer:
    """Pixabay video search with a small result page."""
    return _validate("pixabay", client, key)


def unchecked_words(label: str, answer: sa.Answer, *, saved: bool) -> str:
    """The detail of NS-W501/NS-W502 (whose message names the site and whose hint says it is kept): why."""
    which = f"the {label} key saved earlier" if saved else f"the {label} key"
    return f"{answer.sentence} ({which}, {answer.code})"


# ---------------------------------------------------------------------------------------------------------
# voice preview
# ---------------------------------------------------------------------------------------------------------
def preview_voice(ctx: StepContext, name: str) -> None:
    """Play a sample of a preset voice. Simulate mode uses the FakeTts tone-burst sample."""
    sample = "This is how your narrator sounds. The night shift begins."
    if ctx.simulate:
        from ns_common.tts_client import FakeTts

        out = Path(tempfile.gettempdir()) / f"nightshift-voice-{name}.wav"
        FakeTts().speak(sample, name, 1.0, out)
        ctx.ui.say(f"  playing sample: {name}")
        ctx.ui.play(out)
        return
    ctx.ui.say(f"  {name}: sample playback needs the voice engine, which is installed in a later step.")


# ---------------------------------------------------------------------------------------------------------
# the step
# ---------------------------------------------------------------------------------------------------------
def voicedesign_row(ctx: StepContext, ans: InstallerAnswers) -> str:
    """What the summary says about the VoiceDesign talker: fetched now (with its size) or later."""
    if not wants_voicedesign(ans):
        return "later: Settings, Models"
    size = sum(f.bytes or 0 for f in ctx.manifest.profiles[ctx.profile].tts_optional)
    return f"yes (+{human_bytes(size)} to download)"


class S01Questions(Step):
    """Ask (or read) every setup choice and write the blanked answers file."""

    id = "s01_questions"
    title = "Questions"
    clears_on_run = ("smoke", "smoke_version")          # other answers (tier, voice, code): test again

    # ---- helpers ----
    @staticmethod
    def _answers_file(ctx: StepContext) -> Path:
        return ctx.paths.config / "answers.json"

    @staticmethod
    def _asked(ctx: StepContext, key: str, prompt: str, default: str | None = None) -> str | None:
        """Value from answers.json, else asked when someone is there, else the default. A key the answers
        name, also as blank (`load_raw` reads "" as None), is an answer: it is never asked for."""
        val = ctx.raw_answers.get(key)
        if val not in (None, ""):
            return str(val)
        if key in ctx.raw_answers:
            return default
        if ctx.ui.interactive:
            return ctx.ui.ask(prompt, default)
        return default

    _ran = False        # run() did the work in this process (verify() then has the lines already)

    def check(self, ctx: StepContext) -> bool:
        """True when a valid answers file from an earlier run exists, its secrets are stored and the answers
        in use (``--answers``, next to INSTALL.cmd, the window's choices) do not change it (D-14)."""
        if ctx.state.is_done(self.id):
            first_install(ctx)  # a run over an install: its home is settled, so the question is decided here
        if ctx.ui.bridge and not ctx.state.is_done(self.id):
            return False        # the setup window writes a first answers.json before this step has run
        f = self._answers_file(ctx)
        if not f.is_file():
            return False
        try:
            ans = build_answers(load_raw(f), saved=True)
        except AnswersError:
            return False
        earlier = reinstall.kept_answers(ctx)
        if earlier is not None and reinstall.changes(ctx, earlier[0], ctx.raw_answers):
            return False        # the new answers win; run() says so and rebuilds what comes from them
        if reinstall.unfinished_choices(ctx):
            return False  # a window's choices were saved, never applied; the file in use replaces them
        if reinstall.new_keys(ctx):
            return False  # a key the key store does not hold: run() checks and stores it (D-14)
        reinstall.forget_kept(ctx)  # nothing differs: the window's copy of the earlier answers is used up
        if ctx.raw_answers.get("shortcuts_here") is True:
            # The answers handed to THIS run say yes to moving the Desktop shortcuts here (a file next to
            # INSTALL.cmd, `--answers`): it is this run's to act on, though nothing else changed. The saved
            # answers never keep it (the scheduler step removes it), so only a file the owner hands in again
            # says it again.
            ans = ans.model_copy(update={"shortcuts_here": True})
        ctx.answers = ctx.constrain(ans)
        return True

    # ---- home ----
    @staticmethod
    def _taken(ctx: StepContext, candidate: Path) -> bool:
        """A default folder that must not be offered: someone's other files are in it, or the extracted
        program (D-21). An earlier install or its kept data is offered: it is the way back to them."""
        return (folder_kind(str(candidate)) == FOLDER_FOREIGN
                or layout_problem(str(candidate), ctx.app_path) is not None)

    def _pick_home(self, ctx: StepContext, tier: str, custom: dict[str, Any] | None = None) -> Path:
        provided = ctx.raw_answers.get("home_path")
        while True:
            if provided:
                home = Path(str(provided))
            elif ctx.home_forced or (ctx.paths.venvs / "studio").exists():
                home = ctx.paths.home
            else:
                drives = drives_from_preflight(ctx.preflight) or local_drives()
                # rank by a FIRST install (nothing in place): the home setup is running in may already hold
                # the models, another drive does not; the folder that is picked is checked on its own below
                need = ctx_need(ctx, diskneed.NO_HOME, tier=tier, custom=custom)
                default = choose_default_home(drives, need.gb, lambda p: self._taken(ctx, p))
                default = default or ctx.paths.home
                free = free_bytes_of(ctx, default)
                if ctx.ui.interactive:
                    text = "free space unknown"
                    if free is not None:
                        text = f"{free / diskneed.GIB:.0f} GB free there"
                    reply = ctx.ui.ask(f"Install folder ({text})", str(default))
                    home = Path(reply.strip().strip('"'))
                else:
                    home = default
            if (problem := ascii_problem(str(home))) is not None:
                if provided or ctx.home_forced or not ctx.ui.interactive:
                    raise make_error("NS-E117", f"{home}: {problem}")
                ctx.ui.say(f"{problem}. Pick another folder.", "red")
                continue
            if home != ctx.paths.home and folder_kind(str(home)) == FOLDER_FOREIGN:
                ctx.ui.say(foreign_warning(str(home)), "yellow")        # D-21: no word, was the defect
                typed = not (provided or ctx.home_forced) and ctx.ui.interactive
                if typed and not ctx.ui.confirm("Install there anyway?", False):
                    continue
            # what THIS install will use at this home (files already in place and a models folder count),
            # against the free space there; a volume that cannot be read never blocks (it is logged)
            verdict = diskneed.check(
                ctx_need(ctx, home, tier=tier, custom=custom), home, free=free_bytes_of(ctx, home),
                subject="This install",
            )
            if verdict.ok:
                return home
            if provided or ctx.home_forced or not ctx.ui.interactive:
                raise make_error("NS-E104", verdict.message, need_bytes=verdict.need.total,
                                 free_bytes=verdict.free, where=verdict.where)
            ctx.ui.say(f"Not enough space: {verdict.message}. Pick another drive.", "red")

    # ---- voice ----
    def _voice(self, ctx: StepContext, channel_name: str) -> dict[str, Any]:
        raw = ctx.raw_answers
        if isinstance(raw.get("voice"), dict) and raw["voice"]:
            return dict(raw["voice"])
        if not ctx.ui.interactive:
            return {"mode": "preset", "speaker": PRESET_VOICES[0]}
        mode = ctx.ui.choose("Narrator voice: preset, design (describe it) or clone (from a recording)?",
                             ["preset", "design", "clone"], default="preset")
        if mode == "preset":
            ctx.ui.say("Listen to the four preset voices:")
            for name in PRESET_VOICES:
                preview_voice(ctx, name)
            speaker = ctx.ui.choose("Which voice do you want?", list(PRESET_VOICES), default=PRESET_VOICES[0])
            return {"mode": "preset", "speaker": speaker}
        name = default_voice_name(channel_name)
        if mode == "design":
            desc = ctx.ui.ask("Describe the narrator in a sentence (age, tone, pace)")
            return {"mode": "design", "speaker": None, "description": desc, "name": name}
        return {"mode": "clone", "speaker": None, "name": name}

    # ---- keys ----
    @staticmethod
    def _say_unchecked(ctx: StepContext, name: str, label: str, answer: sa.Answer, *, saved: bool) -> None:
        """Tell the owner (setup's window or console, once per key) that a key could not be checked now: a
        warning (NS-W501 Pexels, NS-W502 Pixabay) that the window keeps as a notice on Verify and Done, and
        the install summary lists (`ctx.warn`)."""
        if answer.checked:
            return
        ctx.log.warn("key_unchecked", name=name, kind=answer.kind, code=answer.code, detail=answer.why)
        ctx.warn("NS-W501" if answer.provider == "pexels" else "NS-W502",
                 unchecked_words(label, answer, saved=saved))

    def _keys(self, ctx: StepContext) -> None:
        if ctx.simulate:
            ctx.ui.say("Simulation: API key checks are skipped.", "dim")
            for name in KEY_NAMES:
                if ctx.raw_answers.get(name):
                    ctx.store.set(name, str(ctx.raw_answers[name]))
            return
        specs = [
            (PEXELS_KEY, "Pexels", PEXELS_URL, validate_pexels, "NS-E501"),
            (PIXABAY_KEY, "Pixabay", PIXABAY_URL, validate_pixabay, "NS-E502"),
        ]
        client = ctx.http_factory()
        try:
            # Both keys are optional (Pexels stopped giving out new keys; Settings takes a key later).
            for name, label, url, validator, _code in specs:
                provided = ctx.raw_answers.get(name)
                # A key the answers name, also as "" (read as None), is answered: "" is skip. Only a key they
                # leave out is asked for, and only where a person can answer (the Ui is not interactive in an
                # unattended run).
                named = name in ctx.raw_answers
                value = provided or ctx.store.get(name)
                if value and not provided:
                    # a key saved by an earlier setup or in Settings: when the site says it is wrong now,
                    # setup must not stop (the first clean dev-mode install died on a stale key left in
                    # Credential Manager); it is forgotten and Settings takes a new one. Any answer that does
                    # not say the key is wrong (busy, failing, out of reach, not understood) keeps it (card
                    # stock-truth).
                    try:
                        answer = validator(client, str(value))
                    except NsError as e:
                        ctx.ui.say(f"The saved {label} key was not accepted ({e.detail}); it was "
                                   "removed. Add a key in Settings after setup.", "yellow")
                        ctx.log.warn("key_rejected_removed", name=name, detail=e.detail)
                        ctx.store.delete(name)
                        value = None
                    else:
                        self._say_unchecked(ctx, name, label, answer, saved=True)
                elif value:
                    # an answers-file key: a wrong one stops setup (NS-E501/NS-E502); one that could not be
                    # checked now is kept with a warning, and the check before the first video asks again
                    self._say_unchecked(ctx, name, label, validator(client, str(value)), saved=False)
                elif ctx.ui.interactive and not named:
                    ctx.ui.say(f"{label} key (free, optional, Enter to skip): {url}")
                    for attempt in range(3):
                        value = ctx.ui.ask(f"Paste your {label} API key", "", secret=True).strip()
                        if not value:
                            break
                        try:
                            self._say_unchecked(ctx, name, label, validator(client, value), saved=False)
                            break
                        except Exception as e:
                            ctx.ui.say(f"That key did not work: {e}", "red")
                            if attempt == 2:
                                raise
                if not value:
                    ctx.raw_answers[name] = None
                    ctx.log.info("key_skipped", name=name)
                    continue
                ctx.store.set(name, str(value))
                ctx.raw_answers[name] = None  # never keep a key in the working copy
                ctx.log.info("key_stored", name=name)
        finally:
            client.close()
        if not any_key_stored(ctx.store):
            # the answers are not resolved yet at this point, so read the raw one (a dev install ignores it)
            if ctx.raw_answers.get("fake_footage") is True and not ctx.dev_mode:
                ctx.ui.say("Engine test (fake_footage): story jobs use placeholder footage; "
                           "no stock-footage key is needed.")
            else:
                ctx.ui.say(NO_KEY_NOTICE, "yellow")
                ctx.log.warn("no_stock_key", hint="add a Pixabay key in Settings before the first video")

    # ---- run ----
    def _voice_carried(
        self,
        ctx: StepContext,
        earlier: tuple[dict[str, Any], str] | None,
        diff: list[reinstall.Change],
        voice: dict[str, Any],
    ) -> bool:
        """True when the voice is the one an earlier install already had, so the name rule is not applied.

        With kept answers (another file in use, or the window's copy) it is carried when the new answers do
        not change it. Without them, the answers in use may be the saved ``config/answers.json`` itself (the
        fallback of ``find_answers``; an update that only adds an API key): the voice is carried when it
        equals the saved one. A window on a first install writes that same file with choices typed now, so
        a window never counts.
        """
        if earlier:
            return "voice" not in {c.key for c in diff}
        saved = self._answers_file(ctx)
        if ctx.ui.bridge or not saved.is_file():
            return False
        try:
            return load_raw(saved).get("voice") == voice
        except (AnswersError, OSError):
            return False

    def run(self, ctx: StepContext) -> None:
        """Resolve every answer, prepare the home folder and write config/answers.json (no secrets)."""
        self._ran = True
        earlier = reinstall.kept_answers(ctx)
        diff = reinstall.changes(ctx, earlier[0], ctx.raw_answers) if earlier else []
        if earlier and diff:
            ctx.ui.say(f"{earlier[1]} differ from your earlier install's (config\\answers.json): "
                       f"{'; '.join(c.text() for c in diff)}. They win for every choice they name; the "
                       "choices they leave out stay as they were.", "yellow")
            ctx.log.info("answers_changed", changes=[c.key for c in diff])
        unfinished = reinstall.unfinished_choices(ctx)
        if unfinished:
            ctx.ui.say(f"The answers in {ctx.answers_path} replace choices saved by a setup window that did "
                       f"not finish ({'; '.join(c.text() for c in unfinished)}); the install follows the "
                       "answers in that file.", "yellow")
            ctx.log.info("unfinished_choices_replaced", changes=[c.key for c in unfinished])
        keys = reinstall.new_keys(ctx)
        if keys:        # never the value: the name of the service only
            ctx.ui.say("Your answers carry a " + " and a ".join(reinstall.KEY_LABELS.get(k, k) for k in keys)
                       + " API key: it is checked and kept in the Windows keyring, and removed from the "
                       "file afterwards.", "yellow")
            ctx.log.info("answers_keys_new", names=keys)
        if earlier:
            reinstall.inherit(ctx, earlier[0])
        raw = ctx.raw_answers
        merged: dict[str, Any] = {k: v for k, v in raw.items() if k not in KEY_NAMES}

        ram = float((ctx.preflight or {}).get("ram_gb") or 32)
        custom = None if ctx.dev_mode else raw.get("llm_custom") or None      # a dev install stubs Small only
        custom_need = diskneed.custom_entry(custom)   # the window's rule; a malformed entry is reported below
        # Balanced is the recommended default; a PC under 32 GB of RAM starts on Small (the fallback).
        default_tier = recommended_tier(ram, ctx.manifest)
        if custom:
            tier = "small"          # llm_custom replaces the tier's model; no RAM rule applies
        else:
            if default_tier == "small" and raw.get("llm_tier") in (None, ""):
                needs = story_model.min_ram_gb(ctx.manifest, "balanced")
                ctx.ui.say(f"This PC has {ram:.0f} GB of memory, so Small is selected. Balanced needs "
                           f"{needs} GB.")
            asked = self._asked(ctx, "llm_tier", "LLM size: small, balanced or best?", default_tier)
            tier = str(asked or default_tier)
        if ctx.dev_mode:
            tier = "small"          # stubs of the Small model; the RAM rule below does not apply
        if tier not in story_model.TIERS:
            raise AnswersError(f"llm_tier must be small, balanced or best, not {tier!r}")
        model = story_model.entry(ctx.manifest.profiles["gpu"], "gpu", tier)
        if tier != "small" and not story_model.enough_ram(model, ram):
            needs = story_model.min_ram_gb(ctx.manifest, tier)
            raise AnswersError(f"llm_tier '{tier}' needs {needs} GB of RAM; this PC has {ram:.0f} GB")
        merged["llm_tier"] = tier

        home = self._pick_home(ctx, tier, custom_need)
        ctx.relocate(home)
        ctx.paths.ensure()
        first = first_install(ctx)  # after the home is final: the record and the flags are that home's
        if drive_type(ctx.preflight, home) == "HDD":
            ctx.warn("NS-W106", str(home))
        # NIGHTSHIFT_HOME that names another Nightshift folder (one that exists, or whose drive is not there
        # now) is that install's: it is not set here. The scheduler step decides it with the Desktop
        # shortcuts and says so; one yes moves both. When Windows does not say what it holds, it is left too.
        var_state, var_name = home_var_now(ctx)
        var_theirs = var_state in ("unread", *shortcuts_view.KEPT)
        if not var_theirs and not set_user_env(ctx.runner, HOME_VAR, str(home)):
            raise make_error("NS-E121", "could not set the NIGHTSHIFT_HOME user variable")
        merged["home_path"] = str(home)

        chan = dict(raw.get("channel") or {})
        name = chan.get("display_name") or self._asked(ctx, "_channel_name", "Channel name")
        niche = chan.get("niche") or self._asked(
            ctx, "_channel_niche", "Channel niche (for example horror fiction)"
        )
        if not name or not niche:
            raise AnswersError("channel.display_name and channel.niche are required")
        language = chan.get("language") or self._asked(ctx, "_channel_language", "Story language", "en")
        language = language or "en"
        seeds = chan.get("seed_keywords")
        if seeds is None:
            text = self._asked(ctx, "_channel_seeds", "Seed keywords, comma separated (optional)", "") or ""
            seeds = [s.strip() for s in text.split(",") if s.strip()]
        merged["channel"] = {"display_name": name, "niche": niche, "language": language,
                             "seed_keywords": list(seeds)}

        merged["voice"] = self._voice(ctx, str(name))
        if merged["voice"].get("mode") == "clone" and not raw.get("voice_ref_audio_path"):
            if not ctx.ui.interactive:
                raise AnswersError("a cloned voice needs voice_ref_audio_path in answers.json")
            merged["voice_ref_audio_path"] = ctx.ui.ask("Path of the 3 to 10 second voice recording")
            merged["voice_ref_text"] = ctx.ui.ask("What is said in the recording?")
            merged["voice_rights_confirmed"] = ctx.ui.confirm("I own or have the rights to this voice", False)

        mpw = self._asked(ctx, "masters_per_week", "Long videos per week (1 to 3)", "1")
        merged["masters_per_week"] = int(mpw or 1)
        run_time = self._asked(ctx, "run_time", "Nightly run time (24 hour clock)", "03:00") or "03:00"
        while not RUN_TIME_RE.match(run_time):
            if not ctx.ui.interactive:
                raise AnswersError("run_time must be HH:MM (24 hour clock)")
            run_time = ctx.ui.ask("Please use HH:MM, for example 03:00", "03:00")
        merged["run_time"] = run_time
        # The one optional question, off by default. The window asks it itself (its switch), an answers file
        # answers with `nightly`; nobody at the keyboard means no. A no is not written down: no answer and no
        # are the same thing for the scheduler step.
        asks = first and raw.get("nightly") is None and ctx.ui.interactive and not ctx.ui.bridge
        if asks and not ctx.dev_mode and ctx.ui.confirm(NIGHTLY_QUESTION, False):
            merged["nightly"] = True
        # A second Nightshift on this PC: the Desktop shortcuts of another install are kept unless the owner
        # says yes here (Enter is no), in the window (its switch) or in the answers file (`shortcuts_here`).
        # A no is not written down. Asked whenever the questions run and another install holds the Desktop.
        # The same yes moves NIGHTSHIFT_HOME and the `ns` and `studio` commands (card FN-3), so the question
        # is asked when any of them is another install's.
        if raw.get("shortcuts_here") is None and ctx.ui.interactive and not ctx.ui.bridge:
            theirs = desktop_of_another(ctx)
            var_named = var_name if var_state in shortcuts_view.KEPT else None
            now = None if ctx.dev_mode else user_path(ctx.runner)  # a dev install never takes the commands
            cmds = commands.others_commands(now.value if now else None, home)
            asked = shortcuts_view.question(theirs, var_named, cmds)
            if (theirs or var_named or cmds) and ctx.ui.confirm(asked, False):
                merged["shortcuts_here"] = True

        if "install_code" in raw and raw["install_code"] is not None:
            merged["install_code"] = bool(raw["install_code"])
        elif ctx.ui.interactive:
            merged["install_code"] = ctx.ui.confirm("Install Nightshift Code (offline assistant)?", True)
        else:
            merged["install_code"] = True       # nobody to ask: the question's own default

        flag = raw.get("include_voicedesign")
        merged["include_voicedesign"] = None if flag is None else bool(flag)

        source = self._asked(ctx, "models_source", "Folder with the model files (blank to download)", "")
        if source and not Path(source).is_dir():
            raise AnswersError(f"models_source folder not found: {source}")
        merged["models_source"] = source or None
        merged["allow_cpu"] = bool(raw.get("allow_cpu", False))
        merged["restore_from"] = raw.get("restore_from")

        for key in ("voice_ref_audio_path", "voice_ref_text", "voice_rights_confirmed"):
            if key in raw and key not in merged:
                merged[key] = raw[key]
        # The name rule is for a voice typed now. A voice the earlier install already had (inherited because
        # the new answers leave it out, or named again unchanged) was accepted by 0.1.x, so it is read as
        # saved answers; a voice the new answers change keeps the rule on (defect D-24).
        carried = self._voice_carried(ctx, earlier, diff, merged["voice"])
        ans = build_answers({**merged, PEXELS_KEY: None, PIXABAY_KEY: None}, saved=carried)

        self._keys(ctx)
        ans = ctx.constrain(ans)
        ctx.answers = ans
        if ctx.tiny_story:
            ctx.ui.say(
                "Engine test (tiny_story): the story text stages use the thresholds of a 1 to 2 GB "
                "model, so a tiny model can finish a story. For testing only."
            )
        if ctx.fake_gpu:
            ctx.ui.say(
                "Test install (fake_gpu): the engine runs on a simulated graphics card, so the hand-over "
                "of the card can be tested on a PC without one. Every place that shows the card says "
                "'simulated'."
            )
        elif ctx.fake_gpu_asked:    # a normal install: the switch would do nothing, and setup says so
            ctx.warn("NS-W121", "answers.json says fake_gpu: true")
        if ans.voice.mode == "design" and ans.include_voicedesign is False:
            ctx.warn("NS-W114", ans.voice.name or ans.voice.description or "")
        # What comes from the changed choices is applied BEFORE the answers are saved: when that fails, the
        # saved file still says what the files were made from, and a rerun sees the same change again.
        lines = reinstall.apply(ctx, earlier[0] if earlier else {}, ans, diff)
        write_answers(self._answers_file(ctx), ans)
        ctx.log.info("answers_saved", channel=slugify(ans.channel.display_name), tier=tier)
        self._summary(ctx, ans)
        for line in lines:
            ctx.ui.say(line)
        reinstall.forget_kept(ctx)

    @staticmethod
    def _summary(ctx: StepContext, ans: InstallerAnswers) -> None:
        ctx.ui.table(
            "Your choices", ["Setting", "Value"],
            [
                ["Install folder", str(ctx.paths.home)],
                ["Channel", f"{ans.channel.display_name} ({ans.channel.niche}, {ans.channel.language})"],
                ["Voice", f"{ans.voice.mode}: {ans.voice.speaker or ans.voice.description}"],
                ["Long videos per week", str(ans.masters_per_week)],
                ["Nightly run time", ans.run_time],
                *([["Run by itself every night", "yes" if ans.nightly else "no (Settings switches it on)"]]
                  if ctx.flag(FIRST_INSTALL) is True and not ctx.dev_mode else []),
                ["Nightshift Code", "yes" if ans.install_code else "no"],
                ["Voice design model", voicedesign_row(ctx, ans)],
                ["LLM size", f"custom: {ans.llm_custom.file}" if ans.llm_custom else ans.llm_tier],
                ["Model files", ans.models_source or "download"],
            ],
        )

    def verify(self, ctx: StepContext) -> None:
        """Answers are saved, the home tree exists and the user variable points at it."""
        ans = ctx.ensure_answers()
        if not self._answers_file(ctx).is_file():
            raise AnswersError("config/answers.json was not written")
        if not ctx.paths.config.is_dir():
            raise make_error("NS-E121", f"{ctx.paths.home} was not created")
        # The variable names this install, or another Nightshift folder (one that exists, or whose drive is
        # not there now): that install's, left until the owner's yes (the scheduler step says so), or it
        # could not be read. A variable that is unset or names a deleted folder is nobody's: it is set here
        # (a Repair after the other install was uninstalled comes this way without `run`), and only a
        # refused write is a failed step.
        var_state, current = home_var_now(ctx)
        if var_state in ("none", "gone") and not set_user_env(ctx.runner, HOME_VAR, str(ctx.paths.home)):
            raise make_error("NS-E121", f"NIGHTSHIFT_HOME is {current!r}, expected {str(ctx.paths.home)!r}")
        ctx.log.info("answers_verified", tier=ans.llm_tier, stock_key=any_key_stored(ctx.store))
        if not self._ran:
            for line in reinstall.kept_lines(ctx, ans):
                ctx.ui.say(line)
