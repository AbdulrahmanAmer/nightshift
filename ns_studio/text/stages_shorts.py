"""Shorts-only text stages: ideas to visual plan (component C5; spec 7.3, 16.2, 16.3, 9.2)."""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ns_common.devmode import is_dev
from ns_common.embed_client import cosine, embed_window, from_blob, to_blob
from ns_common.errors import NsError
from ns_common.models import Idea, Part, Seo, VisualBeat
from ns_common.pacing import PAUSE_PER_WORD_S, SHORT_QC_MARGIN
from ns_common.textstats import est_seconds, fk_grade, split_sentences, word_count
from ns_studio.context import JobContext
from ns_studio.policy.meta import policy_list
from ns_studio.stages import Tenant, register
from ns_studio.text.budget import (
    CLOSING_MAX_WORDS,
    HOOK_MAX_WORDS,
    SHORT_MIN_CLOSING_WORDS,
    SHORT_MIN_HOOK_WORDS,
    Budget,
    MasterBudget,
    master_as_budget,
    master_budget,
    short_budget,
)
from ns_studio.text.idea_redraw import next_unused_idea
from ns_studio.text.prompts import RUBRIC_KEYS, call_json, call_text, parse_model
from ns_studio.text.seo import finalize_seo
from ns_studio.text.story_profile import NORMAL, profile_of
from ns_studio.text.validators import (
    STYLE_RULES,
    Violation,
    check_banned,
    load_banned,
    must_fix,
    raise_if,
    validate_story,
)
from ns_studio.text.working_story import DEFAULT_SCENES, WorkingStory, fit_length
from ns_studio.voice_wpm import job_wpm

__all__ = [
    "draw_banked_idea",
    "finalize_seo",
    "ideas_budget",
    "job_master_budget",
    "now_iso",
    "repair_length",
    "window_vars",
]

IDEA_SIMILARITY_LIMIT = 0.85
SHORT_CLOSING_WORDS = 10  # the budget reserves this many words for the closing line (see `fit_closing`)
CLOSINGS_FILE = "closings.json"
DEFAULT_SHORT_CLOSINGS = (
    "Follow for the next story.",
    "More stories like this are on the channel.",
    "If this stayed with you, the channel has more.",
)
NO_CHAPTER_POTENTIAL = {"", "n/a", "na", "none", "-"}


def job_master_budget(ctx: JobContext) -> MasterBudget:
    """Master budget of this job; the target minutes are drawn from `long_minutes` seeded by the job id."""
    return master_budget(
        ctx.channel.long_minutes,
        ctx.combo.pacing,
        rng=random.Random(ctx.job_id),
        wpm=job_wpm(ctx),
        profile=profile_of(ctx),
    )


def ideas_budget(ctx: JobContext) -> Budget:
    """Word budget of the story: the master (master-first) or one part of `combo.length_bucket` (50 s)."""
    if ctx.fmt == "master_first":
        return master_as_budget(job_master_budget(ctx))
    return short_budget(
        ctx.combo.length_bucket or 50,
        ctx.combo.pacing,
        parts=1,
        hook_words=HOOK_MAX_WORDS,
        closing_words=SHORT_CLOSING_WORDS,
        min_hook_words=SHORT_MIN_HOOK_WORDS,
        min_closing_words=SHORT_MIN_CLOSING_WORDS,
        wpm=job_wpm(ctx),
        profile=profile_of(ctx),
    )


# Where the rest of the form starts when the model wrote all of it into the premise: a sentence that begins
# "The twist is", or the name of another field with a colon.
_FORM = re.compile(
    r"(?<=[.!?])\s+The twist is\b|\s(?:Twist|Setting|Protagonist|Why chapters|Keywords)\s*:", re.IGNORECASE
)


def premise_only(text: str) -> str:
    """The premise without the other fields of the form. They have places of their own in the idea; left in,
    the writer gives the twist away, and the next draw copies the form from the list of earlier premises."""
    at = _FORM.search(text)
    return (text[: at.start()].strip() or text) if at else text


def has_chapter_potential(idea: dict[str, Any]) -> bool:
    """True when the idea says how it stretches to chapters (its `why_chapters` is not empty or "n/a")."""
    return str(idea.get("why_chapters") or "").strip().lower().rstrip(".") not in NO_CHAPTER_POTENTIAL


def pick_idea(ctx: JobContext, survivors: list[tuple[dict[str, Any], Any]]) -> tuple[dict[str, Any], Any]:
    """The survivor the job continues with (spec 7.1 M1).

    A master-first job drops the survivors without chapter potential, then lets a judge call choose among
    the rest (no call for a single one). When none has potential the survivors stay as they were and a
    warning says so: a story with no stretch is a weaker master, not a reason to lose the night's job.
    A Shorts job takes the first survivor.
    """
    if ctx.fmt != "master_first":
        return survivors[0]
    staying = [s for s in survivors if has_chapter_potential(s[0])]
    if not staying:
        ctx.log.warn(
            "idea_no_chapter_potential",
            "no idea says how it stretches to chapters",
            job_id=ctx.job_id,
            ideas=len(survivors),
        )
        staying = survivors
    if len(staying) == 1:
        return staying[0]
    options = [
        f"{i['premise']} Twist: {i['twist']} Stretches to chapters: {i.get('why_chapters') or 'n/a'}"
        for i, _v in staying
    ]
    j = call_json(
        ctx,
        "judge",
        purpose="Pick the idea that can be told as five to seven escalating chapters of a long video "
        "and still keeps its twist.",
        constraints="The idea must carry a long story without padding. No overpromising.",
        options=options,
    )
    return staying[max(0, min(int(j["index"]), len(staying) - 1))]


