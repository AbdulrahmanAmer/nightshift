"""C2 `ns` console tool (spec 15.9). Thin wiring: each command delegates to its own module."""

import dataclasses
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from ns_common import __version__
from ns_common.atomic import write_text_atomic
from ns_common.commandline import render
from ns_common.devmode import is_bench
from ns_common.errors import NsError
from ns_common.logging import NsLogger
from ns_common.models import GateReport
from ns_common.paths import Paths, home_env
from ns_supervisor import (
    backup,
    control,
    doctor,
    homecheck,
    models_get,
    modelswap,
    notify,
    ownvoices,
    relaunch,
    releases,
    running_work,
    schedule,
    stopping,
    tune,
    update,
    update_job,
    updater_copy,
    verify,
)
from ns_supervisor.client import SupervisorClient, ensure_running, start_gate
from ns_supervisor.schedule_cfg import read_run_time
from ns_supervisor.services import venv_python


def echo(message: object = "", **kw: Any) -> None:
    """`typer.echo` for every line this CLI prints, with the `ns ...` and `studio ...` a sentence names
    given as this install's owner types them (FN-3, `ns_common.commandline.render`). A JSON line is
    printed as it is: the program that reads it renders what it shows."""
    text = message if isinstance(message, str) else str(message)
    if text[:1] not in ("{", "[") and not text.startswith("setup: "):
        text = render(text)
    typer.echo(text, **kw)

app = typer.Typer(help="Nightshift runtime tools", add_completion=False, cls=homecheck.InstallGuardGroup)
schedule_app = typer.Typer(help="The nightly scheduled task 'Nightshift Daily'", add_completion=False)
app.add_typer(schedule_app, name="schedule")
models_app = typer.Typer(help="Optional model downloads (VoiceDesign, the story model)", add_completion=False)
app.add_typer(models_app, name="models")


def _die(e: NsError | str, code: int = 1) -> typer.Exit:
    """Print an error (with its fix hint) and return the exit to raise."""
    if isinstance(e, NsError):
        echo(f"{e}", err=True)
        echo(f"Hint: {e.definition.hint}", err=True)
    else:
        echo(e, err=True)
    return typer.Exit(code)


def _client(paths: Paths) -> SupervisorClient:
    return SupervisorClient.from_runtime(control.runtime_or_default(paths))


