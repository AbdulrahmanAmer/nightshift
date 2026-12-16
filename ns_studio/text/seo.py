"""SEO finalizers that enforce the metadata rules in code (component C5; spec 9.1, 9.2, 18.4)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ns_common.models import Seo, SeoLong
from ns_studio.media.youtube_rules import TAGS_MAX_CHARS, tags_length

TAG_FILLERS = (
    "short story",
    "fiction",
    "narrated story",
    "story time",
    "original story",
    "audio story",
    "storytelling",
    "suspense",
    "bedtime story",
    "creepy story",
)
MAX_TAG_CHARS = int(TAGS_MAX_CHARS.value)  # YouTube's R4, counted as YouTube counts (`tags_length`)


def normalize_tags(tags: Sequence[str], primary_keyword: str) -> list[str]:
    """Dedupe tags (case-insensitive), pad to 10 with generic fiction tags, cap at 20 and 500 characters.

    The 500 are counted as YouTube counts them (a tag with a space adds two quote marks, every comma counts);
    the outbox drops more when ten tags alone pass it, and says so on the sheet."""
    seen: set[str] = set()
    out: list[str] = []
    for t in [primary_keyword, *tags]:
        t = t.strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    for filler in TAG_FILLERS:
        if len(out) >= 10:
            break
        if filler.lower() not in seen:
            seen.add(filler.lower())
            out.append(filler)
    out = out[:20]
    while len(out) > 10 and tags_length(out) > MAX_TAG_CHARS:
        out.pop()
    return out


def normalize_hashtags(
    hashtags: Sequence[str], primary_keyword: str, *, shorts: bool, limit: int = 5
) -> list[str]:
    """Clean hashtags: # prefix, no spaces, deduped, 3 to `limit`; #Shorts leads when `shorts`."""
    cleaned: list[str] = []
    for h in hashtags:
        word = re.sub(r"\s+", "", h.strip().lstrip("#"))
        if word and ("#" + word).lower() not in {c.lower() for c in cleaned} and word.lower() != "shorts":
            cleaned.append("#" + word)
    keyword_tag = "#" + re.sub(r"[^\w]|_", "", primary_keyword.title())
    for extra in (keyword_tag, "#NarratedStory", "#OriginalFiction", "#ShortStory"):
        if len(cleaned) >= 3:
            break
        if len(extra) > 1 and extra.lower() not in {c.lower() for c in cleaned}:
            cleaned.append(extra)
    if shorts:
        return ["#Shorts", *cleaned][:limit]
    return cleaned[:limit]


def used_keyword(primary_keyword: str, seo: Seo | SeoLong) -> str:
    """The channel's keyword when the writer used it for this story, else "": it is offered, never forced."""
    said = "\n".join([seo.title, *seo.tags, *seo.keywords]).lower()
    return primary_keyword if primary_keyword.lower() in said else ""


def finalize_seo(
    seo: Seo,
    *,
    primary_keyword: str,
    fiction_label: bool,
    part_n: int | None,
    parts_total: int,
    master_title: str | None = None,
    extra_lines: Sequence[str] = (),
    creator_note: str = "",
) -> Seo:
    """Apply the Shorts metadata rules of spec 9.2 to an LLM-written `Seo`.

    The channel's keyword is used only when the writer used it (`used_keyword`).
    Title: "Part n" when `part_n`, at most 100 characters.
    Description: the model's lines, "Part n of N." for series, `extra_lines`, "From the full story: <master
    title>" when `master_title` is given, "Original fiction." when `fiction_label`, then the channel's
    `creator_note` (spec section 11: appended to every description, not only the master's).
    Hashtags: `#Shorts` first, at most 5. Tags: 10-20 and at most 500 characters.
    """
    keyword = used_keyword(primary_keyword, seo)
    title = seo.title.strip()
    if part_n and f"part {part_n}" not in title.lower():
        title = f"{title} (Part {part_n})"
    title = title[:100].rstrip()
    lines = [seo.description.strip()]
    if part_n:
        lines.append(f"Part {part_n} of {parts_total}.")
    lines.extend(line.strip() for line in extra_lines)
    if master_title:
        lines.append(f"From the full story: {master_title.strip()}")
    if fiction_label:
        lines.append("Original fiction.")
    if creator_note.strip():
        lines.append(creator_note.strip())
    return Seo(
        title=title,
        description="\n".join(line for line in lines if line),
        tags=normalize_tags(seo.tags, keyword),
        hashtags=normalize_hashtags(seo.hashtags, keyword, shorts=True),
        keywords=seo.keywords,
    )


