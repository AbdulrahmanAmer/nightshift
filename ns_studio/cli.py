"""`studio` command line (component C7). `print` is allowed here: this module is the CLI entry point."""

import importlib.util
import json
import random
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import ValidationError
from typer.core import TyperGroup

from ns_common import __version__
from ns_common.commandline import render
from ns_common.errors import NsError
from ns_common.keepawake import keep_awake
from ns_common.models import Channel, JobRunRequest, Voice
from ns_common.paths import Paths
from ns_common.spoken import share_said, was_said
from ns_studio import dashboard_cmd, jobs, notifications, ownership, removal, review, voice_setup
from ns_studio.calibrate import run as calibration
from ns_studio.channels import cadence, crud
from ns_studio.clipper import cli as clipper_cli
from ns_studio.context import CALIBRATION_FILE, JobContext
from ns_studio.daily import _paused_now as paused_now
from ns_studio.daily import nothing_due_message, run_daily, stops_the_rest
from ns_studio.diskroom import require_story_room
from ns_studio.errors import PAUSED, UNEXPECTED, StudioError, describe_unexpected, hint_of
from ns_studio.footage_keys import precheck
from ns_studio.gate import job_gate
from ns_studio.learn import importer, reweight, status
from ns_studio.media.transcribe import FakeTranscriber
from ns_studio.orchestrator import OWNER_SCRIPT_FORMATS, plan_job, run_job
from ns_studio.policy.regen import run_job_guarded
from ns_studio.series import cli as series_cli

# Sub-apps whose `--fake-services` is a plain on/off flag; their arguments must not be rewritten.
FLAG_STYLE_COMMANDS: frozenset[str] = frozenset({"series", "ask"})


def normalize_fake_flag(args: list[str]) -> list[str]:
    """Rewrite a bare `--fake-services` to `--fake-services=all` so it can also take `=list`.

    Arguments of `studio series ...` and `studio ask ...` are left alone (their flag takes no value).
    """
    first = next((a for a in args if not a.startswith("-")), None)
    if first in FLAG_STYLE_COMMANDS:
        return args
    return ["--fake-services=all" if a == "--fake-services" else a for a in args]