@app.callback(invoke_without_command=True)
def _root(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        echo(f"ns {__version__}")
        return
    try:    # D-35: no install named or found: NS-E123 before any command opens or writes a home
        homecheck.check_root(ctx)
        # version-mismatch-writes: NS-E128 for a command that writes (the one table, `homeguard.COMMANDS`)
        # when this window's NIGHTSHIFT_HOME names an install of another version; reading goes on
        homecheck.check_home(ctx, "ns")
    except NsError as e:
        raise _die(e) from e


@app.command("stop")
def cmd_stop() -> None:
    """Stop the engine and every model process (what 'Nightshift - Stop All' runs)."""
    paths = Paths.from_env()
    failed: list[str] = []
    try:
        works = running_work.running(paths)
    except Exception as e:  # noqa: BLE001 - a record that cannot be read must not stop the stop
        works = []
        echo(f"Could not read which jobs run ({type(e).__name__}); stopping the engine anyway.")
    if works:
        # a person asked: say what goes with it, and that nothing is lost (a stopped run or job continues from
        # the stage it reached: Retry on its card in the Queue, or the next night's run)
        echo(f"Running now: {running_work.describe(works)}.")
        echo("Stopping it too. The work done so far is kept; it continues from where it stopped "
             "(Retry on its card in the Queue, or the next night's run while Automatic runs are on).")
        ended = running_work.end(paths, works, family=stopping.family())
        for line in ended.lines:
            echo(line)
        failed += ended.not_ended
        for item in ended.not_ended:
            echo(f"Could not end {item}.")
    report = control.stop_report(paths, _client(paths), say=echo)    # (setup's Repair stops Nightshift here)
    for line in report.lines:
        echo(line)
    failed += report.failed
    if failed:
        raise _die("Nightshift is NOT stopped: " + "; ".join(failed) + ".")


@app.command("doctor")
def cmd_doctor(
    bundle: Annotated[bool, typer.Option("--bundle", help="Write the diagnostics zip.")] = False,
    out_dir: Annotated[Path | None, typer.Option("--out-dir", hidden=True)] = None,
) -> None:
    """Check the install; with --bundle, collect logs and reports into a zip to send back.

    The check also runs what every start of Nightshift runs: it finishes or undoes an interrupted
    `ns update --rollback` and says what it did in the row "program folders"."""
    paths = Paths.from_env()
    if bundle:
        try:
            app: Path | None = control.app_path(paths)
        except OSError:     # install_state.json cannot be opened: the zip is still written (bundle_notes)
            app = None
        out = doctor.build_bundle(paths, out_dir=out_dir, app=app)
        echo(f"Diagnostics written to {out}")
        for line in doctor.bundle_notes(paths):
            echo(line)
        return
    bad = 0
    def waiting() -> None:  # (the start check waits up to 60 s behind an update or a rollback)
        echo("Waiting for another Nightshift program (an update or a rollback) to finish, up to 60 s")

    for name, ok, detail in doctor.diagnose(paths, _client(paths), on_wait=waiting):
        warn = ok and detail.startswith(doctor.WARN)    # not a failure, but the owner has something to do
        mark = "WARN" if warn else ("ok" if ok else "FAIL")
        echo(f"[{mark}] {name}: {detail.removeprefix(doctor.WARN) if warn else detail}")
        bad += 0 if ok else 1
    if bad:
        raise typer.Exit(1)


def _stop_started_engine(client: SupervisorClient) -> None:
    """Shut down the headless engine `ns verify` started itself, so it does not linger (auto-exit is 30 min).

    A headless engine never starts the dashboard service; leaving it behind made the Dashboard shortcut
    find a running engine and open a page that was never served. An engine that was already up is left alone.
    """
    try:
        if client.is_up():
            client.shutdown(30)
            if not control.wait_down(client, 45):
                echo("The verify engine is slow to exit.", err=True)
    except NsError as e:
        echo(f"Could not stop the verify engine: {e}", err=True)


@app.command("verify")
def cmd_verify(
    quick: Annotated[
        bool, typer.Option("--quick", help="Health, one completion, one sentence per installed voice mode.")
    ] = False,
    downloads: Annotated[
        bool,
        typer.Option(
            "--downloads",
            help="Only re-hash the downloaded models and programs against manifest.json (no engine).",
        ),
    ] = False,
    voices: Annotated[
        bool,
        typer.Option("--voices", help="Only make, hear and remove one voice of each kind (a few minutes)."),
    ] = False,
) -> None:
    """Check every service and benchmark them; writes logs\\verify-report.json."""
    paths = Paths.from_env()
    if downloads:
        from installer.stage2 import verify_downloads

        raise typer.Exit(verify_downloads.run(paths, control.app_path(paths), echo))
    try:        # nothing is started on settings that cannot be read: NS-E125 names the file and the way out
        rt = control.read_runtime(paths)
    except NsError as e:
        raise _die(e) from e
    client = _client(paths)
    try:        # D-39b: refused before anything is written (no report, no schedule change)
        start_gate(paths, client)
    except NsError as e:
        echo(f"Could not start the engine: {e}", err=True)
        echo(f"Hint: {e.definition.hint}", err=True)
        raise typer.Exit(1) from e
    if quick:
        _settle_schedule(paths)
        if _adopt_model(paths):
            rt = control.read_runtime(paths)
    started_here = not client.is_up()
    try:
        ensure_running(client, paths, headless=True)
    except NsError as e:
        echo(f"Could not start the engine: {e}", err=True)
    try:
        if voices:
            report = GateReport(
                slice="verify-voices", date=datetime.now().isoformat(timespec="seconds"), machine={},
                checks=ownvoices.check(paths, rt, client, echo, measure=True), dev_mode=rt.dev_mode,
            )
        else:
            report = verify.run_verify(paths, rt, client, quick=quick, progress=echo)
    finally:
        if started_here:
            _stop_started_engine(client)
    if voices:
        f = write_text_atomic(
            ownvoices.report_path(paths), json.dumps(report.model_dump(mode="json"), indent=2) + "\n"
        )
        for line in verify.format_lines(report):
            echo(line)
        echo(f"Report: {f}")
        raise typer.Exit(0 if report.passed else 1)
    f = verify.write_report(paths, report)
    for line in verify.format_lines(report):
        echo(line)
    try:   # a voice that did not speak: its sentence waits as a morning note, once (verify.leave_voice_notes)
        verify.leave_voice_notes(paths, report.checks)
    except Exception:  # the exit code and the report do not depend on it
        pass
    echo(f"Report: {f}")
    if not report.passed:
        raise typer.Exit(1)


@app.command("tune")
def cmd_tune(
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the sweep matrix and exit.")] = False,
) -> None:
    """Find the fastest llama-server flags for this PC and save them to runtime.json."""
    paths = Paths.from_env()
    try:
        rt = control.read_runtime(paths)
    except NsError as e:
        raise _die(e) from e
    if dry_run:
        for line in tune.matrix_lines(rt):
            echo(line)
        return
    try:        # D-48: it starts llama-server and saves runtime.json: not on unfinished environments
        start_gate(paths)
    except NsError as e:
        raise _die(e) from e
    if rt.dev_mode:
        echo("Dev mode: the language model is a fake, so there is nothing to tune.")
        return
    if not rt.llama.model_path:
        raise _die("runtime.json has no llama model_path; run the installer first.")
    with tune.gpu_reservation(_client(paths)):
        outcome = tune.tune(paths, rt, tune.ProcessRunner(paths), settle=tune.card_settler(paths, rt))
    for w in outcome.warnings:
        echo(f"warning: {w}")
    if not outcome.ok or outcome.flags is None:
        raise _die("tune: no configuration loaded; runtime.json was left unchanged. See logs\\tune-*.json.")
    echo(outcome.words)
    if outcome.context_note:
        echo(outcome.context_note)
    echo("Saved to runtime.json.")


def _settle_schedule(paths: Paths) -> None:
    """Bring `schedule.json` in line with the task before an OLDER updater re-registers it (D-28).

    The updaters of 0.1.14 and the 0.1.15 candidates run their own re-register step after this command, and
    this command is the only code of the new version they run before it. 0.1.14's step registers the task
    ENABLED whenever `schedule.json` has a time, so a task the owner disabled or deleted in Task Scheduler
    must have no record by then; an enabled one keeps its record, at the task's own time. One bounded look
    (`schedule.READ_TIMEOUT_S`); it never raises and never changes what `ns verify` answers. If the look
    fails the record stays as it was, and a 0.1.14 updater then does what 0.1.14 always did.
    """
    try:
        if read_run_time(paths) is None:    # what the older updater asks: no time, no re-registration
            return
        schedule.sync_record(paths, log=NsLogger("verify", paths.logs))
    except Exception:  # a check of the engine must not fail on the task
        return


def _adopt_model(paths: Paths) -> bool:
    """Inside an update: move the install to the story model of the version just put in place, before the
    check, so that the check runs on it (08a-01; `modelswap` says why here). Outside an update (`ns verify`
    by hand) nothing is downloaded. True when `runtime.json` changed. It never raises: an install that could
    not be moved is checked, and goes on, on its former model."""
    if update_job.busy(paths) is None:
        return False
    try:
        swap = modelswap.adopt(paths, control.app_path(paths), echo)
    except Exception as e:  # noqa: BLE001 - the former model is in runtime.json and works
        NsLogger("models", paths.logs).error("model_swap_failed", f"{type(e).__name__}: {e}")
        echo(f"The story model was not changed: {e}", err=True)
        return False
    if swap.said:
        echo(swap.said)
    return swap.state == modelswap.MOVED


def _stop_engine(paths: Paths) -> None:
    """D-46: an update, rollback or resync stops Nightshift as one sequence (`stopping`): ask the engine, wait
    for it AND every program of the environments (the holder check's list), end what is ours by its recorded
    process, and only then does the holder check refuse, naming what is left. Each line goes to the log."""
    refusal = running_work.update_refusal(paths)     # a job that began after the command looked (08a-03)
    if refusal is not None:
        raise NsError("NS-E706", refusal)
    for line in control.stop(paths, _client(paths), holders=lambda: update.holders(paths), say=echo):
        echo(line)


def _sync(paths: Paths, app_dir: Path) -> None:
    update.resync_venvs(app_dir, paths, say=echo)     # (a wait for a file in use is shown)


def _reregister(paths: Paths, app_dir: Path) -> list[str]:
    """The update's last step: the task is registered again only while it is enabled (D-28).

    `schedule.reregister` decides: off (no record), a dev install and a task the owner disabled or deleted in
    Task Scheduler are left exactly as they are; an enabled task keeps its state and its own run time.
    """
    try:
        note = schedule.reregister(paths, app_dir, log=NsLogger("update", paths.logs))
    except schedule.ScheduleError as e:
        return [f"scheduled task NOT re-registered: {e}"]
    return [note] if note else []


def _apply_update(
    paths: Paths,
    zip_path: Path | None,
    rollback: bool,
    github: bool,
    git: bool = False,
    channel: str = "stable",
) -> update_job.Outcome:
    """Do the update in this process (the worker). Prints progress; its last line is a JSON result."""
    app_dir = control.app_path(paths)
    env = update.UpdateEnv(
        stop=lambda: _stop_engine(paths),
        sync=lambda a: _sync(paths, a),
        verify=lambda a: update.verify_quick(a, venv_python(paths, "supervisor")),
        reregister=lambda a: _reregister(paths, a),
        settle=lambda: control.wait_down(_client(paths)),
        say=echo,
    )
    if rollback:
        res = update.rollback_app(app_dir, env, paths=paths)
    elif git:
        res = update.git_update(app_dir, env, paths=paths, channel=channel)
    elif github:
        rel = releases.fetch_latest()
        current = update.current_version(app_dir)
        if not releases.is_newer(rel.version, current):
            msg = f"Already on the newest version ({current})."
            echo(msg)
            echo(json.dumps({"updated": False, "old": current, "new": current}))
            return update_job.Outcome(msg, current, current, updated=False)
        echo(f"Downloading {rel.zip_name} ...")
        res = update.update_app(releases.download(rel, paths.data / "updates"), app_dir, env, paths=paths)
    else:
        assert zip_path is not None
        res = update.update_app(zip_path, app_dir, env, paths=paths)
    msg = f"Now on {res.new_version} (was {res.old_version})."
    if res.settings:        # a rollback says what became of the settings files (the dashboard shows it)
        msg += " " + res.settings
    echo(msg)
    for n in res.notes:
        echo(f"  {n}")
    result: dict[str, object] = {"updated": True, "old": res.old_version, "new": res.new_version}
    if res.release_notes:
        result["release_notes"] = res.release_notes
    echo(json.dumps(result))
    return update_job.Outcome(msg, res.old_version, res.new_version, updated=True,
                              release_notes=res.release_notes)


@app.command("update")
def cmd_update(
    zip_path: Annotated[Path | None, typer.Argument(help="Nightshift-Update-<version>.zip")] = None,
    rollback: Annotated[bool, typer.Option("--rollback", help="Restore the previous version.")] = False,
    check: Annotated[bool, typer.Option("--check", help="Is a newer release on GitHub?")] = False,
    github: Annotated[
        bool, typer.Option("--github", help="Download the newest GitHub release, verify it and apply it.")
    ] = False,
    git: Annotated[
        bool, typer.Option("--git", help="Cloned-repo install: pull the newest release or main, re-sync.")
    ] = False,
    channel: Annotated[
        str, typer.Option("--channel", help="With --git: stable (newest release tag) or main.")
    ] = "stable",
    detach: Annotated[
        bool,
        typer.Option("--detach", help="Start the update in the background and return at once."),
    ] = False,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait",
            help="Follow the update and exit with its result (0 done, 1 otherwise). Only for a program "
            "that does not run from Nightshift's own Python environments; `ns` itself cannot wait.",
        ),
    ] = False,
    watched: Annotated[bool, typer.Option("--watched", hidden=True)] = False,
    worker: Annotated[bool, typer.Option("--worker", hidden=True)] = False,
    log: Annotated[Path | None, typer.Option("--log", hidden=True)] = None,
    home: Annotated[Path | None, typer.Option("--home", hidden=True)] = None,
    wait_pid: Annotated[int | None, typer.Option("--wait-pid", hidden=True)] = None,
) -> None:
    """Apply a release zip (verified, with automatic rollback), go back one version, or use GitHub.

    The update runs in a detached worker process, so stopping the engine (or closing the dashboard that
    started it) cannot kill it half way through the swap. This command never waits for it (D-39): it runs
    from the supervisor venv and holds `Scripts\\ns.exe` open for as long as it lives, which the worker's
    re-sync has to replace. It checks what can be checked without changing anything, starts the worker
    with its own pid to wait for, opens the progress window (a terminal; `--detach` and the dashboard get
    none) and returns.
    """
    if sum([zip_path is not None, rollback, check, github, git]) != 1:
        raise _die("give exactly one of: a zip file, --rollback, --check, --github, --git", 2)
    if channel not in update.CHANNELS:
        raise _die("--channel must be one of: " + ", ".join(update.CHANNELS), 2)
    if channel != "stable" and not git:
        raise _die("--channel main works with --git only", 2)
    if wait and detach:
        raise _die("--wait and --detach cannot be used together", 2)
    if home is not None:
        os.environ.update(home_env(home))   # named on the command line: for this process and its children
    paths = Paths.from_env()
    if is_bench(paths) and not check:
        raise _die("this is a bench home: it runs the program of a checkout, which no update may replace", 2)
    if wait and not worker and update_job.runs_from_venvs(paths):
        # (refused before anything is started: a --wait that returned early would report a result it
        # does not know, and one that stayed would hold the files the update replaces: D-39)
        raise _die(
            "--wait cannot be used with Nightshift's own ns: this command runs from the Python environments "
            "the update replaces, so it has to end before the update goes on. Nothing was started. In a "
            "script, run the same command with --detach instead; its JSON line names 'follow', a script "
            "to run with: powershell -NoProfile -ExecutionPolicy Bypass -File <follow>. That prints the "
            "progress and exits 0 when the update is done, 1 otherwise.",
            2,
        )
    if check:
        _update_check(update.current_version(control.app_path(paths)))
        return
    if worker:
        def discard_copy() -> None:
            """After a successful relaunch: have a helper delete the venv copy this worker runs from."""
            updater_copy.discard_own_copy(paths, spawn=update_job.spawn_detached, log=log)

        code = update_job.run_worker(
            paths, lambda: _apply_update(paths, zip_path, rollback, github, git, channel), log=log,
            wait_pid=wait_pid,
            old_version=update.current_version(control.app_path(paths)),
            relaunch=relaunch.default_relaunch(paths),
            cleanup=discard_copy,
            watched=watched,
        )
        raise typer.Exit(code)
    forwarded: list[str] = []
    what = "The update"
    if zip_path is not None:
        try:
            # F1: a zip that is damaged or not signed by a key this version trusts: nothing is started
            new_version, _prefix = update.verify_package(zip_path.resolve())
        except NsError as e:
            raise _die(e) from e
        what = f"The update to {new_version}"
        forwarded.append(str(zip_path.resolve()))        # the worker starts in another folder
    if rollback:
        app_dir = control.app_path(paths)
        nothing = update.rollback_refusal(app_dir)       # read-only, like the zip check: nothing is started
        if nothing is not None:
            raise _die(NsError("NS-E702", f"{nothing} {update.where_now(paths, app_dir)}"))
        what = "The rollback"
        forwarded.append("--rollback")
    if github:
        forwarded.append("--github")
    if git:
        forwarded += ["--git", "--channel", channel]
    running = update_job.busy(paths)                     # one update, rollback or repair at a time
    if running is not None:
        raise _die(NsError("NS-E705", running))
    working = running_work.update_refusal(paths)         # never under a running night or job (08a-03)
    if working is not None:
        raise _die(NsError("NS-E706", working))
    background = detach or update_job.under_engine()
    if watched or wait or not background:               # somebody shows this run's result as it ends
        forwarded.append("--watched")
    try:
        # (--wait: this process is outside the venvs and stays, so the worker has nobody to wait for)
        pid, log_file = update_job.launch(paths, forwarded, wait_pid=None if wait else os.getpid())
    except NsError as e:
        raise _die(e) from e
    if wait:
        raise typer.Exit(update_job.follow(paths, pid, log_file, echo))
    if background:
        echo(f"The update runs in the background; Nightshift will close. Progress: {log_file}")
        started: dict[str, object] = {
            "started": True, "log": str(log_file), "status": str(update_job.status_file(paths)), "pid": pid,
        }
        script = update_job.write_wait_script(paths, pid, log_file)
        if script is not None:
            started["follow"] = str(script)
        echo(json.dumps(started))
        return
    window = update_job.start_follower(paths, pid, log_file)
    echo(update_job.handover_sentence(what, log_file, window=window))