CHAPTER_LIST_PLACEHOLDER = "[[CHAPTERS]]"
_PART_RE = re.compile(r"\s*[\(\[]?\bpart\s*\d+\b[\)\]]?", re.IGNORECASE)
_CHAPTER_LINE_RE = re.compile(r"^\d{1,2}:\d{2}")


def format_timestamp(seconds: float) -> str:
    """`MM:SS` (or `H:MM:SS` from one hour) for a chapter start time."""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def render_chapter_list(chapters: Sequence[Mapping[str, Any]]) -> str:
    """Render `{title, start_s}` mappings as `MM:SS Title` lines; the first entry is always `00:00`."""
    lines = []
    for i, c in enumerate(chapters):
        start = 0.0 if i == 0 else float(c["start_s"])
        lines.append(f"{format_timestamp(start)} {str(c['title']).strip()}")
    return "\n".join(lines)


def fill_chapter_list(description: str, chapters: Sequence[Mapping[str, Any]]) -> str:
    """Replace `CHAPTER_LIST_PLACEHOLDER` in a long-form description with the rendered chapter list."""
    block = render_chapter_list(chapters)
    if CHAPTER_LIST_PLACEHOLDER in description:
        return description.replace(CHAPTER_LIST_PLACEHOLDER, block)
    return f"{description.rstrip()}\n\n{block}"


def finalize_seo_long(
    seo: SeoLong,
    *,
    primary_keyword: str,
    fiction_label: bool,
    creator_note: str = "",
    series: Mapping[str, Any] | None = None,
) -> SeoLong:
    """Apply the long-form metadata rules of spec 9.1 to an LLM-written `SeoLong`.

    Title: no "Part n", at most 100 characters. The channel's keyword only when the writer used it.
    Description: up to 3 summary lines, a blank line, `CHAPTER_LIST_PLACEHOLDER` (filled after rendering,
    see `fill_chapter_list`), a blank line, "Original fiction." when `fiction_label`, the creator note.
    Hashtags: 3-5, never `#Shorts`. Tags: 10-20 and at most 500 characters.

    A series part (`series` = its `series_context.json`) is titled "<series> - Part NN: <title>" (the model's
    title shortened to fit 100 characters) and its summary ends with "Part N of M." and the end-card line.
    """
    keyword = used_keyword(primary_keyword, seo)
    title = _PART_RE.sub("", seo.title).strip()[:100].rstrip()
    if series and series.get("title"):
        head = str(series["title"]).strip()
        title = f"{head}: {title}"[:100].rstrip() if len(head) + 2 + len(title) <= 100 else head[:100]
    summary = [
        ln.strip()
        for ln in seo.description.splitlines()
        if ln.strip()
        and not ln.strip().startswith("#")
        and not _CHAPTER_LINE_RE.match(ln.strip())
        and CHAPTER_LIST_PLACEHOLDER not in ln
        and ln.strip().lower().rstrip(".") != "original fiction"
    ][:3]
    if not summary:
        summary = [f"An original {keyword or 'story'} narrated in chapters."]
    if series and series.get("part_n"):
        summary.append(f"Part {series['part_n']} of {series.get('parts_total', series['part_n'])}.")
        if str(series.get("end_card", "")).strip():
            summary.append(str(series["end_card"]).strip())
    tail = ["Original fiction."] if fiction_label else []
    if creator_note.strip():
        tail.append(creator_note.strip())
    blocks = ["\n".join(summary), CHAPTER_LIST_PLACEHOLDER]
    if tail:
        blocks.append("\n".join(tail))
    return SeoLong(
        title=title,
        description="\n\n".join(blocks),
        tags=normalize_tags(seo.tags, keyword),
        hashtags=normalize_hashtags(seo.hashtags, keyword, shorts=False),
        keywords=seo.keywords,
        chapter_titles=seo.chapter_titles,
    )