def told_ideas(ctx: JobContext) -> list[list[float]]:
    """The embeddings a new idea must not repeat: the channel's last 50 ideas that became a video the owner
    kept, belong to this job, or wait in the idea bank. An idea whose job ended early was never told."""
    rows = ctx.db.query(
        "select i.embedding from ideas i where i.channel=? and i.embedding is not null and "
        "(i.job_id is null or i.job_id=? or exists "
        "(select 1 from outputs o where o.job_id=i.job_id and o.status != 'rejected')) "
        "order by i.idea_id desc limit 50",
        (ctx.channel.slug, ctx.job_id),
    )
    return [from_blob(r["embedding"]) for r in rows]


def now_iso() -> str:
    """Current UTC time as an ISO-8601 string (for DB rows)."""
    return datetime.now(UTC).isoformat()


def critic_numbers(critique: dict[str, Any], *, leave_out: tuple[str, ...] = ()) -> tuple[float, float]:
    """Average and minimum of the seven rubric scores of a critic answer; `leave_out` names scores that do not
    belong to the text (a middle chapter has no hook to judge)."""
    try:
        scores = [float(critique["scores"][k]) for k in RUBRIC_KEYS if k not in leave_out]
    except (KeyError, TypeError, ValueError) as e:
        raise NsError("NS-E302", f"critic answer lacks rubric scores: {e}") from e
    return sum(scores) / len(scores), min(scores)


@dataclass(frozen=True)
class Scored:
    """One version of a text with what the critic said about it."""

    text: str
    critique: dict[str, Any]
    avg: float
    low: float

    def passes(self, bar: float) -> bool:
        return self.avg >= bar and self.low >= 6

    def better_than(self, other: Scored | None) -> bool:
        return other is None or (self.avg, self.low) > (other.avg, other.low)


def story_brief(ctx: JobContext) -> dict[str, Any]:
    """What a rewrite must not lose: the premise, the twist, the beats and the ending (`revise.md`); a part
    that cannot be read is left out."""
    def read(name: str) -> dict[str, Any]:
        try:
            data = ctx.read_json(name)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    idea, plan = read("idea.json"), read("plan.json")
    return {
        "premise": str(idea.get("premise") or "").strip(),
        "twist": str(idea.get("twist") or "").strip(),
        "beats": _plan_beats(ctx),
        "ending": str(plan.get("ending_line_idea") or "").strip(),
    }


# --- length repair inside the critic loops (card story-robust S1, S2, S6) ---------------------------------
#: Length repairs per chapter (per story of a Short) before NS-E303: a rewrite or a draft outside its window.
MAX_LENGTH_REPAIRS = 2


def window_vars(text: str, budget: Budget) -> dict[str, Any]:
    """What `revise.md` is told about length (S1): the window the text must stay in and its words now."""
    return {
        "window": {"min_words": budget.min_words, "max_words": budget.max_words, "words": budget.words},
        "words_now": word_count(text),
    }


def in_window(text: str, budget: Budget) -> bool:
    """True when the word count of `text` lies in `[budget.min_words, budget.max_words]`."""
    return budget.min_words <= word_count(text) <= budget.max_words


def length_failure(
    text: str, budget: Budget, where: str, repairs: int, violations: list[Violation]
) -> NsError:
    """NS-E303 for a text whose length repairs are spent: where, the words and the window (S2).

    `violations` are those of the stage's full validator on the last text, so a rule it breaks besides its
    length (reading level, banned phrase, repeated opening) is named too, as the validator names it today.
    """
    said = "; ".join(f"{v.rule}: {v.detail}" for v in violations) or (
        f"length: {word_count(text)} words, allowed {budget.min_words}-{budget.max_words}"
    )
    return NsError("NS-E303", f"{where}after {repairs} length repairs: {said}")


def repair_length(
    ctx: JobContext,
    text: str,
    budget: Budget,
    *,
    attempt: int,
    chapter: dict[str, Any],
    beats: list[str],
    log_fields: dict[str, Any],
) -> str:
    """One length repair of `text`, which is outside the window of `budget` (S2); returns the new text.

    The text is held in scenes in `working/<text>.json` and edited one scene at a time by `fit_length`
    (`scene_edit.md`) until it is inside its window or no edit brings it closer; every other scene stays word
    for word. One `length_repair` event (S6). The caller scores the result with the critic again: the bar and
    the window must both hold.
    """
    before = word_count(text)
    mode = "lengthen" if before < budget.min_words else "trim"
    name = "story" if log_fields.get("chapter") is None else f"c{chapter['n']}"
    story = WorkingStory.hold(text, len(beats) or DEFAULT_SCENES, ctx.file(f"working/{name}.json"))
    edits = fit_length(ctx, story, budget, beats)
    new = story.text if edits else text
    text = new
    ctx.log.warn(
        "length_repair",
        f"the text was outside its window: {mode}",
        **log_fields,
        words_before=before,
        words_after=word_count(text),
        window=f"{budget.min_words}-{budget.max_words}",
        mode=mode,
        edits=edits,
        attempt=attempt,
        job_id=ctx.job_id,
    )
    return text


# --- the idea bank (spec 20.2) and the owner's refused idea (card story-robust S3) --------------------------
#: A nightly run sets at most this many approved ideas aside in one job before it writes ideas of its own: a
#: judge that refuses everything must not empty the owner's bank in one night.
MAX_BANKED_REFUSALS = 3
#: The ideas of the owner this job set aside (id, title, category, reason), kept in the job folder: a Retry of
#: a job he started by hand reads it and never writes a story of its own in their place.
SET_ASIDE_FILE = "idea_set_aside.json"