def _update_check(current: str) -> None:
    """Print the answer of `ns update --check`: a sentence, then one JSON line the dashboard parses."""
    try:
        result = releases.check(current)
    except NsError as e:
        raise _die(e) from e
    if result["update_available"]:
        echo(f"Version {result['latest']} is available (you have {current}). Run: ns update --github")
    else:
        echo(f"Up to date ({current}).")
    echo(json.dumps(result))


@app.command("backup")
def cmd_backup(
    out: Annotated[Path | None, typer.Option("--out", help="Target zip (default: Desktop).")] = None,
) -> None:
    """Back up settings, voices, the database and exemplars (never models or videos)."""
    notes: list[str] = []
    try:
        f = backup.make_backup(Paths.from_env(), out, notes=notes)
    except NsError as e:  # NS-E120 (the keys copy could not be locked), NS-E119: code, message and hint
        raise _die(e) from e
    except OSError as e:  # a full disk, a folder that refuses files: a sentence, not a traceback
        raise _die(f"The backup could not be written: {e}") from e
    echo(f"Backup written to {f}")
    from ns_common import dbrestore

    dbrestore.daily_backup(Paths.from_env())  # the day's copy in data\backup too: the doctor looks there
    for line in notes:
        echo(line)


@app.command("restore")
def cmd_restore(
    zip_path: Annotated[Path, typer.Argument(help="nightshift-backup-<date>.zip")],
    all_files: Annotated[bool, typer.Option("--all", help="Also restore runtime.json.")] = False,
) -> None:
    """Restore a backup (what it overwrites is kept in data\\backup\\pre-restore-*)."""
    paths = Paths.from_env()
    if _client(paths).is_up():
        # the running engine holds data\studio.db open: the restore used to fail halfway (WinError 32) and
        # put everything back; now it says what to do before touching anything
        raise _die(NsError(
            "NS-E703",
            "Nightshift is running, so the database cannot be replaced. Stop it first (the 'Nightshift - "
            "Stop All' shortcut, or ns stop), then run the restore again. Nothing was changed.",
        ))
    try:
        lines = backup.restore_backup(paths, zip_path, include_machine=all_files)
    except NsError as e:
        raise _die(e) from e
    for ln in lines:
        echo(ln)