class StudioGroup(TyperGroup):
    """Top-level group that accepts `--fake-services` with or without a value."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        """Normalise the optional-value flag, then parse as usual."""
        return super().parse_args(ctx, normalize_fake_flag(list(args)))

    def resolve_command(self, ctx: Any, args: list[str]) -> Any:
        """Resolve as usual, and keep the subcommand's words for the install check (D-35, `_root`).

        `ns_supervisor` is imported inside the function: the studio reaches it lazily only (`acquirer.py`).
        """
        from ns_supervisor import homecheck

        name, command, rest = super().resolve_command(ctx, args)
        homecheck.remember(ctx, name, command, rest)
        return name, command, rest


def echo(message: object = "", **kw: Any) -> None:
    """`typer.echo` for every line this CLI prints, with the `ns ...` and `studio ...` a sentence names
    given as this install's owner types them (FN-3, `ns_common.commandline.render`). A JSON line is
    printed as it is: the program that reads it renders what it shows."""
    text = message if isinstance(message, str) else str(message)
    if text[:1] not in ("{", "[") and not text.startswith("setup: "):
        text = render(text)
    typer.echo(text, **kw)

app = typer.Typer(help="Nightshift Studio", no_args_is_help=False, cls=StudioGroup)
channel_app = typer.Typer(help="Manage channel profiles", no_args_is_help=True)
voice_app = typer.Typer(help="List, preview, design and clone voices", no_args_is_help=True)
app.add_typer(channel_app, name="channel")
app.add_typer(voice_app, name="voice")
app.add_typer(clipper_cli.app, name="clip")  # CR-C8-5
app.add_typer(series_cli.app, name="series")  # CR-C11-3


def _ask_unavailable(text: Annotated[str, typer.Argument(help="What to ask or tell Nightshift.")]) -> None:
    """Ask the Assistant (unavailable: the dashboard package or its dependencies are missing)."""
    echo(
        "The Assistant needs the dashboard package and its dependencies (fastapi), which are not "
        "installed here. Install the dashboard extra, then try again.",
        err=True,
    )
    raise typer.Exit(1)


def mount_ask(parent: typer.Typer) -> bool:
    """Add `studio ask` (CR-C9-7); without the dashboard or fastapi it explains what is missing.

    Returns True when the real Assistant command was mounted.
    """
    if importlib.util.find_spec("fastapi") is not None:
        try:
            from ns_dashboard.assistant.cli import register
        except ImportError:
            pass
        else:
            register(parent)
            return True
    parent.command("ask")(_ask_unavailable)
    return False


ASK_AVAILABLE = mount_ask(app)

FakeOpt = Annotated[
    str | None,
    typer.Option(
        "--fake-services",
        help="In-process fakes: bare flag fakes all, or =llm,tts,whisper,embed,clips. "
        "With llm, jobs draw length_bucket 50 and pacing standard (fixtures are written for this budget).",
    ),
]


@contextmanager
def guarded() -> Iterator[None]:
    """Turn `NsError` / `StudioError` into a one-line message and exit code 1."""
    try:
        yield
    except Exception as e:
        if type(e).__module__.split(".")[0] in ("click", "typer"):
            raise  # usage errors and Exit keep their own message and exit code
        say_error(e)
        raise typer.Exit(1) from e


def say_error(e: Exception) -> None:
    """Print an error and its hint. An uncoded bug or corrupt file gets a code and no traceback wall."""
    err = e if isinstance(e, NsError | StudioError) else StudioError(UNEXPECTED, describe_unexpected(e))
    hint = hint_of(err) if isinstance(err, NsError) else err.hint
    echo(f"error {err}", err=True)
    if hint:
        echo(f"hint: {hint}", err=True)


def fake_set(value: str | None) -> frozenset[str]:
    """Parse the `--fake-services` option value, mapping bad names to a usage error."""
    try:
        return jobs.parse_fake(value)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e


@app.callback(invoke_without_command=True)
def _root(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        echo(f"studio {__version__}")
        return
    from ns_supervisor import homecheck

    with guarded():     # D-35: no install named or found: NS-E123 before any command opens or writes a home
        homecheck.check_root(ctx)
        # version-mismatch-writes: NS-E128 for a command that writes (the one table, `homeguard.COMMANDS`)
        # when this window's NIGHTSHIFT_HOME names an install of another version; reading goes on
        homecheck.check_home(ctx, "studio")


# ---------------------------------------------------------------- run
@app.command("run")
def run_cmd(
    daily: Annotated[bool, typer.Option("--daily", help="Cadence-planned nightly run.")] = False,
    channel: Annotated[str | None, typer.Option("--channel", help="Channel slug (default: all).")] = None,
    count: Annotated[int, typer.Option("--count", min=1, help="Jobs to create per channel.")] = 1,
    fmt: Annotated[str | None, typer.Option("--format", help="master_first | shorts_only | ...")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the stage plan and exit.")] = False,
    resume: Annotated[str | None, typer.Option("--resume", help="Resume the job with this id.")] = None,
    policy: Annotated[
        bool | None, typer.Option("--policy/--no-policy", help="Policy gates (default: on when available).")
    ] = None,
    script: Annotated[
        Path | None,
        typer.Option("--script", help="Text file with a story to narrate as one video, as written."),
    ] = None,
    title: Annotated[str | None, typer.Option("--title", help="Working title for --script.")] = None,
    fake_services: FakeOpt = None,
) -> None:
    """Create and run jobs through the stage pipeline."""
    fake = fake_set(fake_services)
    if fmt is not None and fmt not in jobs.FORMATS:
        raise typer.BadParameter(f"--format must be one of {', '.join(jobs.FORMATS)}")
    script_text = _script_text(script, title, count, daily=daily, resume=resume, fmt=fmt, channel=channel)
    with guarded():
        if not dry_run:
            job_gate()      # D-48: before the voice, the job folder, job.json, the owner file and the ledger
        jobs.load_stage_modules()
        if dry_run and resume is None and not daily:
            enabled = jobs.prepare_plan(fmt or "shorts_only", policy)
            plan_fmt = fmt or "shorts_only"
            if script_text:
                plan_fmt = OWNER_SCRIPT_FORMATS[plan_fmt]
            names = [s.name for s in plan_job(plan_fmt, enabled)]
            echo("plan: " + " -> ".join(names))
            return
        env = jobs.open_env(fake)
        if not dry_run:
            _setup_voice(env)
        if daily:
            _daily(env, dry_run, policy)
            return
        if not dry_run:
            _close_dead_work(env)
        with keep_awake():  # the PC must not sleep under a run (`run_daily` holds its own)
            _run_jobs(
                env, fmt=fmt, channel=channel, count=count, dry_run=dry_run, resume=resume, policy=policy,
                script=script_text, title=title,
            )


def _close_dead_work(env: jobs.Env) -> None:
    """At the start of a run: close what a killed earlier run left open (D-31). Never stops the run."""
    try:
        recovered = ownership.recover(env.paths, env.db, log=env.log)
    except Exception as e:  # noqa: BLE001 - a courtesy, not a condition of the run
        env.log.warn("recover_failed", str(e))
        return
    for j in recovered.jobs:
        if not j.dashboard_owned:
            way = "Retry it in the Queue or with" if j.has_card else "continue it with"
            echo(f"job {j.job_id} was interrupted{_at(j.stage)}: {way} studio run --resume {j.job_id}")


def _at(stage: str | None) -> str:
    return f" at {stage}" if stage else ""


def interrupted_line(item: dict[str, Any]) -> str:
    """The console line for one `interrupted_jobs` entry of the nightly report: what became of the job."""
    job, at = item["job_id"], _at(item.get("stage"))
    fate = item.get("state") or ("resumed" if item.get("resumed") else "open")
    if fate == "resumed":
        return f"job {job} was interrupted{at} and has been resumed and finished"
    if fate == "waiting":
        return (
            f"job {job} was interrupted{at}: the GPU was busy, the next nightly run continues it "
            "(while Automatic runs are on in Settings)"
        )
    again = "it was continued and stopped again" if fate == "failed_again" else "it was not continued"
    if item.get("has_card", True):
        return f"job {job} was interrupted{at} ({again}): press Retry in the Queue"
    return f"job {job} was interrupted{at} ({again}): continue it with studio run --resume {job}"


def _script_text(
    script: Path | None, title: str | None, count: int, *, daily: bool, resume: str | None, fmt: str | None,
    channel: str | None,
) -> str | None:
    """The story of `--script <file>`, checked with `JobRunRequest` (the same rules as the dashboard).

    Usage errors (exit 2): a title without a script, a script with `--daily` or `--resume`, a count other
    than 1, a file that cannot be read, a text outside 200 to 30000 characters.
    """
    if script is None:
        if title is not None:
            raise typer.BadParameter("--title goes with --script")
        return None
    if daily or resume is not None:
        raise typer.BadParameter("--script cannot be combined with --daily or --resume")
    if fmt is not None and fmt not in OWNER_SCRIPT_FORMATS:
        raise typer.BadParameter("--script needs --format shorts_only or master_first")
    try:
        text = script.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise typer.BadParameter(f"cannot read {script}: {e}") from e
    try:
        req = JobRunRequest(
            channel=channel or "any", format=fmt, count=count, script=text, script_title=title
        )
    except ValidationError as e:
        raise typer.BadParameter(str(e.errors()[0]["msg"]).removeprefix("Value error, ")) from e
    return req.script


def _run_jobs(
    env: jobs.Env, *, fmt: str | None, channel: str | None, count: int, dry_run: bool, resume: str | None,
    policy: bool | None, script: str | None = None, title: str | None = None,
) -> None:
    """The `--resume` and plain branches of `studio run`."""
    if resume is not None:
        # reads the channel profile again (`get_channel`); the job's own policy unless a flag is given
        ctx = jobs.load_job(env, resume, policy=policy)
        if dry_run:
            echo("plan: " + " -> ".join(run_job(ctx, dry_run=True)))
            return
        if ctx.channel.status == "paused":  # as the Dashboard refuses Retry of a paused channel's job (P47)
            env.log.info("run_channel_paused", channel=ctx.channel.slug, job_id=ctx.job_id)
            who = f"{ctx.channel.display_name} ({ctx.channel.slug})"
            raise StudioError(PAUSED, f"{who}: job {ctx.job_id} was not continued")
        # only when it will still fetch stock footage (its `clips` not done): no key or every key refused
        precheck(env.services, env.paths, env.log, fmt=str(ctx.fmt), job_dir=ctx.job_dir)
        # a resumed job needs only what its unfinished stages still write; refused (NS-E104) before it starts
        require_story_room(env.paths, env.log, ctx.channel, ctx.fmt, fake=env.fake, resume_dir=ctx.job_dir)
        jobs.record_policy(ctx, policy)  # after the last refusal (the pause and the room checks above)
        with _say_how_to_continue(ctx):
            ran = run_job_guarded(ctx, resume=True)
        rows = env.db.query("select output_id from outputs where job_id=?", (ctx.job_id,))
        # the Queue card of an interrupted job is done now
        ownership.settle_resumed(env.db, ctx.job_id, [r["output_id"] for r in rows], by="hand")
        echo(f"job {ctx.job_id} resumed: {len(ran)} stages visited")
        return
    rng = random.Random()
    channels = jobs.resolve_channels(env, channel)
    if script is not None and len(channels) != 1:
        raise typer.BadParameter("--script makes one video: name the channel with --channel")
    failed = 0

    def go_on(e: Exception) -> None:
        """One job's error (T04): raised when it is the only job, or when it is about the PC and every other
        job would meet it too (the card, a damaged model or database); else said, and the others are made."""
        nonlocal failed
        if len(channels) * count == 1 or stops_the_rest(e):
            raise e
        failed += 1
        say_error(e)
        env.log.error("run_job_failed", str(e), code=getattr(e, "code", UNEXPECTED), channel=ch.slug)

    for ch in channels:
        job_fmt = fmt or ch.format
        job_policy = jobs.prepare_plan(job_fmt, policy)
        for n in range(count):
            # before EVERY job, as a pause typed in another window lands at any time (P47): the named
            # channel is refused with NS-E330, as the Dashboard refuses it; a run of every channel (a paused
            # one is not in its list) leaves out the one paused since and goes on with the others
            if paused_now(env, ch.slug):
                env.log.info("run_channel_paused", channel=ch.slug, made=n, left=count - n)
                if channel is not None:
                    made = f"{n} of {count} jobs were made" if n else "no job was made"
                    raise StudioError(PAUSED, f"{ch.display_name} ({ch.slug}): {made}")
                echo(f"channel {ch.slug} was paused: {count - n} job(s) not started")
                break
            try:
                # before any GPU work: `clips` would fail an hour in (no key, or every stored key refused)
                precheck(env.services, env.paths, env.log, fmt=job_fmt)
                # and before the job exists: a drive with less room than the job needs writes nothing (D-33)
                require_story_room(env.paths, env.log, ch, job_fmt, fake=env.fake)
                if script is not None:
                    ctx = jobs.make_script_job(env, ch, job_fmt, script, title, rng=rng, policy=job_policy)
                else:
                    ctx = jobs.make_job(env, ch, job_fmt, rng=rng, policy=job_policy)
                with _say_how_to_continue(ctx):
                    ran = run_job_guarded(ctx)
                echo(f"job {ctx.job_id} done: {len(ran)} stages ({ch.slug}, {ctx.fmt})")
            except (NsError, StudioError) as e:
                if e.code == PAUSED and channel is not None:
                    raise  # the channel this run was asked for: nothing is left to do
                go_on(e)
            except Exception as e:  # noqa: BLE001 - an uncoded bug ends this job, never the others
                go_on(e)
    if failed:
        echo(f"{failed} of {len(channels) * count} jobs failed (the errors are above)", err=True)
        raise typer.Exit(1)


@contextmanager
def _say_how_to_continue(ctx: JobContext) -> Iterator[None]:
    """A pause typed while the job runs stops it before its next stage (NS-E330, `ns_studio.pause`): say how
    to continue it, then let `guarded` print the error. Its finished stages are kept."""
    try:
        yield
    except NsError as e:
        if e.code == PAUSED:
            echo(
                f"job {ctx.job_id} stopped before its next stage because {ctx.channel.slug} was paused; after"
                f" studio resume {ctx.channel.slug}, continue it with: studio run --resume {ctx.job_id}",
                err=True,
            )
        raise


def _kit_nights(env: jobs.Env, now: datetime) -> Any:
    """The GPU kit's nights record at a night's start (`ns_supervisor.kitnights.night_start`): said in the
    log; an expired one pauses the kit's channel first. Whatever goes wrong, the night runs as if there were
    no record."""
    try:
        return importlib.import_module("ns_supervisor.kitnights").night_start(env.paths, now, env.log)
    except Exception as e:  # noqa: BLE001 - the owner's night never depends on the kit
        env.log.warn("gpu_kit_nights_unreadable", str(e))
        return None


def _kit_nights_over(env: jobs.Env, kit: Any, now: datetime) -> str | None:
    """A night that found the kit's nights over: put back what the kit switched on (`end_nights`). The
    sentence said when Automatic runs were switched off (they were the kit's), else None."""
    if kit is None or getattr(kit, "kind", None) != "expired":
        return None
    try:
        said = importlib.import_module("ns_supervisor.kitnights").end_nights(env.paths, kit, now, env.log)
    except Exception as e:  # noqa: BLE001
        env.log.warn("gpu_kit_nights_put_back_failed", str(e))
        said = None
    if said:
        echo(said)
    return said


def _daily(env: jobs.Env, dry_run: bool, policy: bool | None) -> None:
    """The `--daily` branch of `studio run`."""
    now = datetime.now(UTC)
    env = replace(env, policy=policy)  # the night's new jobs keep this choice; a resumed one keeps its own
    if dry_run:
        due = cadence.plan_daily(env.paths, env.db, now)
        if not due:
            echo("nothing due today")
        for dj in due:
            echo(f"{dj.channel.slug}: {dj.count} x {dj.fmt} ({dj.plan.describe()})")
        return
    kit = _kit_nights(env, now)  # the GPU kit's record (never raises; read again by the planner)
    if kit is not None and getattr(kit, "kind", None) == "expired":
        # the night after the kit's two: what the kit switched on is put back BEFORE the night. When the runs
        # were the kit's (off before it, nobody chose them since), they are off now and this night makes
        # nothing: the owner never asked for it. When they are the owner's, the night runs as usual.
        said = _kit_nights_over(env, kit, now)
        kit = None
        if said:
            return
    notifier = notifications.nightly_notifier(env.paths, env.log)
    try:
        report = run_daily(env, now=now, notifier=notifier)
    except (NsError, StudioError) as e:  # the night itself broke (not one job): say so before exiting
        notifications.send(env.paths, env.log, notifier, notifications.failure_message(e.code))
        raise
    finally:
        _kit_nights_over(env, kit, now)
    for item in report.get("interrupted_jobs", []):
        echo(interrupted_line(item))
    if not (report["channels"] or report["jobs"] or report["failures"]):
        echo(nothing_due_message(report))
    for c in report["channels"]:
        echo(f"{c['channel']}: {c['jobs']} job(s), {c['plan']}")
    for j in report["jobs"]:
        resumed = " (resumed)" if j.get("resumed") else ""
        echo(f"job {j['job_id']} done: {j['stages']} stages ({j['channel']}){resumed}")
    for f in report["failures"]:
        echo(f"job {f['job_id']} FAILED {f['code']}: {f['error']}")
    for r in report.get("no_room", []):
        echo(f"{r['channel']}: {r['jobs']} x {r['format']} NOT STARTED, no room: {r['message']}")
    left_for_time = notifications.time_note(report)  # NS-W211: what the night left inside the task's limit
    if left_for_time:
        echo(left_for_time)
    for bad_slug, problem in report.get("unreadable_profiles", []):
        echo(f"channel {bad_slug} NOT RUN, its profile cannot be read: {problem}")
    if report.get("backup"):
        echo(f"backup: {report['backup']}")
    else:  # db-integrity 4b.3: the copy failed its check or could not be written; the older copies stay
        echo(f"backup: not made tonight ({report.get('backup_failed')}); the older copies are kept")
    code = nightly_exit_code(report)
    if code:
        raise typer.Exit(code)


def nightly_exit_code(report: dict[str, Any]) -> int:
    """1 when a job failed, or when nothing was made and a lack of disk room is why (D-33), else 0.

    The scheduled task's last result is this code. A night that refused every job for room made nothing and
    must not read as a success; a night that made some videos and refused the rest exits 0 (the videos
    exist) and says the rest in the morning note, the Last night card and the console.
    """
    if report.get("failures"):
        return 1
    return 1 if report.get("no_room") and not report.get("jobs") else 0




# ---------------------------------------------------------------- channel
def _parse_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


@channel_app.command("add")
def channel_add(
    slug: Annotated[str | None, typer.Option("--slug")] = None,
    name: Annotated[str | None, typer.Option("--name", help="Display name.")] = None,
    niche: Annotated[str | None, typer.Option("--niche")] = None,
    keywords: Annotated[str, typer.Option("--keywords", help="Comma-separated seed keywords.")] = "",
    voice_notes: Annotated[str, typer.Option("--voice-notes")] = "",
    speaker: Annotated[str, typer.Option("--speaker", help="Preset TTS speaker.")] = "Ryan",
    fmt: Annotated[str, typer.Option("--format")] = "master_first",
    from_yaml: Annotated[Path | None, typer.Option("--from-yaml", help="Load the profile from YAML.")] = None,
) -> None:
    """Add a channel (pool minimums and cross-channel distinctness are enforced)."""
    with guarded():
        env = jobs.open_env(light=True)
        if from_yaml is not None:
            ch = crud.load_channel_yaml(from_yaml)
        else:
            if not (slug and name and niche):
                raise typer.BadParameter("--slug, --name and --niche are required without --from-yaml")
            try:
                ch = Channel.model_validate(
                    {
                        "slug": slug,
                        "display_name": name,
                        "niche": niche,
                        "seed_keywords": [k.strip() for k in keywords.split(",") if k.strip()],
                        "voice_notes": voice_notes,
                        "voice": Voice(speaker=speaker).model_dump(),
                        "format": fmt,
                    }
                )
            except ValueError as e:
                raise StudioError("NS-E320", str(e).replace("\n", " ")) from e
        f = crud.add_channel(env.paths, env.db, ch)
        for w in crud.pool_warnings(ch.pools):
            echo(f"warning: {w}")
        echo(f"channel {ch.slug} added: {f}")


@channel_app.command("list")
def channel_list() -> None:
    """List configured channels."""
    with guarded():
        env = jobs.open_env(light=True)
        chans = crud.all_channels(env.paths)
        broken = crud.broken_channels(env.paths)
        if not chans and not broken:
            echo("no channels configured")
            return
        for c in chans:
            pairs = len(c.pools.hooks) * len(c.pools.structures)
            echo(f"{c.slug}\t{c.status}\t{c.format}\tpairs={pairs}\t{c.display_name}")
        for slug, problem in broken:
            echo(f"{slug}\tUNREADABLE\t{problem}")


@channel_app.command("edit")
def channel_edit(
    slug: Annotated[str, typer.Argument()],
    sets: Annotated[
        list[str] | None, typer.Option("--set", help="key=value (JSON value); dotted keys like pools.hooks.")
    ] = None,
) -> None:
    """Change channel fields; the result is re-validated before it is saved."""
    with guarded():
        updates: dict[str, Any] = {}
        for item in sets or []:
            if "=" not in item:
                raise typer.BadParameter(f"--set expects key=value, got {item!r}")
            key, raw = item.split("=", 1)
            updates[key.strip()] = _parse_value(raw)
        if not updates:
            raise typer.BadParameter("give at least one --set key=value")
        env = jobs.open_env(light=True)
        crud.edit_channel(env.paths, env.db, slug, updates)
        echo(f"channel {slug} updated ({', '.join(updates)})")


@channel_app.command("validate")
def channel_validate(slug: Annotated[str | None, typer.Argument()] = None) -> None:
    """Check pool minimums and cross-channel distinctness for one or all channels."""
    with guarded():
        env = jobs.open_env(light=True)
        every = crud.all_channels(env.paths)
        targets = [crud.get_channel(env.paths, slug)] if slug else every
        failed = False
        for broken_slug, problem in crud.broken_channels(env.paths):
            if slug is None or slug == broken_slug:  # a profile that cannot be read is a failed check
                echo(f"{broken_slug}: PROBLEM {problem}")
                failed = True
        for ch in targets:
            problems, warnings = crud.validate_channel(ch, [c for c in every if c.slug != ch.slug])
            for p in problems:
                echo(f"{ch.slug}: PROBLEM {p}")
            for w in warnings:
                echo(f"{ch.slug}: warning {w}")
            if not problems:
                echo(f"{ch.slug}: ok")
            failed = failed or bool(problems)
        if failed:
            raise typer.Exit(1)


# ---------------------------------------------------------------- voice
@voice_app.command("list")
def voice_list(fake_services: FakeOpt = None) -> None:
    """List the voices known to the TTS service."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        owner = "studio:voice-list"
        env.services.acquirer.acquire("tts", owner)
        try:
            voices = env.services.tts.voices()
        finally:
            env.services.acquirer.release("tts", owner)
        for v in voices:
            echo(f"{v.get('name', '?')}\t{v.get('mode', '?')}")


@voice_app.command("preview")
def voice_preview(
    name: Annotated[str, typer.Argument()],
    text: Annotated[str, typer.Option("--text")] = "This is how your channel will sound at night.",
    out: Annotated[Path | None, typer.Option("--out")] = None,
    speed: Annotated[float, typer.Option("--speed", min=0.7, max=1.3)] = 1.0,
    fake_services: FakeOpt = None,
) -> None:
    """Synthesize a short sample with voice NAME and write it to a WAV file."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        target = out or (env.paths.data / "voice_preview.wav")
        target.parent.mkdir(parents=True, exist_ok=True)
        owner = "studio:voice-preview"
        env.services.acquirer.acquire("tts", owner)
        try:
            seconds = env.services.tts.speak(text, name, speed, target)
        finally:
            env.services.acquirer.release("tts", owner)
        echo(f"{target} ({seconds:.1f} s)")


@voice_app.command("heard")
def voice_heard(
    wavs: Annotated[list[Path], typer.Argument(help="Recordings to listen to.")],
    text: Annotated[str, typer.Option("--text", help="What they should say; none: print the words.")] = "",
    fake_services: FakeOpt = None,
) -> None:
    """Write down what recordings say (speech recognition); with --text, fail when they do not say it."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        if isinstance(env.services.transcriber, FakeTranscriber):
            if not text:
                raise NsError("NS-E411", "this install has only a fake speech recognition")
            echo("not checked: this install has only a fake speech recognition")
            return
        owner = "studio:voice-heard"
        env.services.acquirer.acquire("whisper", owner, timeout_s=600)
        try:
            heard = [" ".join(s.text for s in env.services.transcriber.segments(w, "en")) for w in wavs]
        finally:
            env.services.transcriber.unload()
            env.services.acquirer.release("whisper", owner)
        if not text:
            echo(json.dumps(heard))
            return
        got = " ".join(heard)
        said = was_said(text, got)
        echo(f"{'said' if said else 'NOT said'}: {share_said(text, got):.0%} of the words were heard: {got}")
        if not said:
            raise typer.Exit(1)


@voice_app.command("design")
def voice_design(
    name: Annotated[str, typer.Argument(help="Library name of the new voice.")],
    description: Annotated[str, typer.Option("--description", help="The voice in plain English.")],
    language: Annotated[str, typer.Option("--language")] = "English",
    fake_services: FakeOpt = None,
) -> None:
    """Design a voice from a description (needs the VoiceDesign model) and store it in the library."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        folder = voice_setup.design_voice(env, name, description, language=language)
        echo(f"voice {name} created: {folder}")


@voice_app.command("clone")
def voice_clone(
    name: Annotated[str, typer.Argument(help="Library name of the new voice.")],
    audio: Annotated[Path, typer.Option("--audio", help="A clean 3 to 30 s recording of one speaker.")],
    text: Annotated[str, typer.Option("--text", help="The words spoken in the recording.")],
    rights_confirmed: Annotated[
        bool, typer.Option("--rights-confirmed", help="I own or have the right to use this voice.")
    ] = False,
    language: Annotated[str, typer.Option("--language")] = "English",
    fake_services: FakeOpt = None,
) -> None:
    """Clone a voice from a recording and store it in the library."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        folder = voice_setup.clone_voice(
            env, name, audio, text, rights_confirmed=rights_confirmed, language=language
        )
        echo(f"voice {name} created: {folder}")


@voice_app.command("remove")
def voice_remove(
    name: Annotated[str, typer.Argument(help="Library name of a voice you made.")],
) -> None:
    """Remove a voice you made: moved to removed/voices with a record. Refused while a channel uses it."""
    with guarded():
        paths = Paths.from_env()
        out = removal.remove_voice(paths, name)
        echo(f"voice {out['id']} removed: {out['folder']}")


@voice_app.command("apply-pending")
def voice_apply_pending(fake_services: FakeOpt = None) -> None:
    """Create the voice chosen during setup (queued in config/pending_voice.json), if it is not there yet."""
    with guarded():
        job_gate()
        env = jobs.open_env(fake_set(fake_services))
        made = voice_setup.apply_pending_report(env)
        echo(made.said() if made else "no voice is waiting to be created")


def _setup_voice(env: jobs.Env) -> None:
    """Before a real run: create the voice setup queued. A failure is a warning here; the job that needs
    the voice then fails with its own message. The nightly comes this way with nobody at the console, so a
    changed name and a failure are also left as a morning note, in the same words (`apply_for_run`)."""
    if env.fake:
        return
    made, failed = voice_setup.apply_for_run(env)
    if failed is not None:
        echo(f"warning: {voice_setup.problem_said(failed)}", err=True)
    elif made is not None and made.renamed_from is None and made.name:
        echo(f"voice {made.name} created from your setup choice")
    elif made is not None:
        echo(made.said())


# ---------------------------------------------------------------- review, status, learn, pause
review_app = typer.Typer(help="Review queue: list, show, approve, reject", invoke_without_command=True)
app.add_typer(review_app, name="review")


@review_app.callback(invoke_without_command=True)
def review_list(
    ctx: typer.Context,
    channel: Annotated[str | None, typer.Option("--channel", help="Only this channel.")] = None,
) -> None:
    """List outputs waiting for review (with no sub-command)."""
    if ctx.invoked_subcommand is not None:
        return
    with guarded():
        env = jobs.open_env(light=True)
        rows = review.pending(env.db, channel)
        if not rows:
            echo("nothing pending")
        for r in rows:
            echo(f"{r['output_id']}\t{r['channel']}\t{r['kind']}\t{r['title']}")


@review_app.command("show")
def review_show(
    output_id: Annotated[str, typer.Argument()],
    play: Annotated[bool, typer.Option("--play", help="Open the video in the default player.")] = False,
) -> None:
    """Show story text, policy notes and disclosure advice of one output."""
    with guarded():
        env = jobs.open_env(light=True)
        for line in review.describe(env.paths, env.db, output_id):
            echo(line)
        if play and not review.open_in_player(Path(review.get_output(env.db, output_id)["path"])):
            echo("could not open a player for this file")


@review_app.command("approve")
def review_approve(
    output_id: Annotated[str, typer.Argument()],
    note: Annotated[str, typer.Option("--note")] = "",
) -> None:
    """Approve a pending output."""
    with guarded():
        env = jobs.open_env(light=True)
        review.approve(env.db, output_id, note)
        echo(f"approved {output_id}")


@review_app.command("reject")
def review_reject(
    output_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason", help="Why (shown in 'studio status').")] = "",
) -> None:
    """Reject an output and move its files to rejected/."""
    with guarded():
        env = jobs.open_env(light=True)
        dest = review.reject(env.paths, env.db, output_id, reason)
        echo(f"rejected {output_id}: {dest}")


remove_app = typer.Typer(help="Remove an idea, a story or a footage clip (moved to removed/ with a record)",
                         no_args_is_help=True)
app.add_typer(remove_app, name="remove")


@remove_app.command("idea")
def remove_idea_cmd(idea_id: Annotated[int, typer.Argument(help="The idea's number.")]) -> None:
    """Remove an idea from the idea bank."""
    with guarded():
        env = jobs.open_env(light=True)
        out = removal.remove_idea(env.paths, env.db, idea_id)
        echo(f"idea {idea_id} removed: {out['folder']}")


@remove_app.command("story")
def remove_story_cmd(job_id: Annotated[str, typer.Argument(help="The story's job id.")]) -> None:
    """Remove a story: its videos, rows, job folder and ledger lines. Refused while it is being made."""
    with guarded():
        env = jobs.open_env(light=True)
        out = removal.remove_story(env.paths, env.db, job_id)
        echo(f"story {job_id} removed ({out['videos']} videos): {out['folder']}")


@remove_app.command("footage")
def remove_footage_cmd(
    source: Annotated[str, typer.Argument(help="pexels, pixabay ...")],
    clip_id: Annotated[str, typer.Argument()],
) -> None:
    """Remove a cached stock clip (its file and rows)."""
    with guarded():
        env = jobs.open_env(light=True)
        out = removal.remove_footage(env.paths, env.db, source, clip_id)
        echo(f"footage {source} {clip_id} removed: {out['folder']}")


@app.command("mark-uploaded")
def mark_uploaded_cmd(
    job_id: Annotated[str, typer.Argument()],
    item: Annotated[str, typer.Argument(help="long or s<k>")],
    url: Annotated[str, typer.Argument()],
) -> None:
    """Record the public URL of an approved output so analytics rows can be matched."""
    with guarded():
        env = jobs.open_env(light=True)
        out = review.mark_uploaded(env.db, job_id, item, url)
        echo(f"{out} marked uploaded")


@app.command("pause")
def pause_cmd(
    slug: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason", help="The notice text.")] = "",
) -> None:
    """Pause a channel after a YouTube warning, strike or monetization notice."""
    with guarded():
        env = jobs.open_env(light=True)
        review.pause(env.paths, env.db, slug, reason)
        echo(f"channel {slug} paused; nightly runs skip it")


@app.command("resume")
def resume_cmd(
    slug: Annotated[str, typer.Argument()],
    yes: Annotated[bool, typer.Option("--yes", help="Skip the confirmation prompt.")] = False,
) -> None:
    """Resume a paused channel after reviewing its last 10 outputs."""
    with guarded():
        env = jobs.open_env(light=True)
        for r in review.last_outputs(env.db, slug):
            echo(f"{r['output_id']}\t{r['status']}\t{r['title']}\t{r['review_note'] or ''}")
        echo("Check these against spec sections 18.2-18.4; raise critic_bar or trim pools if needed.")
        if not yes and not typer.confirm(f"Resume {slug}?"):
            raise typer.Exit(1)
        review.resume(env.paths, env.db, slug)
        echo(f"channel {slug} resumed")


@app.command("status")
def status_cmd(
    channel: Annotated[str | None, typer.Option("--channel")] = None,
    milestone: Annotated[bool, typer.Option("--milestone", help="Week-8 go/no-go (spec 18.12).")] = False,
) -> None:
    """Per-channel status, performers, rejections, incidents, or the go/no-go verdict."""
    with guarded():
        made_new = jobs.db_is_new(Paths.from_env())
        env = jobs.open_env(light=True)
        if made_new:
            echo(jobs.NEW_DB_NOTE.format(db=env.paths.db_path))
        chans = [crud.get_channel(env.paths, channel)] if channel else crud.all_channels(env.paths)
        if not chans:
            echo("no channels configured")
        for ch in chans:
            if milestone:
                lines = status.format_milestone(status.milestone(env.db, ch.slug))
            else:
                plan = cadence.plan_channel(env.db, ch, datetime.now(UTC))
                lines = status.format_status(status.channel_status(env.db, env.paths, ch), plan.describe())
                lines += ownership.status_lines(env.paths, env.db, ch.slug)
            for line in lines:
                echo(line)


@app.command("dashboard")
def dashboard_command(
    port: Annotated[
        int,
        typer.Option(
            "--port",
            min=1,
            max=65535,
            help="Address to probe and print. The dashboard itself always runs on port 8100 "
            "(the DASHBOARD_PORT constant), so change this only for a forwarded port.",
        ),
    ] = dashboard_cmd.DEFAULT_PORT,
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the dashboard in the default browser.")
    ] = False,
) -> None:
    """Start the engine if needed, make sure the dashboard is ready, and print its address."""
    with guarded():
        url = dashboard_cmd.ensure_dashboard(port)
        echo(url)
        if open_browser and not dashboard_cmd.open_in_browser(url):
            echo(f"Could not start a browser here. Open that address ({url}) in one yourself.")


@app.command("learn")
def learn_cmd(
    import_csv: Annotated[Path, typer.Option("--import", help="YouTube Studio CSV export.")],
    date: Annotated[str | None, typer.Option("--date", help="Export date YYYY-MM-DD.")] = None,
    column_map: Annotated[
        list[str] | None, typer.Option("--map", help="field=CSV column, e.g. viewed_pct=Stayed")
    ] = None,
) -> None:
    """Import analytics, match rows to outputs and reweight the variation pools."""
    with guarded():
        env = jobs.open_env(light=True)
        overrides: dict[str, str] = {}
        for item in column_map or []:
            if "=" not in item:
                raise typer.BadParameter(f"--map expects field=column, got {item!r}")
            k, v = item.split("=", 1)
            overrides[k.strip()] = v.strip()
        day = date or datetime.now(UTC).date().isoformat()
        rows = importer.read_csv(import_csv, overrides or None)
        result = importer.import_rows(env.db, rows, day)
        echo(f"matched {len(result.matched)} of {len(rows)} rows")
        for r in result.unmatched:
            echo(f"unmatched: {r.title or r.video_id or r.url}")
        for slug in sorted(set(result.matched.values())):
            ch = crud.get_channel(env.paths, slug)
            changes = reweight.reweight(env.db, ch)
            reweight.save_snapshot(env.paths, slug, changes)
            echo(f"{slug}: {sum(len(c) for c in changes.values())} pool weights changed")


# ---------------------------------------------------------------- calibrate
def _calibration_job(env: jobs.Env, ch: Channel, rng: random.Random) -> JobContext:
    """A throw-away job context for one calibration story (its combo is not written to the ledger).

    Without the policy gates, as before: calibration measures the critic, not the unsafe-topic check."""
    ctx = jobs.make_job(env, ch, "shorts_only", rng=rng, record=False, policy=False)
    ctx.write_json(CALIBRATION_FILE, {"calibration": True})  # the ideas stage leaves the owner's bank alone
    return ctx


@app.command("calibrate")
def calibrate_cmd(
    channel: Annotated[str, typer.Option("--channel", help="Channel slug.")],
    n: Annotated[int, typer.Option("--n", min=1, help="Stories to generate.")] = 20,
    score_csv: Annotated[Path | None, typer.Option("--score", help="Filled-in scores.csv.")] = None,
    fake_services: FakeOpt = None,
) -> None:
    """Generate stories for human scoring, or (with --score) correlate scores and set critic_bar."""
    with guarded():
        light = score_csv is not None
        if not light:
            job_gate()      # (generating stories runs the language model: D-48)
        env = jobs.open_env(light=True) if light else jobs.open_env(fake_set(fake_services))
        if score_csv is not None:
            rep = calibration.score(env.paths, env.db, channel, score_csv)
            echo(f"scored stories: {rep.rows}")
            for item, rho in rep.per_item_spearman.items():
                echo(f"spearman {item}: {rho:+.3f}")
            echo(f"spearman overall: {rep.overall_spearman:+.3f}")
            echo(f"critic mean bias: {rep.mean_bias:+.2f}")
            echo(
                f"recommended critic_bar: {rep.recommended_bar:.1f} "
                f"(good pass {rep.good_pass_rate:.0%}, bad pass {rep.bad_pass_rate:.0%}, "
                f"{'meets' if rep.satisfied else 'does NOT meet'} the 80/20 target)"
            )
            echo(f"refusal rate: {rep.refusal_rate:.1%}")
            failed_line = calibration.failure_summary(rep.failed, rep.failed_codes)
            if failed_line:
                echo(failed_line)
            if rep.two_model_recommended:
                if env.runtime.llama.story_model_path:
                    echo("refusal rate is above 2 %: switch to two-model mode (spec decision D3)")
                else:
                    echo(
                        "refusal rate is above 2 %, but no story model is configured "
                        "(llama.story_model_path is empty): two-model mode is not available on this install"
                    )
            return
        jobs.load_stage_modules()
        ch = crud.get_channel(env.paths, channel)
        rng = random.Random()
        owner = "studio:calibrate"
        acq = env.services.acquirer
        acq.acquire("llama", owner)
        try:
            acq.acquire("embed", owner)  # ideas embeds its premises; with embed stopped every story "refused"
            try:
                stories = calibration.generate(
                    lambda _i: _calibration_job(env, ch, rng), n, cleanup=calibration.discard_job
                )
            finally:
                acq.release("embed", owner)
        finally:
            acq.release("llama", owner)
        out = calibration.write_generation(env.paths, env.db, channel, stories)
        echo(f"wrote {len(stories)} stories to {out}")
        echo(f"fill in {out / 'scores.csv'}, then: studio calibrate --channel {channel} --score FILE")
        for line in calibration.generation_report(stories):
            echo(line)


def main() -> None:
    """Console-script entry point."""
    app()


if __name__ == "__main__":
    main()
