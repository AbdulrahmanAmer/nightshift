"""These channels tell fiction: invented names are allowed, and a channel's keyword is offered to a
title, never forced on one (2026-11-12: "Haunted House: ..." on a story set
on a ferry, then refused as dishonest)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ns_common.models import ChapterTitle, Seo, SeoLong
from ns_studio.policy import text_checks as tc
from ns_studio.text.seo import finalize_seo, finalize_seo_long
from tests.helpers import make_ctx


def names(text: str) -> list[tuple[str, str]]:
    """What the installed name finder really answered for an invented story."""
    return [(n, "PERSON") for n in ("Daniel Reyes", "Harrow Vale", "Mill Lane", "Ted Bundy") if n in text]


def entities(tmp_home: Path, text: str):
    ctx = make_ctx(tmp_home)
    ctx.write_json("story.json", {"text": text})
    return tc.RealEntities(ner=names).run(ctx)


def test_invented_people_and_places_are_allowed(tmp_home: Path):
    found = entities(tmp_home, "Daniel Reyes left Harrow Vale and drove down Mill Lane.")
    assert found.passed, found.detail


def test_a_real_person_on_the_list_is_still_refused(tmp_home: Path):
    assert not entities(tmp_home, "The man at the door was Ted Bundy.").passed


@pytest.mark.parametrize("text", ["We rode a boat down the Amazon.", "A titanic wave hit the pier.",
                                  "Columbine grew along the fence.", "I searched Google for her name."])
def test_everyday_words_are_not_real_events(tmp_home: Path, text: str):
    assert entities(tmp_home, text).passed


def ferry(**kw) -> dict:
    return {"title": "The Last Ferry Had One Passenger Too Many", "description": "A ferry. A count.",
            "tags": ["ferry story", "night crossing"], "hashtags": ["#ferry"], "keywords": ["ferry"], **kw}


def test_a_keyword_the_story_does_not_use_stays_out_of_its_metadata():
    short = finalize_seo(Seo(**ferry()), primary_keyword="haunted house", fiction_label=True, part_n=None,
                         parts_total=1)
    raw = SeoLong(**ferry(), chapter_titles=[ChapterTitle(n=1, title="One")])
    full = finalize_seo_long(raw, primary_keyword="haunted house", fiction_label=True)
    for out in (short, full):
        assert out.title == "The Last Ferry Had One Passenger Too Many"
        assert "haunted" not in " ".join([*out.tags, *out.hashtags]).lower()
        assert len(out.tags) >= 10 and len(out.hashtags) >= 3


def test_a_keyword_the_writer_chose_leads_the_tags():
    out = finalize_seo(Seo(**ferry(title="The Haunted House on Pier Nine")), primary_keyword="haunted house",
                       fiction_label=True, part_n=None, parts_total=1)
    assert out.title == "The Haunted House on Pier Nine" and out.tags[0] == "haunted house"