def _schedule_call(
    fn_name: str, time: str | None = None, disabled: bool = False, enable: bool = False
) -> None:
    paths = Paths.from_env()
    try:
        if fn_name == "install":
            msg = schedule.install(
                paths, time, control.app_path(paths), disabled=disabled, keep_state=True, enable=enable
            )
        elif fn_name == "remove":
            msg = schedule.remove(paths)
        else:
            msg = schedule.show(paths)
    except schedule.ScheduleUnrecorded as e:
        # Windows has the task and Nightshift's record does not: not "nothing changed" (NS-E204)
        raise _die(NsError("NS-W208", f"schedule {fn_name}: {e}")) from e
    except schedule.ScheduleError as e:
        # registering failed (NS-E204: register it), or removing or reading it (NS-E206: Task Scheduler)
        code = schedule.REGISTER_FAILED if fn_name == "install" else schedule.SWITCH_OFF_FAILED
        raise _die(NsError(code, f"schedule {fn_name}: {e}")) from e
    echo(msg)


#: The line `ns schedule install --setup` ends with: `setup: ` and `schedule.SetupResult` as JSON. Setup's
#: scheduler step (installer s09) reads it; the words for the owner are setup's.
SETUP_PREFIX = "setup: "


def _schedule_setup(
    time: str | None, setup: str, nightly: str | None, seen: str | None, was: str | None
) -> None:
    """`ns schedule install --setup first|again`: setup's decision about Automatic runs, as one JSON line.

    Exit 0 whatever Windows did (the result says it: setup never stops on the task); NS-E204 only for a
    wrong call or a dev install.
    """
    answers = {"yes": True, "no": False, None: None}
    if setup not in ("first", "again") or nightly not in answers or not time:
        usage = "schedule install --setup: first or again, with --time; --nightly yes or no"
        raise _die(NsError("NS-E204", usage))
    paths = Paths.from_env()
    try:
        res = schedule.setup_apply(
            paths, control.app_path(paths), first=setup == "first", nightly=answers[nightly], seen=seen,
            run_time=time, was=was,
        )
    except schedule.ScheduleError as e:
        raise _die(NsError("NS-E204", f"schedule install --setup: {e}")) from e
    echo(SETUP_PREFIX + json.dumps(dataclasses.asdict(res)))


