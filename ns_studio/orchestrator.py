"""Sequential, tenant-grouped job runner (component C7)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from itertools import groupby
from pathlib import Path

from ns_common.atomic import read_text_retry
from ns_common.errors import NsError
from ns_studio.acquirer import WAIT_CAP_S
from ns_studio.context import JobContext, owner_script_of
from ns_studio.media.job_formats import prepare_job_formats
from ns_studio.nightclock import job_line
from ns_studio.pause import require_not_paused
from ns_studio.retry import Tries
from ns_studio.stages import REGISTRY, Stage, StageState, Tenant, inputs_hash, needs_embed, run_stage
from ns_studio.text.story_profile import note_job

# Canonical stage order per format. Stage modules only `register()` their stages; the order lives here so
# it never depends on import order. Names not registered yet are reported by `plan_job` (NS-E306).
SHORTS_ONLY_STAGES: tuple[str, ...] = (
    "ideas",
    "plan",
    "draft",
    "critic_revise",
    "split",
    "hooks",
    "seo",
    "visual_plan",
    "voice",
    "captions",
    "clips",
    "render",
    "qc",
    "outbox",
)
MASTER_FIRST_STAGES: tuple[str, ...] = (
    "ideas",
    "long_plan",
    "chapters_draft",
    "chapters_critic",
    "continuity",
    "seo_long",
    "shorts_select",
    "visual_plan_long",
    "seo_shorts",
    "voice",
    "duration_check",
    "captions",
    "shorts_timing",
    "clips",
    "render_master",
    "thumbnails",
    "shorts_derive",
    "qc",
    "outbox",
)
# Series parts (C11, CR-C11-3): `script_import` replaces ideas..continuity and shorts_select; chosen
# by `run_job` when a master_first job directory holds `script_source.json`.
MASTER_FROM_SCRIPT_STAGES: tuple[str, ...] = (
    "script_import",
    "visual_plan_long",
    "seo_long",
    "seo_shorts",
    "voice",
    "duration_check",
    "captions",
    "shorts_timing",
    "clips",
    "render_master",
    "thumbnails",
    "shorts_derive",
    "qc",
    "outbox",
)
# A story the owner wrote (JobRunRequest.script) is narrated as written: the import stage replaces everything
# that writes or rewrites the story. A Short has no `split` and `hooks` (the import writes its one part and
# the first sentence is its hook); a long video keeps `shorts_select`, which cuts Shorts from the chapters.
# Chosen by `plan_format` when the job folder holds the owner's `script_source.json`.
SHORTS_FROM_OWNER_SCRIPT_STAGES: tuple[str, ...] = (
    "script_import_short",
    "seo",
    "visual_plan",
    "voice",
    "captions",
    "clips",
    "render",
    "qc",
    "outbox",
)
MASTER_FROM_OWNER_SCRIPT_STAGES: tuple[str, ...] = (
    "script_import_long",
    "seo_long",
    "shorts_select",
    "visual_plan_long",
    "seo_shorts",
    "voice",
    "duration_check",
    "captions",
    "shorts_timing",
    "clips",
    "render_master",
    "thumbnails",
    "shorts_derive",
    "qc",
    "outbox",
)
FORMAT_STAGES: dict[str, list[str]] = {
    "shorts_only": list(SHORTS_ONLY_STAGES),
    "master_first": list(MASTER_FIRST_STAGES),
    "master_from_script": list(MASTER_FROM_SCRIPT_STAGES),
    "shorts_from_owner_script": list(SHORTS_FROM_OWNER_SCRIPT_STAGES),
    "master_from_owner_script": list(MASTER_FROM_OWNER_SCRIPT_STAGES),
    "series_compilation": [],
    "clip": [],
}


def without_stages(fmt: str) -> bool:
    """A format of the table nothing can be made in yet (`series_compilation`): no channel may take it and no
    job of it is begun (NS-E306)."""
    return fmt in FORMAT_STAGES and not FORMAT_STAGES[fmt]


# The table above is the bare one: the per-Short combo stage (COMBO_FORMATS), the two policy gates
# (GATED_FORMATS) and the Clipper's stages are put in by the modules that own them. A process that runs jobs
# does that when the stage modules load (`jobs.load_stage_modules`); a process that only READS a job's
# progress (`studio status`, the dashboard's recovery and status, the nightly's note) loads no stage
# module, so `plan_names`, the one reader, completes an entry that is still bare before it answers
# (`complete_plan`).
# A job never writes the table: a job whose policy is off leaves the gates out of its own copy (`plan_names`).
POLICY_STAGES: tuple[str, ...] = ("policy_text", "policy_final")  # `policy/gate.py` TEXT_STAGE, FINAL_STAGE
COMBO_FORMATS: tuple[str, ...] = ("master_first", "master_from_script", "master_from_owner_script")
GATED_FORMATS: tuple[str, ...] = (
    "shorts_only",
    "master_first",
    "master_from_script",
    "shorts_from_owner_script",
    "master_from_owner_script",
)
# The plan a job of this format runs when the owner's own script is its story (`plan_format`).
OWNER_SCRIPT_FORMATS: dict[str, str] = {
    "master_first": "master_from_owner_script",
    "shorts_only": "shorts_from_owner_script",
}


# What the table held when this module was written into memory. An entry that still equals it has not been
# completed in this process; any other value was put there by an installer or by a caller and is left alone.
_BARE_PLANS: dict[str, tuple[str, ...]] = {key: tuple(names) for key, names in FORMAT_STAGES.items()}


def complete_plan(key: str) -> None:
    """Complete the table entry `key` when it is still the bare plan of this module; else do nothing.

    Every reader of a plan comes through `plan_names`, which calls this first, so no process and no caller has
    to remember a set-up call before it names a job's stage. The Short combos go in before the gates (the text
    gate of a master-first plan sits after `short_combos`); a clip plan comes from the Clipper, which is
    imported for it. A Clipper that cannot be imported leaves the clip plan empty: such a process could not
    run a clip either, and a reader then names no stage instead of a wrong one.
    """
    current = FORMAT_STAGES.get(key)
    if current is None or tuple(current) != _BARE_PLANS.get(key):
        return
    if key == "clip":
        try:
            from ns_studio.clipper import stages_clip
        except ImportError:
            return
        stages_clip.register_clip_stages()
        return
    if key in COMBO_FORMATS:
        from ns_studio.variation.stages import install_short_combos

        install_short_combos(key)
    if key in GATED_FORMATS:
        from ns_studio.policy import gate  # imported here: gate imports this module

        gate.install_gates(key)


def _tenant_of(stage: Stage) -> Tenant:
    """GPU tenant of `stage` (grouping key)."""
    return stage.tenant


def plan_format(fmt: str, job_dir: Path) -> str:
    """The `FORMAT_STAGES` key a job runs: its format, or the script variant when it has a source script.

    A job folder that holds `script_source.json` skips the stages that write the story: a series part runs
    `master_from_script`, a story the owner wrote (`owner_script_of`) the plan for its format.
    """
    if owner_script_of(job_dir):
        return OWNER_SCRIPT_FORMATS.get(fmt, fmt)
    if fmt == "master_first" and (job_dir / "script_source.json").exists():
        return "master_from_script"
    return fmt


def policy_of(job: object) -> bool:
    """The policy choice a job recorded (`job.json` `policy`), else whether the gates can run now.

    A job folder from before the key (0.1.14), or one whose value is not a bool, reads as "no choice
    recorded": the gates run when they are available (`gate.available`), which is what `studio run` did then.
    """
    value = job.get("policy") if isinstance(job, dict) else None
    if isinstance(value, bool):
        return value
    from ns_studio.policy import gate  # imported here: gate imports this module

    return gate.available()


def job_policy(job_dir: Path) -> bool:
    """`policy_of` the `job.json` in `job_dir`; a missing or unreadable file counts as no choice recorded."""
    try:
        data = json.loads(read_text_retry(job_dir / "job.json"))
    except (OSError, ValueError):
        data = None
    return policy_of(data)


def plan_names(key: str, policy: bool) -> list[str]:
    """The stage names of plan `key` for a job whose policy is `policy`: a new list, the table is not touched.

    With the policy off the gate stages (`POLICY_STAGES`) are left out; nothing else changes. The entry is
    completed first when this process has not done so (`complete_plan`), so the answer is the same in a
    process that runs jobs and in one that only reads their progress.
    """
    complete_plan(key)
    return [n for n in FORMAT_STAGES.get(key) or () if policy or n not in POLICY_STAGES]


def stage_names(fmt: str, job_dir: Path, policy: bool | None = None) -> list[str]:
    """The stage names the job in `job_dir` runs: one plan for the orchestrator, progress and idea check.

    `policy` is the job's choice (`JobContext.policy`); None reads it from the job's `job.json`
    (`job_policy`), for a reader that has no context (the owner records of `ownership`).
    """
    return plan_names(plan_format(fmt, job_dir), job_policy(job_dir) if policy is None else policy)


def plan_job(fmt: str, policy: bool = True) -> list[Stage]:
    """Resolve the ordered stages of plan `fmt` (`plan_names`); NS-E306 for unknown or unimplemented formats.

    `policy=False` leaves the gates out; the default is the plan as the table holds it.
    """
    names = plan_names(fmt, policy)
    if not names:
        raise NsError("NS-E306", f"format {fmt!r} has no stages registered")
    missing = [n for n in names if n not in REGISTRY]
    if missing:
        raise NsError("NS-E306", f"stages not registered: {missing}")
    return [REGISTRY[n] for n in names]


@contextmanager
def embed_lease(ctx: JobContext, stage: Stage, owner: str) -> Iterator[None]:
    """Hold the `embed` service while `stage` runs when the stage embeds text (gap 4).

    `embed` is a CPU service outside the GPU lock: the supervisor starts it on acquire and unloads it after
    10 idle minutes, so nothing has to start it by hand. Without a lease idea dedupe and the text policy
    check called :8081 while nobody had started it.
    """
    if not needs_embed(stage):
        yield
        return
    ctx.services.acquirer.acquire("embed", owner)
    try:
        yield
    finally:
        ctx.services.acquirer.release("embed", owner)


#: Formats a pause does not stop: a Clipper job cuts the owner's own video, accepted for a paused channel.
UNPAUSED_FORMATS = frozenset({"clip"})


def run_job(ctx: JobContext, *, resume: bool = True, dry_run: bool = False) -> list[str]:
    """Run every stage of `ctx.fmt` in order and return the names that were visited.

    Consecutive stages with the same GPU tenant share one acquisition; `dry_run` only lists the plan. The
    gates run only when the job's policy is on (`ctx.policy`).
    """
    stages = plan_job(plan_format(ctx.fmt, ctx.job_dir), ctx.policy)
    if dry_run:
        return [s.name for s in stages]
    note_job(ctx)  # a job that runs with the engine-test switch on stays marked as a test video for good
    prepare_job_formats(ctx)  # which format each video is drawn from, chosen once, before the first stage
    if StageState.load(ctx.job_dir).damaged:
        ctx.log.warn("stage_state_damaged", "stage_state.json is not whole: every stage runs again",
                     job_id=ctx.job_id)
    owner = f"studio:{ctx.job_id}"
    ran: list[str] = []

    def not_paused(stage: str) -> None:  # P47: no stage of a paused channel's story job starts, on any route
        if ctx.fmt not in UNPAUSED_FORMATS:
            ch = ctx.channel
            require_not_paused(ctx.paths, ctx.log, ch.slug, ch.display_name, ctx.job_id, stage)

    with _job_timed(ctx):  # the job's `job_end` ledger line, whatever ends it
        for tenant, group in groupby(stages, key=_tenant_of):
            group_list = list(group)
            held = False

            def let_go(service: Tenant = tenant) -> None:
                if service == "whisper":  # free the weights before the lock goes to the next tenant
                    ctx.services.transcriber.unload()
                ctx.services.acquirer.release(service, owner)  # type: ignore[arg-type]

            try:
                for i, st in enumerate(group_list):
                    # A stage a resume skips needs no service (card footage-robust F4, C3: a redo from `clips`
                    # loaded the story model for 21 s and started the voice service for nothing). The tenant
                    # is acquired before the first stage of the group that will really run, and only then.
                    runs = not will_skip(ctx, st, force=not resume)
                    tries = Tries(ctx, st.name)
                    while True:
                        try:
                            if tenant is not None and runs and not held:
                                # Before the graphics card is asked for: a job paused between two groups must
                                # not make the engine swap tenants and load a model it will not use (the check
                                # before every stage, below, stays: the wait for the card can take hours, and
                                # a pause may come).
                                not_paused(st.name)
                                rest = [s.name for s in group_list[i:]]
                                wait = _wait_cap(ctx, [s.name for s in stages], rest, tenant)
                                with _timed(ctx, tenant, st.name, wait):
                                    alias = "story" if tenant == "llama" else None
                                    ctx.services.acquirer.acquire(tenant, owner, model_alias=alias, **wait)  # type: ignore[arg-type]
                                held = True
                            if needs_embed(st) and runs:
                                not_paused(st.name)  # likewise before the embed service is started for it
                            with embed_lease(ctx, st, owner) if runs else nullcontext():
                                # The check no route gets past: immediately before EVERY stage, after any wait
                                # for the GPU or the embed lease (up to hours); a pause waits for the stage
                                # under way only. Raising here releases the tenant in the `finally` below, so
                                # a held job keeps no lease. (The night's time check is inside `run_stage`,
                                # once it knows the stage runs.)
                                not_paused(st.name)
                                run_stage(ctx, st, force=not resume)
                            break
                        except NsError as e:
                            # A passing cause (the network, an engine that restarts): the same stage is tried
                            # again after a pause and goes on from what it saved. The card is free meanwhile,
                            # and asking for it again is what starts a model that died.
                            if held and tries.worth(e):
                                let_go()
                                held = False
                            if not tries.again(e):
                                raise
                    ran.append(st.name)
            finally:
                if held:
                    let_go()
    return ran


def will_skip(ctx: JobContext, stage: Stage, *, force: bool = False) -> bool:
    """True when `run_stage` would skip `stage` now: not forced, its outputs exist and it finished earlier
    with the same inputs hash. These are the three conditions `stages.run_stage` tests: a change to one must
    be made to both."""
    if force or not all(ctx.file(o).exists() for o in stage.outputs):
        return False
    return StageState.load(ctx.job_dir).is_done(stage.name, inputs_hash(ctx, stage))


@contextmanager
def _job_timed(ctx: JobContext) -> Iterator[None]:
    """The `job_end` ledger line of one run of the job: its seconds and how it ended (`done` or the code)."""
    t0, outcome = ctx.clock.monotonic(), "done"
    try:
        yield
    except BaseException as e:
        outcome = str(getattr(e, "code", None) or type(e).__name__)
        raise
    finally:
        job_line(ctx, "job_end", plan=plan_format(ctx.fmt, ctx.job_dir), fmt=str(ctx.fmt),
                 seconds=round(ctx.clock.monotonic() - t0, 3), outcome=outcome)


def _wait_cap(ctx: JobContext, names: list[str], group: list[str], tenant: str) -> dict[str, int]:
    """The `timeout_s` of the wait for the graphics card before the stages `group` ({} outside the nightly).
    In the nightly the night's one time decision answers (`Night.before_wait`, S7, `nightfit` rule 6 with the
    model load): BEGIN with at most the time left after the rest of the job (or, when the rest does not fit,
    after its next stage), or `OutOfTime` (STOP or CANNOT_FIT) before any wait is begun, which
    `daily._attempt` acts on. A group a resume skips (all its stages done) is never refused and never waits
    long."""
    if ctx.deadline is None:
        return {}
    done = {n for n, e in StageState.load(ctx.job_dir).entries.items() if e.get("status") == "done"}
    rest = [n for n in names[names.index(group[0]):] if n not in done]
    if not [n for n in group if n not in done]:
        return {} if ctx.deadline.limit_s is None else {"timeout_s": 1}
    timeout = ctx.deadline.before_wait(ctx, rest, tenant, WAIT_CAP_S)
    return {} if timeout is None else {"timeout_s": timeout}


@contextmanager
def _timed(ctx: JobContext, tenant: str, first: str, wait: dict[str, int]) -> Iterator[None]:
    """The `acquire` ledger line of the wait for `tenant`: its seconds, the wait and the load when the
    acquirer tells them apart (`last_timing`), the `timeout_s` it was given and how it ended."""
    t0, outcome = ctx.clock.monotonic(), "done"
    try:
        yield
    except BaseException as e:
        outcome = str(getattr(e, "code", None) or type(e).__name__)
        raise
    finally:
        timing = getattr(ctx.services.acquirer, "last_timing", None)
        wait_s, load_s = timing if isinstance(timing, tuple) and len(timing) == 2 else (None, None)
        job_line(ctx, "acquire", service=tenant, stage=first, seconds=round(ctx.clock.monotonic() - t0, 3),
                 wait_s=wait_s, load_s=load_s, timeout_s=wait.get("timeout_s"), outcome=outcome)
