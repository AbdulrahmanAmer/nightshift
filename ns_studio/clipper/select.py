"""C8 Clipper: clip selection (spec 19.2 C4).

Pipeline: windows of at most 12 min with 2 min overlap -> LLM candidates per window -> merge overlapping
candidates -> snap edges to sentence boundaries from the word timings -> drop filler -> keep the best ones, as
many as the owner allows or the length of the video gives, with at least `spacing_s` between starts and no
overlap, and a few spares that replace a clip that fails later. Raises NS-E407 when nothing is left.
Everything except the LLM call is pure, so a selection can be re-run from `transcript.json` with new
parameters; raw LLM answers are cached per window by the stage.
"""
from __future__ import annotations

import difflib
import math
import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ns_common.errors import NsError
from ns_common.models import ClipPlanItem, Transcript, Word
from ns_common.textstats import normalize_tokens
from ns_studio.clipper.models import ClipParams
from ns_studio.clipper.seo import shorten_title

FILLER_TOKENS = frozenset({"um", "uh", "uhm", "umm", "er", "erm", "like"})
# What `captions.remove_fillers` leaves out of the captions: hesitations only. "like" stays (it is a word).
HESITATIONS = frozenset({"um", "uh", "uhm", "umm", "er", "erm", "hmm"})


def is_filler_word(word: str) -> bool:
    """True for a hesitation (um, uh, er...) that a channel may drop from its clip captions."""
    return word.strip(" .,!?;:…-\"'").lower() in HESITATIONS


# A moment is too sparse under this many words a second, or under 0.6 of what this speaker does in the whole
# video when that is less: calm speech is 1.8 to 2.3 with its pauses, and a slow storyteller below it (02-07).
MIN_WORDS_PER_S = 1.6
OWN_PACE_SHARE = 0.6
MIN_SCORE = 0.4        # the model's own score of a moment; under it the moment is filler (02-03)
MIN_JUDGE_SCORE = 5.0  # of 10
MAX_FILLER_RATIO = 0.4
SNAP_TOL_S = 5.0
PAD_BEFORE_S = 0.10
PAD_AFTER_S = 0.25
MERGE_OVERLAP_RATIO = 0.5
SENTENCE_PAUSE_S = 1.0
WINDOW_S = 720.0
OVERLAP_S = 120.0
_TERMINAL = re.compile(r"[.!?…][\"')\]]*$")


@dataclass
class Cand:
    """A candidate moment in source seconds."""

    start: float
    end: float
    title: str = "Clip"
    hook_line: str | None = None
    why: str = ""
    score: float = 0.5
    keywords: list[str] = field(default_factory=list)
    speakers: list[int] = field(default_factory=list)
    layout: str | None = None
    layout_reason: str | None = None
    caption_style: str | None = None  # chosen by the model among the channel's caption styles
    emphasis: list[str] = field(default_factory=list)  # the model's 1-3 key words, not yet checked
    snapped: bool = False  # both cuts lie on sentence boundaries

    @property
    def duration(self) -> float:
        """Length in seconds."""
        return self.end - self.start


# ---------- windows and raw answers ----------
def make_windows(
    duration_s: float, window_s: float = WINDOW_S, overlap_s: float = OVERLAP_S
) -> list[tuple[float, float]]:
    """Cover [0, duration_s] with windows of at most `window_s` that overlap by `overlap_s`."""
    if duration_s <= window_s:
        return [(0.0, float(duration_s))]
    step = window_s - overlap_s
    out: list[tuple[float, float]] = []
    start = 0.0
    while True:
        end = min(start + window_s, duration_s)
        out.append((start, end))
        if end >= duration_s:
            return out
        start += step


def format_window(tr: Transcript, w_start: float, w_end: float) -> str:
    """Transcript lines `[start-end] (Sn) text` of the segments inside a window, for the prompt."""
    lines: list[str] = []
    for s in tr.segments:
        if s.end < w_start or s.start > w_end:
            continue
        who = f" (S{s.speaker})" if s.speaker is not None else ""
        lines.append(f"[{s.start:.1f}-{s.end:.1f}]{who} {s.text.strip()}")
    return "\n".join(lines)