def _banked_row(ctx: JobContext) -> Any:
    return ctx.db.one(
        "select * from ideas where channel=? and status='approved' order by created_at, idea_id limit 1",
        (ctx.channel.slug,),
    )


def started_by_hand(ctx: JobContext) -> bool:
    """True unless the job's owner record says the nightly run made it (`origin` = `daily`).

    A job with no record, or one that does not say, counts as started by hand: ending it is the safe side
    (nothing is written in place of the owner's idea).
    """
    from ns_studio import ownership

    rec = ownership.read_record(ctx.paths, ctx.job_id) or {}
    return rec.get("origin") != ownership.NIGHTLY_ORIGIN


def _split_reason(why: str) -> tuple[str, str]:
    """`idea_problem`'s "minors, hate; the judge's sentence" as (categories, sentence)."""
    cats, _, reason = why.partition(";")
    return cats.strip() or "unspecified", reason.strip()


def set_idea_aside(ctx: JobContext, row: Any, why: str) -> dict[str, Any]:
    """Put a refused approved idea back to `new` without a job id, record it and log it (S3, S6).

    Returns the record (idea id, title, category, reason). The row is changed only while it is still
    `approved` (never claimed by this or another job), so a second call changes nothing.
    """
    title = str(row["title"] or "").strip() or str(row["premise"])[:80]
    category, reason = _split_reason(why)
    aside = {"idea_id": row["idea_id"], "title": title, "category": category, "reason": reason}
    # The record first: a kill between the two leaves the idea `approved` (checked again on a Retry), never
    # `new` with no record, which would let a Retry of a hand-started job write a story of its own instead.
    kept = _set_aside(ctx)
    ctx.write_json(SET_ASIDE_FILE, [*[a for a in kept if a.get("idea_id") != row["idea_id"]], aside])
    ctx.db.execute(
        "update ideas set status='new', used=0, job_id=NULL, updated_at=?"
        " where idea_id=? and status='approved'",
        (now_iso(), row["idea_id"]),
    )
    ctx.log.warn(
        "idea_set_aside",
        "the idea check refused an approved idea: it is back in Library > Ideas as new",
        idea_id=row["idea_id"],
        title=title,
        category=category,
        reason=reason,
        job_id=ctx.job_id,
    )
    return aside


def _set_aside(ctx: JobContext) -> list[dict[str, Any]]:
    try:
        data = ctx.read_json(SET_ASIDE_FILE)
    except (OSError, ValueError):
        return []
    return [a for a in data if isinstance(a, dict)] if isinstance(data, list) else []


def set_aside_words(aside: dict[str, Any]) -> str:
    """The owner's sentence for one set-aside idea: which idea, which category, the judge's sentence."""
    said = f"Your idea \"{aside.get('title')}\" was set aside by the safety check ({aside.get('category')})"
    reason = str(aside.get("reason") or "").strip()
    return f"{said}: {reason}" if reason else f"{said}."


def _tell_nightly(ctx: JobContext, aside: list[dict[str, Any]], went_on_with: str) -> None:
    """A nightly job went on after setting ideas aside: say so in the log and in the owner's note (S3)."""
    from ns_studio import ownership

    words = " ".join(set_aside_words(a) for a in aside)
    message = f"{words} It is back in Library > Ideas as new. This video uses {went_on_with} instead."
    ctx.write_json("idea_note.json", {"message": message, "set_aside": aside})
    ctx.log.warn("idea_replaced", message, job_id=ctx.job_id, went_on_with=went_on_with)
    ownership.leave_note(ctx.paths, ctx.log, message)


def draw_banked_idea(ctx: JobContext, row: Any = None) -> dict[str, Any] | None:
    """Claim the oldest owner-approved idea of the channel (idea bank, spec 20.2) or return None.

    `row` is that idea's row when the caller has already read it (and checked it). The row becomes
    `status='used'`, `used=1` and carries this job id. A row claimed by another run in the meantime counts as
    not found.
    """
    row = row if row is not None else _banked_row(ctx)
    if row is None:
        return None
    idea = banked_idea(ctx, row)
    blob = row["embedding"] or to_blob(ctx.services.embed.embed([idea["premise"]])[0])
    claimed = ctx.db.execute(
        "update ideas set status='used', used=1, job_id=?, embedding=?, updated_at=?"
        " where idea_id=? and status='approved'",
        (ctx.job_id, blob, now_iso(), row["idea_id"]),
    )
    if claimed.rowcount != 1:
        return None
    ctx.log.info("idea_from_bank", job_id=ctx.job_id, idea_id=row["idea_id"], channel=ctx.channel.slug)
    return idea


def banked_idea(ctx: JobContext, row: Any) -> dict[str, Any]:
    """The `Idea` of an `ideas` row of the bank (the keywords fall back to the channel's seed keywords).

    A row made before the story fields existed has NULL in them: empty setting and protagonist, the channel's
    keywords, as before.
    """

    def text(name: str) -> str:
        return str(row[name] or "").strip()

    keywords: list[str] = []
    if text("keywords"):
        try:
            loaded = json.loads(text("keywords"))
        except json.JSONDecodeError:
            loaded = []
        if isinstance(loaded, list):
            keywords = [str(k).strip() for k in loaded if str(k).strip()][:8]
    if not keywords:
        keywords = list(ctx.channel.seed_keywords[:3]) or ["story"]
    return parse_model(
        Idea,
        {
            "premise": row["premise"],
            "twist": row["twist"],
            "setting": text("setting"),
            "protagonist": text("protagonist"),
            "keywords": keywords,
            "why_chapters": text("why_chapters"),
        },
        "approved idea",
    ).model_dump()


