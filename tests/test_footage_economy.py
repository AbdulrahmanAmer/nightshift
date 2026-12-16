"""T12 footage that fits and stays small: 03-01 (bytes per Short), 03-06 (cache cap), 03-03 + 08b-05 (fit)."""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from ns_studio.media.clips import ClipCache, Searcher, assign_clips
from tests import footage_replay as fr
from tests.helpers import make_ctx

SHORT_TARGET_BYTES = 400 * fr.MB


def _events(ctx) -> list[dict]:
    return [json.loads(line) for f in sorted(ctx.paths.logs.glob("studio-*.jsonl"))
            for line in f.read_text(encoding="utf-8").splitlines()]


def _replay(tmp_home: Path, **cache_kw):
    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src], log=ctx.log, **cache_kw)
    slots = fr.slots_88()
    cache.total = len(slots)
    shots = assign_clips(
        beats=fr.beats(), slots=slots, searcher=Searcher([src]), cache=cache, blocked=set(), seed=7,
        wanted="portrait", extra_keywords=["horror story"], label="s1",
    )
    return ctx, src, cache, slots, shots


def test_the_replay_is_a_realistic_88_shot_short(tmp_home: Path):
    sizes = [int(h["videos"]["small"]["size"]) / fr.MB for a, b in fr.PHRASES for k in (a, b)
             for h in fr.answer(k)["hits"]]
    assert len(fr.slots_88()) == 88
    assert 7 <= statistics.median(sizes) <= 13 and 10 <= statistics.mean(sizes) <= 20  # rc8: 9.7 and 14 MB


def test_an_88_shot_short_downloads_under_400_mb(tmp_home: Path):
    _ctx, src, cache, slots, shots = _replay(tmp_home)
    print(f"REPLAY files={len(src.downloads)} bytes={cache.bytes} mb={cache.bytes / fr.MB:.1f}")
    assert len(shots) == len(slots) == 88
    assert cache.bytes < SHORT_TARGET_BYTES


def test_one_clip_fills_several_shots_with_parts_that_do_not_overlap(tmp_home: Path):
    _ctx, src, cache, slots, shots = _replay(tmp_home)
    by_clip: dict[str, list] = {}
    for sh in shots:
        by_clip.setdefault(sh.clip_id, []).append(sh)
    assert len(by_clip) < len(shots) / 2  # 88 shots from fewer than 44 files
    assert any(len(v) > 1 for v in by_clip.values())
    assert max(len(v) for v in by_clip.values()) <= 4  # max_uses_per_clip
    for clip_id, uses in by_clip.items():
        parts = sorted((u.ss, u.ss + u.length) for u in uses)
        gaps = [b0 - a1 for (_a0, a1), (b0, _b1) in zip(parts, parts[1:], strict=False)]
        assert all(g >= -1e-6 for g in gaps), clip_id
        assert parts[0][0] >= 0 and all(p[1] <= src.durations[clip_id] for p in parts), clip_id


def test_at_the_data_limit_the_job_reuses_its_clips_says_so_and_never_fails(tmp_home: Path):
    limit = 40 * fr.MB
    ctx, src, cache, slots, shots = _replay(tmp_home, budget_bytes=limit)
    assert len(shots) == 88 and cache.over_budget == 0
    assert cache.bytes <= limit and cache.limit_reuses > 0
    reached = [e for e in _events(ctx) if e["event"] == "footage_budget_reached"]
    assert reached and reached[0]["level"] == "WARN" and reached[0]["data"]["limit_mb"] == 40.0


def test_without_any_clip_to_reuse_one_more_comes_over_the_limit_rather_than_fail(tmp_home: Path):
    ctx, src, cache, slots, shots = _replay(tmp_home, budget_bytes=1)
    assert len(shots) == 88 and cache.over_budget > 0
    assert any(e["event"] == "footage_budget_exceeded" for e in _events(ctx))


def test_a_redo_counts_what_the_earlier_runs_cost(tmp_home: Path):
    ctx, src, cache, slots, shots = _replay(tmp_home, budget_bytes=200 * fr.MB, spent_before=200 * fr.MB)
    assert len(shots) == 88 and cache.limit_reuses + cache.over_budget > 0
    assert cache.budget_left() == 0


# ---- the numbers are config -------------------------------------------------------------------------------


def test_limits_come_from_the_shipped_file_and_the_owner_may_change_single_values(tmp_home: Path):
    from ns_common.paths import Paths
    from ns_studio.media.footage import FootageLimits, load_limits

    paths = Paths.from_env()
    shipped, problem = load_limits(paths)
    assert problem is None and shipped == FootageLimits()
    assert shipped.job_budget_mb == 400 and shipped.cache_cap_mb == 20480 and shipped.max_uses_per_clip == 4
    paths.config.mkdir(parents=True, exist_ok=True)
    owner = paths.config / "footage_limits.yaml"
    owner.write_text("job_budget_mb: 150\ncache_cap_mb: 5000\n", encoding="utf-8")
    mine, problem = load_limits(paths)
    assert problem is None and mine.job_budget_mb == 150 and mine.cache_cap_mb == 5000
    assert mine.long_job_budget_mb == shipped.long_job_budget_mb  # a value left out keeps the shipped number