def window_segments(tr: Transcript, w_start: float, w_end: float) -> list[dict[str, Any]]:
    """Segments inside a window as `{i, start, end, text}` dicts, the shape `clip_select.md` iterates."""
    return [
        {"i": s.i, "start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()}
        for s in tr.segments
        if s.end >= w_start and s.start <= w_end
    ]


def extract_items(raw: Any) -> list[dict[str, Any]]:
    """Tolerantly pull the candidate list out of an LLM answer (a list or an object holding one)."""
    items: list[Any] = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("clips", "candidates", "moments", "clip_plan", "items"):
            val = raw.get(key)
            if isinstance(val, list):
                items = val
                break
    return [i for i in items if isinstance(i, dict)]


def _num(d: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, int | float) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                continue
    return None


MAX_EMPHASIS = 3
MAX_TITLE_CHARS = 70  # spec 19.5: a candidate title is honest and at most 70 characters


def _emphasis_words(v: Any) -> list[str]:
    """The model's `emphasis` as at most three single words (anything else in the list is ignored)."""
    if not isinstance(v, list):
        return []
    words = [w.strip() for w in v if isinstance(w, str) and w.strip() and len(w.split()) == 1]
    return words[:MAX_EMPHASIS]


def _opt_str(v: Any, limit: int | None = None) -> str | None:
    if not isinstance(v, str) or not v.strip():
        return None
    return v.strip()[:limit]


def to_cand(d: dict[str, Any], duration_s: float) -> Cand | None:
    """Convert one raw LLM item to a `Cand` clamped to the video; None when it has no usable span."""
    start = _num(d, "start_s", "start")
    end = _num(d, "end_s", "end")
    if start is None or end is None:
        return None
    start = max(0.0, start)
    end = min(duration_s, end)
    if end <= start:
        return None
    score = _num(d, "score")
    kws = d.get("keywords")
    spk = d.get("speakers")
    hook = d.get("hook_line")
    return Cand(
        start=start,
        end=end,
        title=shorten_title(str(d.get("title") or "Clip"), MAX_TITLE_CHARS) or "Clip",
        hook_line=str(hook).strip() if isinstance(hook, str) and hook.strip() else None,
        why=str(d.get("why") or "").strip(),
        score=min(1.0, max(0.0, 0.5 if score is None else score)),
        keywords=[str(k) for k in kws] if isinstance(kws, list) else [],
        speakers=[int(s) for s in spk if isinstance(s, int)] if isinstance(spk, list) else [],
        layout=_opt_str(d.get("layout")),
        layout_reason=_opt_str(d.get("layout_reason") or d.get("reason")),
        caption_style=_opt_str(d.get("caption_style")),
        emphasis=_emphasis_words(d.get("emphasis")),
    )


LOST = "lost"  # set in an answer `ask` made up for a window the model could not answer


def collect_candidates(
    tr: Transcript,
    ask: Callable[[float, float], Any],
    cache: dict[str, Any] | None = None,
    *,
    key: Callable[[float, float], str],
    window_s: float = WINDOW_S,
) -> list[Cand]:
    """Ask the LLM once per window and return every raw candidate. `key` names the question of a window: its
    answer is kept in `cache` under that name."""
    cache = cache if cache is not None else {}
    out: list[Cand] = []
    for ws, we in make_windows(tr.duration_s, window_s):
        name = key(ws, we)
        raw = cache[name] if name in cache else ask(ws, we)
        if not (isinstance(raw, dict) and raw.get(LOST)):  # a window that was lost is asked again next time
            cache[name] = raw
        for d in extract_items(raw):
            c = to_cand(d, tr.duration_s)
            if c is not None:
                out.append(c)
    return out


# ---------- merge ----------
def _overlap(a: Cand, b: Cand) -> float:
    return max(0.0, min(a.end, b.end) - max(a.start, b.start))


def _merge_pair(a: Cand, b: Cand, max_s: float) -> Cand:
    best, other = (a, b) if a.score >= b.score else (b, a)
    start, end = min(a.start, b.start), max(a.end, b.end)
    if end - start > max_s:
        start, end = best.start, best.end
    return Cand(
        start=start,
        end=end,
        title=best.title,
        hook_line=best.hook_line or other.hook_line,
        why=best.why or other.why,
        score=best.score,
        keywords=list(dict.fromkeys([*best.keywords, *other.keywords])),
        speakers=sorted({*best.speakers, *other.speakers}),
        layout=best.layout or other.layout,
        layout_reason=best.layout_reason or other.layout_reason,
        caption_style=best.caption_style or other.caption_style,
        emphasis=best.emphasis or other.emphasis,
    )


def merge_overlaps(cands: list[Cand], max_s: float) -> list[Cand]:
    """Merge candidates that overlap by more than half of the shorter one (duplicates from window overlap)."""
    merged = sorted(cands, key=lambda c: (c.start, c.end))
    changed = True
    while changed:
        changed = False
        out: list[Cand] = []
        for c in merged:
            for i, m in enumerate(out):
                shorter = min(m.duration, c.duration)
                if shorter > 0 and _overlap(m, c) / shorter > MERGE_OVERLAP_RATIO:
                    out[i] = _merge_pair(m, c, max_s)
                    changed = True
                    break
            else:
                out.append(c)
        merged = sorted(out, key=lambda c: (c.start, c.end))
    return merged


# ---------- sentences ----------
def sentence_spans(words: list[Word]) -> list[tuple[float, float]]:
    """(start, end) seconds of each sentence: ends at terminal punctuation or a pause of 1 s or more."""
    spans: list[tuple[float, float]] = []
    first = 0
    for i, w in enumerate(words):
        last = i == len(words) - 1
        gap = (words[i + 1].start - w.end) if not last else 0.0
        if last or _TERMINAL.search(w.w.strip()) or gap >= SENTENCE_PAUSE_S:
            spans.append((words[first].start, w.end))
            first = i + 1
    return spans


def _nearest(values: list[float], target: float, tol: float) -> float | None:
    best = min(values, key=lambda v: abs(v - target), default=None)
    return best if best is not None and abs(best - target) <= tol else None


def snap_to_sentences(
    c: Cand, words: list[Word], *, min_s: float, max_s: float, duration_s: float
) -> Cand | None:
    """Move the edges onto sentence boundaries and enforce [min_s, max_s]; None when impossible."""
    spans = sentence_spans(words)
    if not spans:
        return c if min_s <= c.duration <= max_s else None
    starts = [s for s, _ in spans]
    ends = [e for _, e in spans]
    start = _nearest(starts, c.start, SNAP_TOL_S)
    start = c.start if start is None else start
    end = _nearest(ends, c.end, SNAP_TOL_S)
    end = c.end if end is None else end
    if end - start > max_s:
        ok = [e for e in ends if start + min_s <= e <= start + max_s]
        if not ok:
            return None
        end = max(ok)
    elif end - start < min_s:
        ok = [e for e in ends if start + min_s <= e <= start + max_s]
        if not ok:
            return None
        end = min(ok)
    pad_a, pad_b = PAD_BEFORE_S, PAD_AFTER_S
    if end + pad_b - (start - pad_a) > max_s:
        pad_a = pad_b = 0.0
    return replace(
        c,
        start=max(0.0, round(start - pad_a, 3)),
        end=min(duration_s, round(end + pad_b, 3)),
        snapped=start in starts and end in ends,
    )


# ---------- filler ----------
def _norm(token: str) -> str:
    return token.lower().strip(string.punctuation + " ")


def words_in(words: list[Word], start: float, end: float) -> list[Word]:
    """Words whose midpoint lies inside [start, end]."""
    return [w for w in words if start <= (w.start + w.end) / 2.0 <= end]


def pace_floor(words: list[Word]) -> float:
    """The fewest words a second a moment of this video may have: `MIN_WORDS_PER_S`, or `OWN_PACE_SHARE` of
    the speaker's own pace (pauses inside sentences included, the silences between them not)."""
    spoken = sum(end - start for start, end in sentence_spans(words))
    return min(MIN_WORDS_PER_S, OWN_PACE_SHARE * len(words) / spoken) if spoken > 0 else MIN_WORDS_PER_S


def passes_filler_filter(c: Cand, words: list[Word], min_words_per_s: float = MIN_WORDS_PER_S) -> bool:
    """False when the span is sparse (fewer words a second) or more than 40 % of its tokens are filler."""
    inside = words_in(words, c.start, c.end)
    if not inside or c.duration <= 0:
        return False
    if len(inside) / c.duration < min_words_per_s:
        return False
    fillers = sum(1 for w in inside if _norm(w.w) in FILLER_TOKENS)
    return fillers / len(inside) <= MAX_FILLER_RATIO


# ---------- ranking ----------
def pick_top(cands: list[Cand], *, max_clips: int, spacing_s: float) -> list[Cand]:
    """Best-scoring first; skip candidates that overlap or start within `spacing_s` of a kept one."""
    kept: list[Cand] = []
    for c in sorted(cands, key=lambda x: (-x.score, x.start)):
        if len(kept) >= max_clips:
            break
        clash = any(
            abs(c.start - k.start) < spacing_s or (c.start < k.end and k.start < c.end) for k in kept
        )
        if not clash:
            kept.append(c)
    return sorted(kept, key=lambda x: x.start)


def _speakers(tr: Transcript, start: float, end: float) -> list[int]:
    found: set[int] = set()
    for s in tr.segments:
        if s.speaker is not None and s.end >= start and s.start <= end:
            found.add(s.speaker)
    return sorted(found)


@dataclass
class Dropped:
    """A candidate that did not make the plan and why."""

    cand: Cand
    reasons: list[str]


Judge = Callable[[Cand], tuple[bool, list[str]] | tuple[bool, list[str], float | None]]


def spares_for(target: int) -> int:
    """How many more moments than `target` are judged, so that a clip that fails later can be replaced
    without loading the story model again."""
    return max(2, math.ceil(target / 3))


def prepare_candidates(
    tr: Transcript,
    params: ClipParams,
    ask: Callable[[float, float], Any],
    cache: dict[str, Any] | None = None,
    *,
    key: Callable[[float, float], str] | None = None,
    window_s: float = WINDOW_S,
) -> tuple[list[Cand], list[Dropped]]:
    """Ask per window, merge, snap and filter. Returns survivors in score order plus the filtered-out ones."""

    def plain(ws: float, we: float) -> str:
        return f"{ws:.1f}-{we:.1f}-{params.min_s:g}-{params.max_s:g}"

    raw = collect_candidates(tr, ask, cache, key=key or plain, window_s=window_s)
    floor = pace_floor(tr.words)
    merged = merge_overlaps(raw, params.max_s)
    ranked: list[Cand] = []
    dropped: list[Dropped] = []
    for c in merged:
        s = snap_to_sentences(c, tr.words, min_s=params.min_s, max_s=params.max_s, duration_s=tr.duration_s)
        if s is None:
            dropped.append(Dropped(c, ["no sentence boundary fits the length range"]))
        elif not passes_filler_filter(s, tr.words, floor):
            dropped.append(Dropped(s, [f"mostly filler or fewer than {floor:.1f} words per second"]))
        elif s.score < MIN_SCORE:
            dropped.append(Dropped(s, [f"the model's own score for it is low ({s.score:.1f} of 1)"]))
        else:
            ranked.append(s)
    ranked.sort(key=lambda x: (-x.score, x.start))
    return ranked, dropped


def judge_loop(
    ranked: list[Cand], params: ClipParams, judge: Judge | None = None, *, limit: int
) -> tuple[list[Cand], list[Dropped]]:
    """Walk candidates in score order, skip clashes, ask `judge` (ok, reasons, its score of 0 to 10) and
    stop at `limit` kept. A judge's score decides the order of the kept ones: it read the whole clip, and
    every clip on the same scale, which the windows' own scores are not."""
    kept: list[Cand] = []
    dropped: list[Dropped] = []
    for c in ranked:
        if len(kept) >= limit:
            break
        clash = any(
            abs(c.start - k.start) < params.spacing_s or (c.start < k.end and k.start < c.end) for k in kept
        )
        if clash:
            dropped.append(Dropped(c, [f"overlaps or starts within {params.spacing_s:g} s of a better clip"]))
            continue
        if judge is not None:
            ok, reasons, *given = judge(c)
            score = given[0] if given else None
            if ok and score is not None and score < MIN_JUDGE_SCORE:
                ok, reasons = False, [f"the judge gave it {score:g} of 10", *reasons]
            if not ok:
                dropped.append(Dropped(c, reasons or ["rejected by the judge"]))
                continue
            if score is not None:
                c = replace(c, score=round(min(10.0, score) / 10, 3))
        kept.append(c)
    return sorted(kept, key=lambda c: (-c.score, c.start)), dropped


def sentence_indices(words: list[Word]) -> list[int]:
    """Sentence number of every word (sentences as `sentence_spans` cuts them)."""
    spans = sentence_spans(words)
    out: list[int] = []
    idx = 0
    for w in words:
        while idx < len(spans) - 1 and w.start > spans[idx][1] + 1e-6:
            idx += 1
        out.append(idx)
    return out


def sentence_emphasis(words: list[Word], wanted: list[str]) -> list[str] | None:
    """The model's emphasis words checked against the clip's own words, as the clip plan stores them.

    The plan keeps one key word per sentence in order and "" for a sentence without one (spec 17.2), which
    is what the caption builder reads. A word the clip does not contain is dropped; so is a second word for a
    sentence that already has one. None when nothing is left, so a plan without emphasis stays unchanged.
    """
    if not words or not wanted:
        return None
    by_sentence = list(zip(sentence_indices(words), words, strict=True))
    chosen: dict[int, str] = {}
    for want in wanted[:MAX_EMPHASIS]:
        target = _norm(want)
        if not target:
            continue
        for si, w in by_sentence:
            if si not in chosen and _norm(w.w) == target:
                chosen[si] = w.w.strip(string.punctuation + " ")
                break
    if not chosen:
        return None
    return [chosen.get(i, "") for i in range(max(chosen) + 1)]


MIN_CLEANED_SHARE = 0.8  # of the words actually spoken; fewer matching and the model's text is not trusted
_NOT_ALNUM = re.compile(r"[\W_]+")


def _key(token: str) -> str:
    """Spoken form of a token (case, punctuation and digits ignored), so "20," matches "twenty"."""
    return " ".join(normalize_tokens(token))


def _plain(token: str) -> str:
    """Letters and digits of a token in lower case: "Friend!" is "friend", "20" is not "twenty"."""
    return _NOT_ALNUM.sub("", token).lower()


# Pictographs, arrows, the emoji joiner, variation selectors and keycap marks: dropped from a shown word
# (spec 17.2 and F-H94: no emoji on screen).
_EMOJI = re.compile(
    "[\U0001f000-\U0001faff\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff\ufe00-\ufe0f"
    "\u200d\u20e3\u00a9\u00ae\u203c\u2049\u2122\u2139\u3030\u303d\u3297\u3299]"
)
# Punctuation a caption word may carry. Anything else that is not a letter or digit ($ % # & @ + = * / a
# currency or other symbol) says something the speaker never said.
_ORDINARY_PUNCT = frozenset(
    ".,!?;:'\"()[]{}-\u2010\u2011\u2013\u2014\u2026\u2018\u2019\u201c\u201d\u00ab\u00bb\u00bf\u00a1"
)
# A number written in digits as it may be shown: an opening quote or bracket, the digits, then ordinary
# punctuation. A leading "-", dash, "." or "," would be a sign or a decimal point nobody said ("-20", ".5").
_OPENERS = "\"'([{\u2018\u201c\u00ab\u00bf\u00a1"
_CLOSERS = ".,!?;:'\")]}-\u2010\u2011\u2013\u2014\u2026\u2019\u201d\u00bb"


def _is_spoken_digits(shown: str) -> bool:
    """True for digits with only an opening quote or bracket before and ordinary punctuation after."""
    core = shown.lstrip(_OPENERS)
    digits = core.rstrip(_CLOSERS)
    return digits.isascii() and digits.isdigit()


def _display(token: str) -> str | None:
    """The model's token as it may be shown: emoji removed; None when it still carries a symbol."""
    shown = _EMOJI.sub("", token)
    ok = all((ch.isalnum() and (ch.isascii() or ch.isalpha())) or ch in _ORDINARY_PUNCT for ch in shown)
    return shown if shown and ok else None


def align_caption_text(words: list[Word], text: str | None) -> list[str] | None:
    """The model's cleaned `text` laid over the clip's ASR words, one display string per word (spec 17.2).

    Only a word the model kept (same spoken form, ignoring case and punctuation) takes the model's spelling;
    a word the model dropped, added or rephrased stays as the recogniser heard it, so the word count and every
    timing are unchanged and nothing is invented. A number the model wrote as digits ("20," for "twenty") is
    taken only when the words on both sides of it are the model's as well. A token with a currency, percent,
    "#" or other symbol ("$20", "20%", "#1") is never taken: it would show words nobody said ("dollars",
    "percent", "number"), so the recogniser's spelling stays. Emoji are removed from a taken word.
    None when the model gave no text, when it matches fewer than MIN_CLEANED_SHARE of the spoken (not
    hesitation) words, which is also what a clip wider than the model's span after a merge or a sentence snap
    looks like, or when it changes nothing.
    """
    if not words or not text or not text.strip():
        return None
    tokens = text.split()
    sm = difflib.SequenceMatcher(None, [_key(w.w) for w in words], [_key(t) for t in tokens], autojunk=False)
    pairs: dict[int, int] = {}  # ASR word index -> index of the model's token that says the same
    for tag, i1, i2, j1, _ in sm.get_opcodes():
        if tag == "equal":
            pairs.update({i1 + off: j1 + off for off in range(i2 - i1) if _key(words[i1 + off].w)})

    def framed(i: int, j: int) -> bool:
        before = j == 0 if i == 0 else pairs.get(i - 1) == j - 1
        after = j == len(tokens) - 1 if i == len(words) - 1 else pairs.get(i + 1) == j + 1
        return before and after

    out = [w.w for w in words]
    taken: set[int] = set()
    for i, j in pairs.items():
        shown = _display(tokens[j])
        if shown is None:  # "$20", "20%", "#1": a symbol the speaker did not say stays the recogniser's word
            continue
        same_letters = _plain(shown) == _plain(words[i].w)
        if same_letters or (framed(i, j) and _is_spoken_digits(shown)):
            out[i] = shown
            taken.add(i)
    spoken = [i for i, w in enumerate(words) if _key(w.w) and not is_filler_word(w.w)]
    if not spoken or len(taken.intersection(spoken)) < MIN_CLEANED_SHARE * len(spoken):
        return None
    return out if out != [w.w for w in words] else None


def _item(
    tr: Transcript, c: Cand, k: int, status: Literal["kept", "spare", "dropped"], reasons: list[str]
) -> ClipPlanItem:
    start, end = round(c.start, 3), round(c.end, 3)
    return ClipPlanItem(
        k=k,
        start_s=start,
        end_s=end,
        title=c.title,
        hook_line=c.hook_line,
        why=c.why,
        score=c.score,
        speakers=c.speakers or _speakers(tr, c.start, c.end) or None,
        keywords=c.keywords,
        layout=c.layout,
        layout_reason=c.layout_reason,
        caption_style=c.caption_style,
        emphasis=sentence_emphasis(words_in(tr.words, start, end), c.emphasis),
        status=status,
        reasons=reasons,
    )


def select_plan(
    tr: Transcript,
    params: ClipParams,
    ask: Callable[[float, float], Any],
    cache: dict[str, Any] | None = None,
    judge: Judge | None = None,
    *,
    spares: int = 0,
    key: Callable[[float, float], str] | None = None,
    window_s: float = WINDOW_S,
) -> list[ClipPlanItem]:
    """Full `clip_plan.json` content: the best `params.target` moments are kept (k from 1, score order), up to
    `spares` more are status "spare", then the dropped ones with reasons."""
    ranked, filtered = prepare_candidates(tr, params, ask, cache, key=key, window_s=window_s)
    target = params.target(tr.duration_s)
    kept, judged = judge_loop(ranked, params, judge, limit=target + spares)
    items = [_item(tr, c, i, "kept" if i <= target else "spare", []) for i, c in enumerate(kept, start=1)]
    extra = [*judged, *filtered]
    items += [_item(tr, d.cand, len(kept) + j, "dropped", d.reasons) for j, d in enumerate(extra, start=1)]
    return items


def ensure_some_kept(items: list[ClipPlanItem]) -> list[ClipPlanItem]:
    """The kept clips of a plan; NS-E407 (with the drop reasons) when there are none."""
    kept = [i for i in items if i.status == "kept"]
    if not kept:
        why = "; ".join(f"{i.start_s:.0f}-{i.end_s:.0f}s: {', '.join(i.reasons)}" for i in items[:5])
        raise NsError("NS-E407", why or "the model returned no candidates")
    return kept


def select_clips(
    tr: Transcript,
    params: ClipParams,
    ask: Callable[[float, float], Any],
    cache: dict[str, Any] | None = None,
    judge: Judge | None = None,
) -> list[ClipPlanItem]:
    """Kept clips only (NS-E407 when none); see `select_plan` for the full plan with drop reasons."""
    return ensure_some_kept(select_plan(tr, params, ask, cache, judge))
