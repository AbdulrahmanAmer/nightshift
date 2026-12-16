"""08b-01: an approved idea reaches the story with the setting, protagonist and keywords it was saved with."""

from __future__ import annotations

import json
from pathlib import Path

import ns_studio.text.stages_shorts as S
from tests.helpers import make_ctx

_BASE = (
    "insert into ideas(channel, premise, twist, created_at, status{cols}) values (?,?,?,?,'approved'{marks})"
)


def _bank(ctx, **fields):
    names = "".join(f", {k}" for k in fields)
    marks = "".join(", ?" for _ in fields)
    ctx.db.execute(
        _BASE.format(cols=names, marks=marks),
        (ctx.channel.slug, "A keeper hears knocking.", "It is the tide.", "2026-11-01", *fields.values()),
    )


def test_banked_idea_carries_the_saved_fields(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    _bank(
        ctx, setting="a fog-bound lighthouse", protagonist="Mara", keywords=json.dumps(["fog", "tide"]),
        why_chapters="each night closer",
    )
    idea = S.banked_idea(ctx, S._banked_row(ctx))
    assert idea["setting"] == "a fog-bound lighthouse" and idea["protagonist"] == "Mara"
    assert idea["keywords"] == ["fog", "tide"] and idea["why_chapters"] == "each night closer"


def test_an_idea_approved_before_the_fields_existed_still_works(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    _bank(ctx)  # none of the new columns set: NULL, as in every row made before them
    idea = S.banked_idea(ctx, S._banked_row(ctx))
    assert idea["premise"] == "A keeper hears knocking."
    assert idea["setting"] == "" and idea["protagonist"] == ""
    assert idea["keywords"] == (list(ctx.channel.seed_keywords[:3]) or ["story"])


def test_drawing_and_setting_aside_stamp_updated_at(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    _bank(ctx)
    drawn = S.draw_banked_idea(ctx)
    assert drawn is not None
    row = ctx.db.one("select status, updated_at from ideas")
    assert row["status"] == "used" and row["updated_at"]
    ctx.db.execute("update ideas set status='approved', updated_at=NULL")
    S.set_idea_aside(ctx, ctx.db.one("select * from ideas"), "minors; a sentence")
    row = ctx.db.one("select status, updated_at from ideas")
    assert row["status"] == "new" and row["updated_at"]