class IdeasStage:
    """M1 / shorts 1: an approved idea from the bank, else 8 premises minus near-duplicates of history.

    An approved idea is checked BEFORE it is claimed (card story-robust S3). One the check refuses is never
    left `used`: it goes back to `new` without a job id, and the log and `idea_set_aside.json` say which
    idea, which category and the judge's sentence. A job the owner started by hand then ends at once with
    NS-E601 (marked `final`: no regeneration, nothing written in its place, and a Retry of it ends the same
    way until an idea is approved again); a nightly job goes on with the next approved idea (at most
    `MAX_BANKED_REFUSALS` set aside), else with ideas of its own, and says so (log, `idea_note.json`, the
    owner's note). A kill during the check leaves the idea `approved`, as it was.
    """

    name: str = "ideas"
    tenant: Tenant = "llama"
    uses_embed: bool = True  # calls the embed service; the orchestrator leases it around run()
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ("idea.json", "ideas_all.json")

    def run(self, ctx: JobContext) -> None:
        """Use the owner's oldest approved idea if there is one; else draw 8 premises and keep a survivor.

        Writes `ideas_all.json` and the chosen `idea.json`; an invented idea is recorded in the `ideas` table.
        """
        from ns_studio.policy import idea_check

        if next_unused_idea(ctx) is not None:  # after a critic failure: next idea of the batch (16.2)
            return
        by_hand = started_by_hand(ctx)
        aside: list[dict[str, Any]] = []
        while len(aside) < MAX_BANKED_REFUSALS:  # each pass sets one row aside or leaves the loop
            row = None if ctx.calibration else _banked_row(ctx)  # 04-07: calibration never takes the bank
            if row is None:
                break
            why = idea_check.idea_problem(ctx, banked_idea(ctx, row))
            if why is not None:
                aside.append(set_idea_aside(ctx, row, why))
                if by_hand:
                    raise NsError(
                        "NS-E601",
                        f"idea {row['idea_id']} {aside[-1]['title']!r}: {why}",
                        check="unsafe_topics", stage="ideas", final=True,
                    )  # fmt: skip
                continue
            banked = draw_banked_idea(ctx, row)
            if banked is None:
                break  # claimed by another run in the meantime: as before, ideas of its own
            if aside:
                _tell_nightly(ctx, aside, f"your next approved idea \"{str(banked['premise'])[:80]}\"")
            ctx.write_json("ideas_all.json", [banked])
            ctx.write_json("idea.json", banked)
            return
        earlier = _set_aside(ctx)
        if by_hand and earlier:
            # A Retry of a hand-started job whose idea was set aside, with no approved idea now: the owner
            # asked for THAT story; nothing of the model's own is written in its place.
            last = earlier[-1]
            raise NsError(
                "NS-E601",
                f"idea {last.get('idea_id')} {last.get('title')!r}: {last.get('category')}; "
                f"{last.get('reason')} (approve it again in Library > Ideas, or start a new video)",
                check="unsafe_topics", stage="ideas", final=True,
            )  # fmt: skip
        if aside:
            _tell_nightly(ctx, aside, "a new idea of its own")
        rows = ctx.db.query(
            "select premise from ideas where channel=? order by idea_id desc limit 50",
            (ctx.channel.slug,),
        )
        told = [premise_only(r["premise"]) for r in rows]
        out = call_json(ctx, "ideas", n=8, budget=ideas_budget(ctx), avoid_premises=told)
        ideas = [parse_model(Idea, i, "idea").model_dump() for i in out["ideas"]]
        for i in ideas:
            i["premise"] = premise_only(i["premise"])
        ctx.write_json("ideas_all.json", ideas)
        vecs = ctx.services.embed.embed([i["premise"] for i in ideas])
        past = told_ideas(ctx)
        survivors = [
            (i, v)
            for i, v in zip(ideas, vecs, strict=True)
            if not past or max(cosine(v, p) for p in past) < IDEA_SIMILARITY_LIMIT
        ]
        if not survivors:
            raise NsError("NS-E304", f"all {len(ideas)} ideas too similar to history")
        flagged: list[str] = []
        chosen = None  # the pick (a master: with chapter potential) the unsafe-topic classifier accepts
        remaining = list(survivors)
        while remaining:
            cand = pick_idea(ctx, remaining)
            why = idea_check.idea_problem(ctx, cand[0])
            if why is None:
                chosen = cand
                break
            flagged.append(why)
            ctx.log.warn("idea_unsafe", job_id=ctx.job_id, premise=cand[0]["premise"], detail=why)
            remaining = [s for s in remaining if s is not cand]
        if chosen is None:
            raise NsError(
                "NS-E601", f"all {len(survivors)} ideas were flagged as unsafe: {flagged[0]}", stage="ideas"
            )
        idea, vec = chosen
        ctx.db.execute(
            "insert into ideas(channel, job_id, premise, twist, embedding, created_at, used) "
            "values (?,?,?,?,?,?,1)",
            (ctx.channel.slug, ctx.job_id, idea["premise"], idea["twist"], to_blob(vec), now_iso()),
        )
        ctx.write_json("idea.json", idea)