@schedule_app.command("install")
def schedule_install(
    time: Annotated[str | None, typer.Option("--time", help="Local time HH:MM (default 03:00).")] = None,
    disabled: Annotated[
        bool,
        typer.Option(
            "--disabled",
            help="Register the task but switch it off (a dev install, or a pause). ns update leaves it off.",
        ),
    ] = False,
    enable: Annotated[
        bool,
        typer.Option("--enable", help="Switch the task on, even if you switched it off in Task Scheduler."),
    ] = False,
    setup: Annotated[str | None, typer.Option("--setup", hidden=True)] = None,      # setup's own call:
    nightly: Annotated[str | None, typer.Option("--nightly", hidden=True)] = None,  # see _schedule_setup
    seen: Annotated[str | None, typer.Option("--seen", hidden=True)] = None,
    was: Annotated[str | None, typer.Option("--was", hidden=True)] = None,
) -> None:
    """Register the daily task (wake the PC, run whether logged on or not, stop after 6 h).

    A task that already exists keeps its run time (without --time) and its state: a task you switched off in
    Task Scheduler stays off unless --enable. A task registered with --disabled is the exception: a plain
    `ns schedule install` registers it enabled (ns update leaves it off).
    """
    if enable and disabled:
        raise _die(NsError("NS-E204", "schedule install: --enable and --disabled cannot be used together"))
    if setup is not None:
        if enable or disabled:
            usage = "schedule install: --setup cannot be used with --enable or --disabled"
            raise _die(NsError("NS-E204", usage))
        _schedule_setup(time, setup, nightly, seen, was)
        return
    if not disabled:  # the owner's own choice of Automatic runs: the GPU kit never undoes it (kitnights)
        from datetime import datetime as _dt

        from ns_supervisor import kitnights

        kitnights.owner_chose(Paths.from_env(), _dt.now().astimezone(), "ns schedule install")
    _schedule_call("install", time, disabled, enable)