def test_a_broken_owner_file_never_stops_a_video(tmp_home: Path):
    from ns_common.paths import Paths
    from ns_studio.media.footage import FootageLimits, load_limits

    paths = Paths.from_env()
    paths.config.mkdir(parents=True, exist_ok=True)
    for bad in ("job_budget_mb: lots\n", "no_such_limit: 3\n", "- a\n- b\n", "job_budget_mb: [\n"):
        (paths.config / "footage_limits.yaml").write_text(bad, encoding="utf-8")
        limits, problem = load_limits(paths)
        assert limits == FootageLimits() and problem and "footage_limits.yaml" in problem


def test_a_job_gets_its_limit_from_the_config_and_counts_its_earlier_runs(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    ctx.write_json("clips/footage.json", {"runs": [{"bytes": 100 * fr.MB}, {"bytes": 50 * fr.MB}]})
    short = ClipCache.for_job(ctx)
    assert short.budget_bytes == 400 * fr.MB and short.spent_before == 150 * fr.MB
    assert short.budget_left() == 250 * fr.MB
    assert ClipCache.for_job(ctx, long=True).budget_bytes == 1200 * fr.MB


# ---- ranking by size (03-01 b) ----------------------------------------------------------------------------


def _cand(cid: str, *, size_mb: float, dur: float = 20.0, tags=("x",), **kw):
    from ns_studio.media.clip_sources import ClipCandidate

    return ClipCandidate("stub", cid, f"https://x/{cid}", "u", 1080, 1920, dur, tuple(tags), "", "t",
                         size=int(size_mb * fr.MB), **kw)


def _policy(**kw):
    from ns_studio.media.footage import PickPolicy

    return PickPolicy(max_uses=4, **kw)


def test_the_same_footage_in_a_smaller_file_wins(tmp_home: Path):
    from ns_studio.media.clips import pick_for_slots
    from ns_studio.media.shotplan import ShotSlot

    big, small = _cand("big", size_mb=60), _cand("small", size_mb=6)
    got = pick_for_slots([big, small], [ShotSlot(0, 0, 2)], used=set(), blocked=set(), dark=False,
                         policy=_policy())
    assert [c.id for c in got or []] == ["small"]
    # without a policy the site's order decides, as before
    old = pick_for_slots([big, small], [ShotSlot(0, 0, 2)], used=set(), blocked=set(), dark=False)
    assert [c.id for c in old or []] == ["big"]


def test_a_file_already_in_the_cache_costs_nothing_and_flagged_clips_come_last(tmp_home: Path):
    from ns_studio.media.clips import pick_for_slots
    from ns_studio.media.shotplan import ShotSlot

    cheap, cached, flagged = _cand("cheap", size_mb=5), _cand("cached", size_mb=50), _cand(
        "flagged", size_mb=1, low_quality=True)
    pol = _policy(on_disk=lambda c: c.id == "cached")
    got = pick_for_slots([flagged, cheap, cached], [ShotSlot(0, 0, 2)], used=set(), blocked=set(), dark=False,
                         policy=pol)
    assert [c.id for c in got or []] == ["cached"]
    got = pick_for_slots([flagged, cheap], [ShotSlot(0, 0, 2)], used=set(), blocked=set(), dark=False,
                         policy=_policy())
    assert [c.id for c in got or []] == ["cheap"]


def test_pixabay_hits_carry_their_announced_size_and_quality_flag():
    from ns_studio.media.clip_sources import parse_pixabay

    data = fr.answer("window rain night")
    got = parse_pixabay(data, "landscape")
    by_id = {str(h["id"]): h for h in data["hits"]}
    assert got and all(c.size == int(by_id[c.id]["videos"]["small"]["size"]) > 0 for c in got)
    assert {c.low_quality for c in got} == {True, False}


# ---- 08b-05: the cache stores what the site says, not only the query --------------------------------------


def test_a_cached_clip_stores_its_title_tags_size_and_last_use(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src])
    cand = Searcher([src]).search("hang shadow stain", "portrait")[0]
    path = cache.ensure(cand, ["hang shadow stain"])
    row = ctx.db.one("select * from clips where clip_id=?", (cand.id,))
    assert row["title"] == cand.title and json.loads(row["tags"]) == list(cand.tags)
    assert row["size_bytes"] == path.stat().st_size and row["last_used_at"]
    assert json.loads(row["keywords"]) == ["hang shadow stain"]


def test_a_row_made_before_the_content_columns_is_filled_in_when_it_is_used_again(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src])
    cand = Searcher([src]).search("hang shadow stain", "portrait")[0]
    cache.ensure(cand, ["a"])
    ctx.db.execute("update clips set title=NULL, tags=NULL, size_bytes=NULL, last_used_at=NULL")
    cache.ensure(cand, ["b"])  # a hit: no download
    row = ctx.db.one("select * from clips where clip_id=?", (cand.id,))
    assert len(src.downloads) == 1 and row["title"] == cand.title and row["tags"] and row["size_bytes"]
    assert row["last_used_at"] and json.loads(row["keywords"]) == ["a", "b"]