class PlanStage:
    """Shorts 2: beat sheet from the chosen idea."""

    name: str = "plan"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("idea.json",)
    outputs: tuple[str, ...] = ("plan.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `plan.json` (beats, part_breaks, ending_line_idea)."""
        plan = call_json(ctx, "story_plan", idea=ctx.read_json("idea.json"), budget=ideas_budget(ctx))
        ctx.write_json("plan.json", plan)


class DraftStage:
    """Shorts 3: full story text from the beat sheet."""

    name: str = "draft"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("plan.json",)
    outputs: tuple[str, ...] = ("story.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `story.json` = {text, word_count, revisions: 0}."""
        plan = ctx.read_json("plan.json")
        text = write_draft(ctx, plan, ideas_budget(ctx))
        ctx.write_json("story.json", {"text": text, "word_count": word_count(text), "revisions": 0})


#: Measured on the real model (GPU bench, 2026-12-16, 20 drafts of four ideas): a draft takes 4 s and a score
#: about 20 s; 19 of the 20 were too long, 6 scored 8 or more, and a rewrite rarely scored above its draft.
MAX_SCORED_DRAFTS = 5
MAX_DRAFTS = 12  # with the ones never scored because they break a rule, most often the length


def style_fixes(text: str, violations: list[Violation]) -> list[str]:
    """What a rewrite is asked to change for the style rules; nothing for a text that reads easily."""
    asks = {
        "sentence_length": "Split every sentence of more than 30 words. The first one: ",
        "banned_phrase": "Replace these worn phrases with your own words: ",
        "opening_similarity": "Open with a different first line; an earlier story opens almost the same: ",
    }
    if fk_grade(text) > NORMAL.grade_hi:
        asks["reading_level"] = "Say it in simpler words and shorter sentences, for a listener: "
    return [asks[v.rule] + v.detail for v in violations if v.rule in asks]


def note_style(ctx: JobContext, violations: list[Violation], **where: Any) -> None:
    """Log the style rules a kept text still breaks. They never end a job."""
    said = [f"{v.rule}: {v.detail}" for v in violations if v.rule in STYLE_RULES]
    if said:
        ctx.log.info("style_note", "; ".join(said), job_id=ctx.job_id, **where)


def polish_style(
    ctx: JobContext,
    now: Scored,
    budget: Budget,
    check: Callable[[str], list[Violation]],
    *,
    brief: dict[str, Any],
    critic_vars: dict[str, Any],
    **where: Any,
) -> Scored:
    """One rewrite of a passed text for the style rules it breaks; the old text stays unless the new one fits
    its window, breaks fewer of them and still meets the critic's bar."""
    found = check(now.text)
    fixes = style_fixes(now.text, found)
    if fixes:
        text = call_text(
            ctx, "revise", story=now.text, fixes=fixes, brief=brief, **window_vars(now.text, budget)
        ).strip()
        after = check(text) if text else found
        if text and not must_fix(after) and len(style_fixes(text, after)) < len(fixes):
            critique = call_json(ctx, "critic", story=text, banned=load_banned(), **critic_vars)
            new = Scored(text, critique, *critic_numbers(critique))
            if new.passes(ctx.channel.critic_bar):
                now, found = new, after
    note_style(ctx, found, **where)
    return now


def write_draft(ctx: JobContext, plan: dict[str, Any], budget: Budget, ask: float = 1.0) -> str:
    """One draft from the beat sheet; `ask` scales the length the writer is asked for."""
    if ask != 1.0:
        budget = replace(
            budget, words=round(budget.words * ask), min_words=round(budget.min_words * ask),
            max_words=round(budget.max_words * ask),
        )  # fmt: skip
    return call_text(ctx, "story_draft", plan=plan, budget=budget).strip()


#: The drafts of a Short's plan and the critic's answer to each, in the order they were written (P-20), with
#: the idea, plan and generation they belong to (`of`).
DRAFTS_FILE = "working/drafts.json"


def _drafts_of(ctx: JobContext) -> str:
    """What the saved drafts were written from: the next idea, or a regeneration, starts with none."""
    parts = [ctx.file(name).read_bytes() for name in ("idea.json", "plan.json") if ctx.file(name).exists()]
    return hashlib.sha256(b"\n".join([*parts, str(ctx.generation).encode()])).hexdigest()


def _save_drafts(ctx: JobContext, of: str, drafts: list[dict[str, Any]]) -> None:
    ctx.write_json(DRAFTS_FILE, {"of": of, "drafts": drafts})


def _saved_drafts(ctx: JobContext, of: str, first: str) -> list[dict[str, Any]]:
    """The drafts an earlier, stopped run of the stage saved, when they began with the same draft."""
    try:
        data = ctx.read_json(DRAFTS_FILE)
        saved = data["drafts"] if data["of"] == of else []
        if saved[0]["text"] == first and all(isinstance(d["text"], str) and "critique" in d for d in saved):
            return list(saved)
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    ctx.subdir("working")
    return []


def best_draft(
    ctx: JobContext, text: str, budget: Budget, check: Callable[[str], list[Violation]]
) -> Scored | None:
    """Up to `MAX_SCORED_DRAFTS` drafts of the same plan, `text` first: the first that meets the bar, else the
    best; None when none kept the rules (`check`), or when there is no plan to write another from.

    Every draft is saved with its score (`DRAFTS_FILE`) as it comes, so a stopped job goes on from them.
    A draft outside its window is not scored, and corrects what the next is asked for by how far it missed.
    The style rules are settled later (`polish_style`). A writer that repeats itself word for word (the
    stand-in) ends it."""
    try:
        plan = ctx.read_json("plan.json")
    except (OSError, ValueError):
        return None
    best: Scored | None = None
    seen: set[str] = set()
    ask, scored = 1.0, 0
    of = _drafts_of(ctx)
    kept = _saved_drafts(ctx, of, text)
    for n in range(1, MAX_DRAFTS + 1):
        seen.add(text)
        if n > len(kept):
            kept.append({"text": text, "critique": None})
            _save_drafts(ctx, of, kept)
        broken = check(text)
        ctx.log.info(
            "draft", n=n, words=word_count(text), asked=round(budget.words * ask),
            kept=not must_fix(broken), broken=[str(v) for v in broken][:3], job_id=ctx.job_id,
        )  # fmt: skip
        if not must_fix(broken):
            critique = kept[n - 1]["critique"]
            if critique is None:
                critique = call_json(ctx, "critic", story=text, banned=load_banned())
                kept[n - 1]["critique"] = critique
                _save_drafts(ctx, of, kept)
            this = Scored(text, critique, *critic_numbers(critique))
            ctx.log.info("critic", avg=this.avg, low=this.low, attempt=scored, job_id=ctx.job_id)
            scored += 1
            if this.better_than(best):
                best = this
            if this.passes(ctx.channel.critic_bar):
                return this
        elif not in_window(text, budget):
            ask = min(1.5, max(0.5, ask * budget.words / max(1, word_count(text))))
        if scored >= MAX_SCORED_DRAFTS or n == MAX_DRAFTS:
            break
        text = kept[n]["text"] if n < len(kept) else write_draft(ctx, plan, budget, ask)
        if text in seen:
            break
    return best


def _plan_beats(ctx: JobContext) -> list[str]:
    """The beat summaries of the Short's `plan.json` (what a lengthening must keep); [] when unreadable."""
    try:
        beats = ctx.read_json("plan.json").get("beats", [])
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(beats, list):
        return []
    return [str(b.get("summary") or b.get("name") or "") if isinstance(b, dict) else str(b) for b in beats]


#: The best version of a Short that stayed under the bar and its critique, written before NS-E304: the story
#: is not made into a video, but `studio calibrate` sets the bar from such stories too.
BELOW_BAR_FILE = "working/below_bar.json"


class CriticReviseStage:
    """Shorts 4: critic loop (at most 2 revisions), hard validators, `stories` row."""

    name: str = "critic_revise"
    tenant: Tenant = "llama"
    uses_embed: bool = True  # calls the embed service; the orchestrator leases it around run()
    inputs: tuple[str, ...] = ("story.json",)
    outputs: tuple[str, ...] = ("story.json", "critic.json")

    def run(self, ctx: JobContext) -> None:
        """Choose the best of several drafts, revise it up to twice if none meets the bar, validate (NS-E303)
        and persist; NS-E304 if the bar is not met.

        Card story-robust S1, S2: every `revise` is told the story's window and its length now. A story that
        meets the bar but lies outside its window (a rewrite or the first draft) gets a length repair, at
        most `MAX_LENGTH_REPAIRS`, and is scored again: the bar and the window must both hold. Repairs
        spent: NS-E303 with the words and the window. The other validator rules raise as before.
        """
        story = ctx.read_json("story.json")
        if story.get("critic_avg") is not None and ctx.file("critic.json").exists():
            return  # already critiqued: story.json is its own output
        text: str = story["text"]
        bar = ctx.channel.critic_bar
        budget = ideas_budget(ctx)
        revisions = repairs = attempt = 0
        critique: dict[str, Any] = {}
        best: Scored | None = None
        past = [
            r["opening_line"]
            for r in ctx.db.query(
                "select opening_line from stories where channel=? and job_id!=? "
                "order by created_at desc limit 50",
                (ctx.channel.slug, ctx.job_id),
            )
        ]
        if is_dev(ctx.paths):
            past = []      # the fake LLM tells the same story every run; dev mode must not fail on that

        def check(draft: str) -> list[Violation]:
            return validate_story(
                draft, budget, past_openings=past, embed=ctx.services.embed, profile=profile_of(ctx)
            )

        known = best_draft(ctx, text, budget, check)
        if known is not None:
            text = known.text
        # Bounded: every pass breaks, raises, or spends a revision (at most 2) or a repair (at most 2).
        while True:
            if known is not None:  # the chosen draft has its score already
                critique, avg, low, known = known.critique, known.avg, known.low, None
            else:
                critique = call_json(ctx, "critic", story=text, banned=load_banned())
                avg, low = critic_numbers(critique)
                ctx.log.info("critic", avg=avg, low=low, attempt=attempt, job_id=ctx.job_id)
            attempt += 1
            if avg >= bar and low >= 6:
                if in_window(text, budget):
                    break
                if repairs >= MAX_LENGTH_REPAIRS:
                    every = validate_story(
                        text, budget, past_openings=past, embed=ctx.services.embed, profile=profile_of(ctx)
                    )
                    raise length_failure(text, budget, "", repairs, every)
                repairs += 1
                text = repair_length(
                    ctx, text, budget, attempt=repairs, chapter={"n": 1, "title": "the whole story"},
                    beats=_plan_beats(ctx), log_fields={"chapter": None},
                )  # fmt: skip
                continue
            this = Scored(text, critique, avg, low)
            if this.better_than(best):
                best = this
            assert best is not None
            if revisions >= 2:
                ctx.write_json(BELOW_BAR_FILE, {"text": best.text, "critique": best.critique})
                raise NsError(
                    "NS-E304", f"critic avg {best.avg:.1f} low {best.low:.0f} after {revisions} revisions"
                )
            # a rewrite that scored worse is dropped: the next one starts from the best version again
            text = call_text(
                ctx, "revise", story=best.text, fixes=best.critique["fixes"], brief=story_brief(ctx),
                **window_vars(best.text, budget),
            ).strip()
            revisions += 1
        kept = polish_style(
            ctx, Scored(text, critique, avg, low), budget, check, brief=story_brief(ctx), critic_vars={}
        )
        text, critique, avg = kept.text, kept.critique, kept.avg
        raise_if(check(text))
        vec = ctx.services.embed.embed([embed_window(text, ctx.runtime.embed.batch_size)])[0]
        ctx.db.execute(
            "insert or replace into stories(job_id, channel, format, working_title, text, word_count, "
            "opening_line, embedding, critic_avg, revisions, created_at) values (?,?,?,?,?,?,?,?,?,?,?)",
            (
                ctx.job_id,
                ctx.channel.slug,
                ctx.fmt,
                None,
                text,
                word_count(text),
                split_sentences(text)[0],
                to_blob(vec),
                avg,
                revisions,
                now_iso(),
            ),
        )
        ctx.write_json("critic.json", critique)
        ctx.write_json(
            "story.json",
            {"text": text, "word_count": word_count(text), "revisions": revisions, "critic_avg": avg},
        )


class SplitStage:
    """Shorts 5: cut the story into parts; counts and durations are recomputed locally."""

    name: str = "split"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("story.json",)
    outputs: tuple[str, ...] = ("parts.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `parts.json` (list of `Part`); the last part is never a cliffhanger."""
        budget = ideas_budget(ctx)
        out = call_json(ctx, "split", story=ctx.read_json("story.json")["text"], budget=budget)
        parts: list[dict[str, Any]] = []
        for i, p in enumerate(out["parts"], start=1):
            text = str(p["text"]).strip()
            part = Part(
                n=i,
                text=text,
                hook=split_sentences(text)[0],
                word_count=max(1, word_count(text)),
                est_seconds=max(0.01, est_seconds(text, budget.wpm)),
                cliffhanger=bool(p.get("cliffhanger", False)),
            )
            parts.append(part.model_dump())
        parts[-1]["cliffhanger"] = False
        ctx.file("hooks_all.json").unlink(missing_ok=True)  # parts changed: hooks must be redone
        ctx.file(CLOSINGS_FILE).unlink(missing_ok=True)  # ... and so are the closing lines
        ctx.write_json("parts.json", parts)


def cut_words(text: str, limit: int) -> str:
    """`text` cut to its first `limit` words (trailing commas and dashes dropped); unchanged when shorter."""
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    return " ".join(words[:limit]).rstrip(",;:- ")


def default_closing(part_n: int, parts_total: int) -> str:
    """The closing line used when the model gives none or one over `CLOSING_MAX_WORDS` words."""
    if part_n < parts_total:
        return f"Part {part_n + 1} is up next."
    return DEFAULT_SHORT_CLOSINGS[(part_n - 1) % len(DEFAULT_SHORT_CLOSINGS)]


def closing_is_clean(text: str) -> bool:
    """False when the closing line holds a banned phrase (`contracts/policy/banned_phrases.txt`) or a claim
    that the story is real (`misleading_claims.txt`, the E603 list). The line is spoken, captioned and
    published, and the policy gate reads only the metadata, so the stage that takes it checks it."""
    if check_banned(text, load_banned()):
        return False
    low = text.lower()
    return not any(re.search(rf"\b{re.escape(p)}\b", low) for p in policy_list("misleading_claims.txt"))


def closing_line(raw: Any, part_n: int, parts_total: int) -> str:
    """The model's closing line when it is 1-15 words and clean, else the default for this part."""
    text = str(raw or "").strip()
    if 0 < len(text.split()) <= CLOSING_MAX_WORDS and closing_is_clean(text):
        return text
    return default_closing(part_n, parts_total)


def fit_closing(ctx: JobContext, part: dict[str, Any], hook: str, closing: str, parts_total: int) -> str:
    """`closing`, or a shorter line when it would carry the Short past QC's duration band.

    The budget reserves `SHORT_CLOSING_WORDS` for the closing line, but the model may write up to
    `CLOSING_MAX_WORDS`, and a body at the top of its band plus a long hook plus a long closing line lands
    over the bucket by more than the 15 % QC allows (NS-W406, the Short is dropped). The hooks stage knows
    the body and the hook, so it estimates the seconds the model's line leaves and takes the first of the
    model's line, the part's default and the other defaults that stays within the budget's own +12 % margin;
    when none does, the shortest default.
    """
    from ns_studio.media.captions import CLOSE_GAP_S, HOOK_GAP_S
    from ns_studio.media.voice import hook_opens_body

    per_word_s = 60.0 / job_wpm(ctx) + PAUSE_PER_WORD_S
    bucket_s = float(ctx.combo.length_bucket or 50)
    voiced_hook = 0 if hook_opens_body(hook, part["text"]) else word_count(hook)
    spent_s = (word_count(part["text"]) + voiced_hook) * per_word_s + HOOK_GAP_S + CLOSE_GAP_S
    room = int((bucket_s * (1 + SHORT_QC_MARGIN) - spent_s) / per_word_s)
    candidates = [closing, default_closing(int(part["n"]), parts_total), *DEFAULT_SHORT_CLOSINGS]
    for line in candidates:
        if word_count(line) <= room:
            return line
    return min(candidates[1:], key=word_count)


class HooksStage:
    """Shorts 6: five hooks per part, a judge picks one, plus a closing line per part (<= 15 words).

    All hook candidates go to `hooks_all.json`; the closing lines to `closings.json` (`{"1": "...", ...}`),
    which the voice stage speaks as `p<n>_close` and the render appends to the part.
    """

    name: str = "hooks"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("parts.json",)
    # `closings.json` is written here but is not a declared output: a shorts_only job from before closing
    # lines would otherwise count as missing an output and `--resume` would pick new hooks and redo the
    # voice and captions. Such a job keeps the hooks it has and gets no closing line.
    outputs: tuple[str, ...] = ("parts.json", "hooks_all.json")

    def run(self, ctx: JobContext) -> None:
        """Set `hook` on every part and write its closing line; skip when `hooks_all.json` exists.

        `closings.json` is written before `hooks_all.json`, so a job made by this code has both when it skips.
        A job from before closing lines has only the hooks: it keeps them and gets no closing line, rather
        than picking new hooks (and redoing the voice and captions) on `--resume`.

        A regeneration that restarts at or before this stage deletes both memos (`regen.STAGE_MEMOS`), so the
        hooks and closing lines of a regenerated text are new; a resume keeps the memos and the hooks.
        """
        if ctx.file("hooks_all.json").exists():
            return
        parts: list[dict[str, Any]] = ctx.read_json("parts.json")
        all_hooks: list[list[str]] = []
        closings: dict[str, str] = {}
        for i, p in enumerate(parts):
            nxt = parts[i + 1]["text"] if i + 1 < len(parts) else None
            out = call_json(
                ctx, "hook", part_text=p["text"], next_part_text=nxt, part_n=p["n"], parts_total=len(parts)
            )
            wanted = closing_line(out.get("closing_line"), p["n"], len(parts))
            hooks = [str(h).strip() for h in out["hooks"] if 0 < len(str(h).split()) <= HOOK_MAX_WORDS]
            hooks = hooks or [cut_words(split_sentences(p["text"])[0], HOOK_MAX_WORDS)]
            j = call_json(
                ctx,
                "judge",
                purpose="Pick the hook most likely to stop a scroll while staying strictly true to the part.",
                constraints="Max 12 words. No overpromising. Style: " + ctx.combo.hook,
                options=hooks,
            )
            idx = max(0, min(int(j["index"]), len(hooks) - 1))
            p["hook"] = hooks[idx]
            closings[str(p["n"])] = fit_closing(ctx, p, p["hook"], wanted, len(parts))
            all_hooks.append(hooks)
        ctx.write_json(CLOSINGS_FILE, closings)
        ctx.write_json("hooks_all.json", all_hooks)
        ctx.write_json("parts.json", parts)


class SeoStage:
    """Shorts 7: one `Seo` per part, finalized by `finalize_seo` (spec 9.2)."""

    name: str = "seo"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("parts.json",)
    outputs: tuple[str, ...] = ("seo.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `seo.json` as a list with one entry per part."""
        parts = ctx.read_json("parts.json")
        kw = ctx.channel.seed_keywords[0] if ctx.channel.seed_keywords else ctx.channel.niche.split()[0]
        out: list[dict[str, Any]] = []
        for p in parts:
            part_n = p["n"] if len(parts) > 1 else None
            raw = parse_model(
                Seo,
                call_json(
                    ctx, "seo", primary_keyword=kw, part_text=p["text"], part_n=part_n, parts_total=len(parts)
                ),
                "seo",
            )
            final = finalize_seo(
                raw,
                primary_keyword=kw,
                fiction_label=ctx.channel.fiction_label,
                part_n=part_n,
                parts_total=len(parts),
                creator_note=ctx.channel.creator_note,
            )
            out.append(final.model_dump())
        ctx.write_json("seo.json", out)


def repair_beats(
    raw_beats: list[VisualBeat], sentence_count: int, *, group: int, default: VisualBeat
) -> list[VisualBeat]:
    """Make `raw_beats` cover sentences 0..sentence_count-1 exactly once, in order.

    Out-of-range or overlapping beats are dropped; gaps are filled with beats of up to `group` sentences
    that reuse the previous beat's keywords and mood (`default` when none exists). Beats are renumbered.
    """
    covered: set[int] = set()
    kept: list[VisualBeat] = []
    for b in sorted(raw_beats, key=lambda x: x.sentence_start):
        s, e = max(0, b.sentence_start), min(sentence_count - 1, b.sentence_end)
        if s > e or any(i in covered for i in range(s, e + 1)):
            continue
        kept.append(b.model_copy(update={"sentence_start": s, "sentence_end": e}))
        covered.update(range(s, e + 1))
    missing = [i for i in range(sentence_count) if i not in covered]
    runs: list[list[int]] = []
    for i in missing:
        if runs and runs[-1][-1] == i - 1 and len(runs[-1]) < group:
            runs[-1].append(i)
        else:
            runs.append([i])
    for run in runs:
        before = [b for b in kept if b.sentence_end < run[0]]
        src = max(before, key=lambda b: b.sentence_end) if before else (kept[0] if kept else default)
        kept.append(src.model_copy(update={"sentence_start": run[0], "sentence_end": run[-1]}))
    kept.sort(key=lambda x: x.sentence_start)
    return [b.model_copy(update={"beat": n}) for n, b in enumerate(kept)]


class VisualPlanStage:
    """Shorts 8: keyword beats covering every sentence of every part."""

    name: str = "visual_plan"
    tenant: Tenant = "llama"
    inputs: tuple[str, ...] = ("parts.json", "idea.json")
    outputs: tuple[str, ...] = ("visual_plan.json",)

    def run(self, ctx: JobContext) -> None:
        """Write `visual_plan.json` (list of `VisualBeat`, repaired to cover each sentence once)."""
        setting = ctx.read_json("idea.json").get("setting", "")
        beats_out: list[dict[str, Any]] = []
        for p in ctx.read_json("parts.json"):
            sentences = split_sentences(p["text"])
            raw = call_json(ctx, "visual_plan", sentences=sentences, setting=setting, part_n=p["n"])["beats"]
            beats = [parse_model(VisualBeat, b | {"part": p["n"]}, "visual_plan") for b in raw]
            default = VisualBeat(
                part=p["n"],
                beat=0,
                sentence_start=0,
                sentence_end=0,
                keywords=["empty room", "dim light", "window"],
                mood="eerie",
            )
            fixed = repair_beats(beats, len(sentences), group=3, default=default)
            beats_out += [b.model_dump() for b in fixed]
        ctx.write_json("visual_plan.json", beats_out)


for _st in (
    IdeasStage(),
    PlanStage(),
    DraftStage(),
    CriticReviseStage(),
    SplitStage(),
    HooksStage(),
    SeoStage(),
    VisualPlanStage(),
):
    register(_st)
