"""T12 footage that fits and stays small: 03-01 (bytes per Short), 03-06 (cache cap), 03-03 + 08b-05 (fit)."""

from __future__ import annotations

import json
import statistics
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ns_studio.media.clips import ClipCache, Searcher, assign_clips
from tests import footage_replay as fr
from tests.helpers import make_ctx

SHORT_TARGET_BYTES = 400 * fr.MB


def _events(ctx) -> list[dict]:
    return [json.loads(line) for f in sorted(ctx.paths.logs.glob("studio-*.jsonl"))
            for line in f.read_text(encoding="utf-8").splitlines()]


def _replay(tmp_home: Path, *, fit: bool = True, **cache_kw):
    """The 88-shot plan through `assign_clips` as the clips stage calls it (with the fit matching on)."""
    from ns_studio.media.footage_fit import FitScorer

    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src], log=ctx.log, **cache_kw)
    slots = fr.slots_88()
    cache.total = len(slots)
    shots = assign_clips(
        beats=fr.beats(), slots=slots, searcher=Searcher([src]), cache=cache, blocked=set(), seed=7,
        wanted="portrait", extra_keywords=["horror story"], label="s1",
        scorer=FitScorer(ctx.services.embed, ctx.db, ctx.log) if fit else None,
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


@pytest.mark.parametrize("limit_mb", [None, 40])
def test_the_final_gate_passes_shared_clips_and_warns_only_of_footage_seen_twice(tmp_home: Path, limit_mb):
    from ns_studio.policy.final_checks import ClipReuse

    kw = {} if limit_mb is None else {"budget_bytes": limit_mb * fr.MB}
    ctx, _src, _cache, _slots, shots = _replay(tmp_home, **kw)
    ctx.write_json("clips/shots.json", {"s1": {"total_s": 1.0, "shots": [s.to_json() for s in shots]}})
    res = ClipReuse().run(ctx)
    assert res.passed, res.detail
    assert ("NS-W405" in res.detail) == (limit_mb is not None)


def test_a_blocked_clip_taken_at_the_data_limit_is_marked_as_reused(tmp_home: Path):
    """The search finds nothing and the cache holds only a clip the rules block: the gate must be told."""
    from ns_studio.media.clips import select_for_beat
    from ns_studio.media.footage import Sections
    from ns_studio.media.shotplan import ShotSlot

    class Nothing(fr.ReplaySource):
        def search(self, *a, **k):
            return []

    ctx = make_ctx(tmp_home)
    cache = ClipCache(ctx.db, ctx.paths, [fr.ReplaySource()], log=ctx.log, budget_bytes=0)
    have = cache.sources["pixabay"].search(fr.PHRASES[0][0], orientation="portrait")[0]
    cache.ensure(have, ["x"])
    key = (have.source, have.id)
    relaxed: set[tuple[str, str]] = set()
    picks = select_for_beat(
        Searcher([Nothing()]), ["x"], "", [ShotSlot(0, 0.0, 2.0)], used=set(), blocked={key},
        wanted=have.orientation, relaxed=relaxed,
        policy=cache.policy(fit=None, seed=1, sections=Sections()),
    )
    assert [(c.source, c.id) for c, _k in picks] == [key] and relaxed == {key}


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
    assert row is not None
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
    assert row is not None
    assert len(src.downloads) == 1 and row["title"] == cand.title and row["tags"] and row["size_bytes"]
    assert row["last_used_at"] and json.loads(row["keywords"]) == ["a", "b"]


# ---- 03-06: the clip cache has a size limit ---------------------------------------------------------------


def _file(ctx, cache: ClipCache, name: str, mb: int, *, used: str, source: str = "stub"):
    """A cached clip of `mb` MB last used at `used` (ISO day)."""
    path = cache.path_for(source, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (mb << 20))
    ctx.db.execute(
        "insert or replace into clips(source, clip_id, url, license, width, height, duration, local_path,"
        " fetched_at, keywords, size_bytes, last_used_at) values (?,?,?,?,?,?,?,?,?,?,?,?)",
        (source, name, "u", "l", 1080, 1920, 10.0, str(path), used + "T00:00:00+00:00", "[]", mb << 20,
         used + "T00:00:00+00:00"),
    )
    return path


def _cache_with_cap(ctx, cap_mb: float, **kw) -> ClipCache:
    from ns_studio.media.footage import FootageLimits

    return ClipCache(ctx.db, ctx.paths, [], log=ctx.log, limits=FootageLimits(cache_cap_mb=cap_mb, **kw),
                     now=lambda: datetime(2026, 12, 16, tzinfo=UTC))


def _job_with_shots(ctx, job: str, paths: list[Path], *, finished: bool) -> None:
    d = ctx.paths.job_dir(job)
    (d / "clips").mkdir(parents=True, exist_ok=True)
    shots = [{"source": "stub", "clip_id": p.stem, "path": str(p), "start": 0, "end": 2} for p in paths]
    (d / "clips" / "shots.json").write_text(json.dumps({"s1": {"shots": shots}}), encoding="utf-8")
    state = {"clips": {"status": "done"}}
    if finished:
        state["outbox"] = {"status": "done"}
    (d / "stage_state.json").write_text(json.dumps(state), encoding="utf-8")


def test_a_cache_over_its_cap_drops_the_least_recently_used_files_first(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    cache = _cache_with_cap(ctx, 25)
    old, mid, new = (_file(ctx, cache, n, 10, used=d) for n, d in
                     (("old", "2026-10-01"), ("mid", "2026-11-01"), ("new", "2026-12-01")))
    assert cache.evict_to_cap() == 1  # 30 MB held, cap 25: the oldest goes, 20 MB are left
    assert not old.exists() and mid.exists() and new.exists()
    row = ctx.db.one("select local_path from clips where clip_id='old'")
    assert row is not None and row["local_path"] is None  # the row stays: usage history points at it
    assert cache.evict_to_cap() == 0  # under the cap: nothing more


def test_a_file_an_unfinished_job_uses_is_never_deleted_a_finished_jobs_file_may_be(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    cache = _cache_with_cap(ctx, 5)
    waiting = _file(ctx, cache, "waiting", 10, used="2026-09-01")
    done = _file(ctx, cache, "done", 10, used="2026-09-02")
    _job_with_shots(ctx, "job-unfinished", [waiting], finished=False)
    _job_with_shots(ctx, "job-finished", [done], finished=True)
    assert cache.evict_to_cap() == 1
    assert waiting.exists() and not done.exists()
    assert cache.evict_to_cap() == 0  # still over its cap, and says so rather than touch the protected file
    assert any(e["event"] == "clip_cache_over_cap" for e in _events(ctx))


def test_files_this_run_uses_and_files_used_within_the_grace_hours_stay(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    cache = _cache_with_cap(ctx, 1, evict_grace_hours=24)
    mine = _file(ctx, cache, "mine", 5, used="2026-09-01")
    recent = _file(ctx, cache, "recent", 5, used="2026-12-15")  # 'now' is 2026-12-16 00:00: 24 h ago
    stale = _file(ctx, cache, "stale", 5, used="2026-12-14")
    cache.touched.add(mine)
    assert cache.evict_to_cap() == 1
    assert mine.exists() and recent.exists() and not stale.exists()


def test_the_expiry_after_90_days_also_spares_a_file_an_unfinished_job_uses(tmp_home: Path):
    ctx = make_ctx(tmp_home)
    cache = _cache_with_cap(ctx, 1000)
    kept = _file(ctx, cache, "kept", 1, used="2026-07-01")
    gone = _file(ctx, cache, "gone", 1, used="2026-07-02")
    _job_with_shots(ctx, "job-unfinished", [kept], finished=False)
    assert cache.tidy() == 1
    assert kept.exists() and not gone.exists()


def test_the_clips_stage_tidies_the_cache_before_it_downloads(tmp_home: Path):
    from ns_studio.media.clips import ClipsStage
    from tests.test_clips import _prepare_job

    ctx = make_ctx(tmp_home)
    ctx.paths.config.mkdir(parents=True, exist_ok=True)
    owner = ctx.paths.config / "footage_limits.yaml"
    owner.write_text("cache_cap_mb: 3\nevict_grace_hours: 0\n", encoding="utf-8")
    cache = ClipCache(ctx.db, ctx.paths, [])
    old = _file(ctx, cache, "old", 5, used="2026-10-01")
    _prepare_job(ctx)
    ClipsStage().run(ctx)
    assert not old.exists()


# ---- 03-03 + 08b-05: footage that fits the narration ------------------------------------------------------


def _about(beat: dict, tags: tuple[str, ...]) -> bool:
    from ns_studio.media.footage_fit import words_of

    return bool(words_of(" ".join(beat["keywords"])) & words_of(" ".join(tags)))


def _fit_rate(ctx, shots, beats_) -> float:
    """Share of shots whose clip's tags (as the cache stored them) carry a word of the beat's keywords."""
    rows = ctx.db.query("select clip_id, tags from clips")
    tags = {r["clip_id"]: tuple(json.loads(r["tags"])) for r in rows}
    return sum(_about(beats_[s.beat], tags[s.clip_id]) for s in shots) / len(shots)


def test_footage_is_matched_to_the_beat_by_what_the_site_says_about_it(tmp_path: Path, monkeypatch):
    from ns_studio.media.footage import FootageLimits

    beats_ = fr.beats()
    # before: the site's order, a clip of its own per shot (what rc8 did); two homes so that no clip of the
    # first run is in the cache of the second
    monkeypatch.setenv("NIGHTSHIFT_HOME", str(tmp_path / "before"))
    ctx0, _s, _c, _sl, before = _replay(
        tmp_path, fit=False, limits=FootageLimits(max_uses_per_clip=1, size_weight=0.0))
    monkeypatch.setenv("NIGHTSHIFT_HOME", str(tmp_path / "after"))
    ctx, _s, cache, _sl, after = _replay(tmp_path)
    old_rate, new_rate = _fit_rate(ctx0, before, beats_), _fit_rate(ctx, after, beats_)
    print(f"FIT before={old_rate:.2f} after={new_rate:.2f} bytes_after={cache.bytes / fr.MB:.1f} MB")
    assert new_rate >= 0.9 and new_rate >= old_rate + 0.25
    assert cache.bytes < SHORT_TARGET_BYTES


def test_words_alone_match_when_the_embedding_service_is_down_and_the_job_says_so(tmp_home: Path):
    from ns_common.errors import NsError
    from ns_studio.media.footage_fit import FitScorer

    class Down:
        def embed(self, texts):
            raise NsError("NS-E316", "embed: connection refused")

        def health(self):
            return False

    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src], log=ctx.log)
    shots = assign_clips(
        beats=fr.beats(), slots=fr.slots_88(), searcher=Searcher([src]), cache=cache, blocked=set(), seed=7,
        wanted="portrait", extra_keywords=["horror story"], label="s1",
        scorer=FitScorer(Down(), ctx.db, ctx.log),
    )
    assert len(shots) == 88 and _fit_rate(ctx, shots, fr.beats()) >= 0.9
    said = [e for e in _events(ctx) if e["event"] == "clip_fit_words_only"]
    assert len(said) == 1 and said[0]["level"] == "WARN"


def test_the_vector_of_a_downloaded_clip_is_stored_and_a_cached_clip_is_matched_without_the_service(
    tmp_home: Path,
):
    from ns_common.embed_client import FakeEmbed, from_blob
    from ns_studio.media.footage_fit import FitScorer

    ctx = make_ctx(tmp_home)
    src = fr.ReplaySource()
    cache = ClipCache(ctx.db, ctx.paths, [src], log=ctx.log)
    shots = assign_clips(
        beats=fr.beats()[:2], slots=[s for s in fr.slots_88() if s.beat < 2], searcher=Searcher([src]),
        cache=cache, blocked=set(), seed=7, wanted="portrait", label="s1",
        scorer=FitScorer(FakeEmbed(), ctx.db, ctx.log),
    )
    rows = ctx.db.query("select clip_id, embedding, tags from clips")
    assert rows and all(r["embedding"] and len(from_blob(r["embedding"])) == 256 for r in rows)
    assert {s.clip_id for s in shots} == {r["clip_id"] for r in rows}

    class Counting(FakeEmbed):
        calls = 0

        def embed(self, texts):
            Counting.calls += len(texts)
            return super().embed(texts)

    scorer = FitScorer(Counting(), ctx.db, ctx.log)
    cached = cache.cached_candidates("portrait")
    scorer.prepare(cached)
    assert cached and Counting.calls == 0  # every vector came from the table