@schedule_app.command("remove")
def schedule_remove() -> None:
    """Unregister the daily task."""
    _schedule_call("remove")


@schedule_app.command("show")
def schedule_show() -> None:
    """Show the task state and next run."""
    _schedule_call("show")


@app.command("notify")
def cmd_notify(title: str, message: str) -> None:
    """Show a Windows toast; without a desktop (a scheduled run) leave a morning note for the dashboard."""
    notify.toast_or_note(title, message)


@models_app.command("get")
def models_get_cmd(
    what: Annotated[str, typer.Argument(help="voicedesign | story_llm | language")],
    everything: Annotated[
        bool, typer.Option("--all", help="voicedesign: the GGUF talker and the PyTorch engine's weights.")
    ] = False,
) -> None:
    """Download a model (pinned in manifest.json, resumable, SHA256-checked).

    voicedesign follows the voice engine in runtime.json: the GGUF talker for qwentts, the Hugging Face
    weights for the PyTorch (reference) engine. --all fetches both. language is this version's story model,
    for an install that an update left on the former one.
    """
    if what not in models_get.KINDS:
        raise _die(f"unknown model {what!r}; choose one of: {', '.join(models_get.KINDS)}", 2)
    paths = Paths.from_env()
    try:
        result = models_get.get_model(what, paths, control.app_path(paths), echo, everything=everything)
    except NsError as e:
        raise _die(e) from e
    echo(json.dumps(result))


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
