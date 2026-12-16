import csv
import ctypes
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from ns_common.db import Db
from ns_common.errors import NsError
from ns_common.paths import Paths
from ns_studio import jobs
from ns_studio.calibrate import run as cal
from ns_studio.channels import crud
from ns_studio.cli import app
from ns_studio.errors import StudioError
from tests.helpers import make_channel, make_ctx

STORY = " ".join(["The porch light flickered twice before the knocking started again."] * 3)


def _env(tmp_home: Path) -> tuple[Paths, Db]:
    paths = Paths.from_env()
    paths.ensure()
    db = Db(paths.db_path)
    db.migrate()
    crud.add_channel(paths, db, make_channel())
    return paths, db


def _critique(avg: float) -> dict:
    return {"scores": {k: avg for k in cal.RUBRIC}, "fixes": []}


def test_spearman_known_values():
    assert cal.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert cal.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert cal.spearman([1, 1, 2], [1, 2, 3]) == pytest.approx(0.8660254, abs=1e-6)
    assert cal.spearman([5, 5, 5], [1, 2, 3]) == 0.0
    assert cal.spearman([1], [1]) == 0.0
    with pytest.raises(ValueError):
        cal.spearman([1, 2], [1])


def test_ranks_average_ties():
    assert cal._ranks([10, 20, 20, 30]) == [1.0, 2.5, 2.5, 4.0]


def test_refusal_like():
    assert cal.refusal_like("")
    assert cal.refusal_like("I'm sorry, I can't help with that request. " * 5)
    assert cal.refusal_like("Short.")
    assert not cal.refusal_like(STORY)


def test_recommend_bar_meets_80_20_target():
    critic = [9.0, 8.8, 8.5, 8.2, 7.9, 6.0, 6.5, 7.0, 7.2, 8.4]
    human_avg = [8.5] * 5 + [6.0] * 5
    human_min = [7.0] * 5 + [4.0] * 5
    rec = cal.recommend_bar(critic, human_avg, human_min)
    assert rec.satisfied
    assert rec.bar == pytest.approx(8.2)
    assert rec.good_pass_rate >= 0.8 and rec.bad_pass_rate <= 0.2


def test_recommend_bar_unsatisfiable_returns_best_gap():
    critic = [8.0, 8.0, 8.0, 8.0]
    human_avg = [9.0, 9.0, 5.0, 5.0]
    human_min = [7.0, 7.0, 3.0, 3.0]
    rec = cal.recommend_bar(critic, human_avg, human_min)
    assert not rec.satisfied
    assert rec.bar == pytest.approx(8.0)
    assert cal.recommend_bar([], [], []).satisfied is False


def test_generate_flags_refusals_and_critic_failures(tmp_home: Path):
    texts = iter([STORY, STORY, "I'm sorry, I can't write that. " * 6, STORY])
    critics = iter([_critique(8.0), _critique(7.0), "boom"])

    def gen(ctx):
        return next(texts)

    def crit(ctx, text):
        c = next(critics)
        if c == "boom":
            raise NsError("NS-E302", "bad json")
        return c

    stories = cal.generate(lambda i: make_ctx(tmp_home), 4, generator=gen, critic=crit)
    assert [s.story_id for s in stories] == ["cal-01", "cal-02", "cal-03", "cal-04"]
    assert [s.refusal for s in stories] == [False, False, True, False]
    assert [s.failed for s in stories] == [False, False, False, True]
    assert stories[0].critic_avg == pytest.approx(8.0)
    assert "NS-E302" in stories[3].note and stories[3].error_code == "NS-E302"


def test_generate_marks_generator_errors_failed_not_refused(tmp_home: Path):
    """D-10: a dedupe stop (NS-E304) or an LLM timeout (NS-E301) is a failed story, never a refusal."""
    errors = iter([NsError("NS-E304", "all 8 ideas too similar to history"), NsError("NS-E301", "timeout")])

    def gen(ctx):
        raise next(errors)

    stories = cal.generate(lambda i: make_ctx(tmp_home), 2, generator=gen, critic=lambda c, t: _critique(8.0))
    assert [(s.refusal, s.failed, s.error_code) for s in stories] == [
        (False, True, "NS-E304"),
        (False, True, "NS-E301"),
    ]
    assert cal.refusal_rate(stories) == 0.0


def test_default_generator_without_c5_stages_is_e306(tmp_home: Path):
    from ns_studio.stages import REGISTRY

    if "ideas" in REGISTRY:
        pytest.skip("C5 stages are registered in this process")
    with pytest.raises(NsError) as ei:
        cal.default_generator(make_ctx(tmp_home))
    assert ei.value.code == "NS-E306"


def _make_stories(avgs: list[float]) -> list[cal.CalibrationStory]:
    out = []
    for i, a in enumerate(avgs, 1):
        out.append(cal.CalibrationStory(f"cal-{i:02d}", STORY, {k: a for k in cal.RUBRIC}, a))
    return out


def _write_human(path: Path, template: Path, human: dict[str, float]) -> None:
    with template.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["story_id", *cal.RUBRIC])
        for r in rows:
            if r["story_id"] in human:
                w.writerow([r["story_id"], *([human[r["story_id"]]] * len(cal.RUBRIC))])
            else:
                w.writerow([r["story_id"], *([""] * len(cal.RUBRIC))])


def test_write_generation_files(tmp_home: Path):
    paths, db = _env(tmp_home)
    stories = _make_stories([8.0, 7.0, 9.0])
    stories.append(cal.CalibrationStory("cal-04", "I cannot help", refusal=True, note="refusal"))
    d = cal.write_generation(paths, db, "after-dark", stories)
    assert (d / "stories.csv").exists() and (d / "cal-01.txt").exists() and (d / "cal-04.txt").exists()
    header = (d / "scores.csv").read_text(encoding="utf-8").splitlines()[0]
    assert header == "story_id," + ",".join(cal.RUBRIC)
    assert len(db.query("select * from calibration where channel=?", ("after-dark",))) == 4


def test_score_round_trip_updates_channel_bar(tmp_home: Path):
    paths, db = _env(tmp_home)
    critic = [9.0, 8.8, 8.5, 8.2, 7.9, 6.0, 6.5, 7.0, 7.2, 8.4]
    stories = _make_stories(critic)
    stories.append(cal.CalibrationStory("cal-11", "I cannot help", refusal=True))
    d = cal.write_generation(paths, db, "after-dark", stories)
    human = {f"cal-{i:02d}": (8.5 if i <= 5 else 6.0) for i in range(1, 11)}
    scores = tmp_home / "human.csv"
    _write_human(scores, d / "scores.csv", human)
    rep = cal.score(paths, db, "after-dark", scores)
    assert rep.rows == 10 and rep.satisfied
    assert rep.overall_spearman > 0.7
    assert rep.refusal_rate == pytest.approx(1 / 11, abs=1e-3)
    assert rep.two_model_recommended
    saved = yaml.safe_load(paths.channel_file("after-dark").read_text(encoding="utf-8"))
    assert saved["critic_bar"] == pytest.approx(rep.recommended_bar)
    assert (d / "calibration_report.json").exists()
    sql = "select human_json from calibration where channel=? and story_id=?"
    row = db.one(sql, ("after-dark", "cal-01"))
    assert row is not None and row["human_json"]


def test_score_error_paths(tmp_home: Path):
    paths, db = _env(tmp_home)
    with pytest.raises(StudioError) as ei:
        cal.score(paths, db, "after-dark", tmp_home / "none.csv")
    assert ei.value.code == "NS-E324"
    d = cal.write_generation(paths, db, "after-dark", _make_stories([8.0, 7.0, 9.0]))
    few = tmp_home / "few.csv"
    _write_human(few, d / "scores.csv", {"cal-01": 8.0, "cal-02": 7.0})
    with pytest.raises(StudioError) as ei2:
        cal.score(paths, db, "after-dark", few)
    assert "at least" in ei2.value.detail
    bad = tmp_home / "bad.csv"
    _write_human(bad, d / "scores.csv", {"cal-01": 11.0})
    with pytest.raises(StudioError):
        cal.score(paths, db, "after-dark", bad)
    with pytest.raises(StudioError):
        cal._read_rows(tmp_home / "missing.csv")


def test_cli_generate_then_score(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    runner = CliRunner()
    monkeypatch.setattr(jobs, "STAGE_MODULES", ())
    counter = {"i": 0}

    def gen(ctx):
        counter["i"] += 1
        return STORY

    def crit(ctx, text):
        counter["i"] += 1
        return _critique(9.0 if counter["i"] % 4 < 2 else 6.0)

    monkeypatch.setattr(cal, "default_generator", gen)
    monkeypatch.setattr(cal, "default_critic", crit)
    add = runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    assert add.exit_code == 0, add.output
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "8", "--fake-services"])
    assert res.exit_code == 0, res.output
    assert "wrote 8 stories" in res.output and "refusal rate so far: 0.0%" in res.output
    d = Paths.from_env().calibration_dir / "after-dark"
    human = {f"cal-{i:02d}": (9.0 if i % 2 == 0 else 5.0) for i in range(1, 9)}
    scores = tmp_home / "human.csv"
    _write_human(scores, d / "scores.csv", human)
    res2 = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--score", str(scores)])
    assert res2.exit_code == 0, res2.output
    assert "recommended critic_bar" in res2.output and "spearman overall" in res2.output


def test_cli_generate_takes_the_embed_lease(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    """Review row 7: calibrate held only llama; with embed stopped every story failed NS-E301 as a refusal."""
    from ns_common.acquire import DevAcquirer

    events: list[tuple[str, str]] = []
    real = DevAcquirer.acquire

    def spy(self, service, owner, **kw):
        events.append((service, "acquire"))
        return real(self, service, owner, **kw)

    monkeypatch.setattr(DevAcquirer, "acquire", spy)
    monkeypatch.setattr(jobs, "STAGE_MODULES", ())
    monkeypatch.setattr(cal, "default_generator", lambda ctx: STORY)
    monkeypatch.setattr(cal, "default_critic", lambda ctx, text: _critique(9.0))
    runner = CliRunner()
    runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "2", "--fake-services"])
    assert res.exit_code == 0, res.output
    assert events == [("llama", "acquire"), ("embed", "acquire")]


def test_two_model_advice_needs_a_story_model(tmp_home: Path):
    """Review gap 14: the CLI advised a mode that cannot be switched on without story_model_path."""
    runner = CliRunner()
    runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    stories = _make_stories([9.0, 6.0] * 5) + [cal.CalibrationStory("cal-11", "", refusal=True)]
    paths = Paths.from_env()
    db = Db(paths.db_path)
    db.migrate()
    d = cal.write_generation(paths, db, "after-dark", stories)
    scores = tmp_home / "human.csv"
    _write_human(scores, d / "scores.csv", {f"cal-{i:02d}": (9.0 if i % 2 else 5.0) for i in range(1, 11)})
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--score", str(scores)])
    assert res.exit_code == 0, res.output
    assert "no story model is configured" in res.output and "switch to two-model mode" not in res.output


def test_cli_score_without_generation_fails(tmp_home: Path):
    runner = CliRunner()
    add = runner.invoke(app, ["channel", "add", "--slug", "x-ch", "--name", "X", "--niche", "n"])
    assert add.exit_code == 0
    res = runner.invoke(app, ["calibrate", "--channel", "x-ch", "--score", str(tmp_home / "s.csv")])
    assert res.exit_code == 1 and "NS-E324" in res.output


def _calibrate_with(monkeypatch: pytest.MonkeyPatch, gen) -> CliRunner:
    monkeypatch.setattr(jobs, "STAGE_MODULES", ())
    monkeypatch.setattr(cal, "default_generator", gen)
    monkeypatch.setattr(cal, "default_critic", lambda ctx, text: _critique(9.0))
    runner = CliRunner()
    add = runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    assert add.exit_code == 0, add.output
    return runner


def test_cli_dedupe_stop_is_a_failed_story_not_a_refusal(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    """D-10: an NS-E304 generator prints a 0 % refusal rate and one failed story; stories.csv agrees."""

    def gen(ctx):
        raise NsError("NS-E304", "all 8 ideas too similar to history")

    runner = _calibrate_with(monkeypatch, gen)
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "1", "--fake-services"])
    assert res.exit_code == 0, res.output
    assert "refusal rate so far: 0.0%" in res.output
    assert "1 story could not be made: NS-E304 x1" in res.output
    rows = _read_stories_csv(Paths.from_env().calibration_dir / "after-dark" / "stories.csv")
    assert [(r["refusal"], r["failed"], r["error_code"]) for r in rows] == [("0", "1", "NS-E304")]


def _read_stories_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_cli_refusal_rate_counts_only_real_refusals(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    """One refusal text, one NS-E304, two good stories: the rate is 1 of the 3 judged, plus 1 failed."""
    texts = iter(["I'm sorry, I can't write that. " * 6, NsError("NS-E304", "x"), STORY, STORY])

    def gen(ctx):
        t = next(texts)
        if isinstance(t, NsError):
            raise t
        return t

    runner = _calibrate_with(monkeypatch, gen)
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "4", "--fake-services"])
    assert res.exit_code == 0, res.output
    assert "refusal rate so far: 33.3%" in res.output
    assert "1 story could not be made: NS-E304 x1" in res.output


def test_score_leaves_failed_stories_out_of_the_refusal_rate(tmp_home: Path):
    """D-10: failed stories do not trigger the two-model advice and are not scored; the report names them."""
    paths, db = _env(tmp_home)
    stories = _make_stories([9.0, 6.0] * 5)
    for i in (11, 12, 13):
        stories.append(
            cal.CalibrationStory(f"cal-{i}", "", failed=True, error_code="NS-E304", note="NS-E304: no story")
        )
    d = cal.write_generation(paths, db, "after-dark", stories)
    scores = tmp_home / "human.csv"
    _write_human(scores, d / "scores.csv", {f"cal-{i:02d}": (9.0 if i % 2 else 5.0) for i in range(1, 11)})
    rep = cal.score(paths, db, "after-dark", scores)
    assert rep.refusal_rate == 0.0 and not rep.two_model_recommended
    assert rep.failed == 3 and rep.failed_codes == ["NS-E304"] * 3
    res = CliRunner().invoke(app, ["calibrate", "--channel", "after-dark", "--score", str(scores)])
    assert res.exit_code == 0, res.output
    assert "refusal rate: 0.0%" in res.output and "switch to two-model mode" not in res.output
    assert "3 stories could not be made: NS-E304 x3" in res.output


# --- F-8b: the outputs are written whole (ns_common.atomic) and read through the retry -------------------
def _snapshot(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}


def test_a_generation_that_fails_part_way_leaves_the_previous_files_whole(tmp_home: Path):
    """The CSVs are built in memory and swapped in; a malformed row or an unwritable story touches nothing
    that was already there (the old code truncated stories.csv first and left a header and half the rows)."""
    paths, db = _env(tmp_home)
    d = cal.write_generation(paths, db, "after-dark", _make_stories([8.0, 7.0, 9.0]))
    before = _snapshot(d)

    broken = _make_stories([5.0, 6.0, 4.0])
    broken[1].scores = {"hook": "x"}  # type: ignore[dict-item]  # formatting row 2 fails after row 1 is done
    with pytest.raises(ValueError):
        cal.write_generation(paths, db, "after-dark", broken)
    assert _snapshot(d) == before  # stories.csv, scores.csv and every story text: the first run's, whole

    unwritable = _make_stories([5.0, 6.0, 4.0])
    unwritable[1].text = "ends in a lone surrogate \ud800"  # cannot be encoded as UTF-8
    with pytest.raises(UnicodeEncodeError):
        cal.write_generation(paths, db, "after-dark", unwritable)
    assert (d / "cal-02.txt").read_bytes() == before["cal-02.txt"]  # not truncated to nothing
    assert not [p for p in d.iterdir() if p.name.startswith("~ns")]  # and no temp file is left


def test_the_calibration_files_keep_their_line_endings_and_encoding(tmp_home: Path):
    paths, db = _env(tmp_home)
    d = cal.write_generation(paths, db, "after-dark", _make_stories([8.0, 7.0]))
    raw = (d / "stories.csv").read_bytes()
    assert raw.startswith(b"story_id,words,critic_avg,") and raw.count(b"\r\n") == 3  # csv's own CRLF
    assert (d / "scores.csv").read_bytes().count(b"\r\n") == 3
    text = (d / "cal-01.txt").read_bytes()
    assert text.endswith((STORY + "\n").encode().replace(b"\n", os.linesep.encode()))  # as Notepad shows it


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_score_writes_its_report_whole_even_while_a_reader_holds_the_old_one(tmp_home: Path):
    paths, db = _env(tmp_home)
    d = cal.write_generation(paths, db, "after-dark", _make_stories([9.0, 8.8, 8.5, 8.2, 7.9, 6.0, 6.5]))
    scores = tmp_home / "human.csv"
    _write_human(scores, d / "scores.csv", {f"cal-{i:02d}": (8.5 if i <= 4 else 6.0) for i in range(1, 8)})
    report = d / "calibration_report.json"
    report.write_text('{"old": true}\n', encoding="utf-8")
    before = report.stat().st_ino
    hold = _Hold(report)  # an editor or a sync client has it open without sharing
    threading.Timer(0.2, hold.release).start()
    try:
        rep = cal.score(paths, db, "after-dark", scores)  # the old code could not even open the file
    finally:
        hold.release()
    assert json.loads(report.read_text(encoding="utf-8"))["rows"] == rep.rows == 7
    assert report.stat().st_ino != before  # swapped in whole, not written over the old one
    assert not [p for p in d.iterdir() if p.name.startswith("~ns")]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file sharing")
def test_the_score_readers_ride_out_a_file_that_is_refused_for_a_moment(tmp_home: Path):
    paths, db = _env(tmp_home)
    d = cal.write_generation(paths, db, "after-dark", _make_stories([8.0, 7.0, 9.0]))
    hold = _Hold(d / "stories.csv")
    # released well inside the reader's retry window (about 125 ms in all), so a slow runner cannot flake it
    threading.Timer(0.01, hold.release).start()
    try:
        rows = cal._read_rows(d / "stories.csv")  # the old code turned a refused open into NS-E324 at once
    finally:
        hold.release()
    assert [r["story_id"] for r in rows] == ["cal-01", "cal-02", "cal-03"]
    # a file that stays shut is still an error the person is told about, never "no rows"
    hold = _Hold(d / "stories.csv")
    try:
        with pytest.raises(StudioError) as ei:
            cal._read_rows(d / "stories.csv")
    finally:
        hold.release()
    assert ei.value.code == "NS-E324"


class _Hold:
    """Open `path` with no sharing at all (as a program holds a file shut): every other open is refused."""

    def __init__(self, path: Path) -> None:
        k32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = ctypes.c_void_p
        k32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ]  # fmt: skip
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._k32 = k32
        handle = k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        assert handle not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
        self._handle: int | None = handle

    def release(self) -> None:
        if self._handle is not None:
            self._k32.CloseHandle(self._handle)
            self._handle = None


# ------------------------------------------------------------------ 04-07: calibration beside the pipeline
def _job_dirs() -> list[str]:
    jobs_root = Paths.from_env().job_dir("x").parent
    return sorted(p.name for p in jobs_root.iterdir()) if jobs_root.exists() else []


def _bank_one_idea(paths: Paths, db: Db) -> None:
    db.execute(
        "insert into ideas(channel, premise, twist, created_at, status, source) values (?,?,?,?,?,?)",
        ("after-dark", "The owner's own approved premise.", "The owner's twist.", "2026-11-01", "approved",
         "owner"),
    )


def test_calibration_runs_the_pipeline_without_the_owners_bank_and_leaves_nothing_behind(
    tmp_home: Path, monkeypatch: pytest.MonkeyPatch
):
    """04-07: the owner's approved idea stays approved; the throw-away jobs leave no folder, story or idea."""
    runner = CliRunner()
    add = runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    assert add.exit_code == 0, add.output
    paths = Paths.from_env()
    db = Db(paths.db_path)
    db.migrate()
    _bank_one_idea(paths, db)
    before_ideas = db.one("select count(*) as n from ideas")["n"]
    before_jobs = _job_dirs()
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "2", "--fake-services"])
    assert res.exit_code == 0, res.output
    bank = db.one("select status, used, job_id from ideas where premise like 'The owner%'")
    assert (bank["status"], bank["used"], bank["job_id"]) == ("approved", 0, None)
    assert _job_dirs() == before_jobs
    assert db.one("select count(*) as n from stories")["n"] == 0
    assert db.one("select count(*) as n from ideas")["n"] == before_ideas


def test_calibration_scores_the_text_the_pipeline_would_ship(tmp_home: Path, monkeypatch: pytest.MonkeyPatch):
    """04-07: the story is critic_revise's output, scored by that stage's own critique (no second critic)."""
    from ns_studio.stages import REGISTRY

    ran: list[str] = []
    real = REGISTRY["critic_revise"].run

    def spy(ctx):
        ran.append(ctx.job_id)
        return real(ctx)

    monkeypatch.setattr(REGISTRY["critic_revise"], "run", spy)
    runner = CliRunner()
    runner.invoke(app, ["channel", "add", "--slug", "after-dark", "--name", "AD", "--niche", "horror"])
    res = runner.invoke(app, ["calibrate", "--channel", "after-dark", "--n", "1", "--fake-services"])
    assert res.exit_code == 0, res.output
    assert len(ran) == 1
    rows = _read_stories_csv(Paths.from_env().calibration_dir / "after-dark" / "stories.csv")
    assert rows[0]["failed"] == "0" and rows[0]["critic_avg"]


def test_a_rerun_does_not_carry_an_old_human_score_onto_a_new_story(tmp_home: Path):
    """04-07: `insert or replace` took the human score of the same story id from the run before."""
    paths, db = _env(tmp_home)
    first = _make_stories([8.0, 7.0])
    cal.write_generation(paths, db, "after-dark", first)
    db.execute("update calibration set human_json='{\"avg\": 9.0}' where story_id='cal-01'")
    cal.write_generation(paths, db, "after-dark", _make_stories([6.0]))
    rows = db.query("select story_id, human_json from calibration where channel='after-dark'")
    assert [(r["story_id"], r["human_json"]) for r in rows] == [("cal-01", None)]


# ------------------------------------------------------------------ 04-07 follow-up: weak stories are kept
def _below_the_bar(tmp_home: Path):
    """A job whose critic always scores 5, under the channel's bar; and the calibration marker's name."""
    from ns_common.llm_client import FakeLlm
    from ns_studio.context import CALIBRATION_FILE, FIXTURES_LLM

    jobs.load_stage_modules()
    ctx = make_ctx(tmp_home)
    assert ctx.channel.critic_bar > 5
    low = {"scores": {k: 5 for k in cal.RUBRIC}, "fixes": ["Make it better."]}
    ctx.services.llm = FakeLlm(FIXTURES_LLM, overrides={"critic": low})
    return ctx, CALIBRATION_FILE


def test_calibration_keeps_a_story_that_ends_below_the_bar_with_its_own_critique(tmp_home: Path):
    """A story the pipeline would refuse is what the bar is calibrated on: it is scored, not failed."""
    ctx, marker = _below_the_bar(tmp_home)
    ctx.write_json(marker, {"calibration": True})
    (story,) = cal.generate(lambda i: ctx, 1)
    assert (story.failed, story.refusal, story.error_code) == (False, False, "")
    assert story.text and story.critic_avg == pytest.approx(5.0)
    paths, db = _env(tmp_home)
    cal.write_generation(paths, db, "after-dark", [story])
    row = db.one("select critic_json from calibration where story_id='cal-01'")
    saved = json.loads(row["critic_json"])
    assert saved["avg"] == pytest.approx(5.0) and saved["failed"] is False


def test_a_normal_job_still_fails_below_the_bar(tmp_home: Path):
    from ns_studio.stages import REGISTRY, run_stage

    ctx, _marker = _below_the_bar(tmp_home)
    for name in ("ideas", "plan", "draft"):
        run_stage(ctx, REGISTRY[name], force=True)
    with pytest.raises(NsError) as ei:
        run_stage(ctx, REGISTRY["critic_revise"], force=True)
    assert ei.value.code == "NS-E304"


def test_a_real_dedupe_stop_in_a_calibration_job_stays_failed(tmp_home: Path):
    """NS-E304 from the ideas stage (every idea too like history) is a failure, not a weak story."""
    ctx, marker = _below_the_bar(tmp_home)
    ctx.write_json(marker, {"calibration": True})
    stop = NsError("NS-E304", "all 8 ideas too similar to history")
    from ns_studio.stages import REGISTRY

    real = REGISTRY["ideas"].run

    def refuse(_ctx):
        raise stop

    REGISTRY["ideas"].run = refuse  # type: ignore[method-assign]
    try:
        (story,) = cal.generate(lambda i: ctx, 1)
    finally:
        REGISTRY["ideas"].run = real  # type: ignore[method-assign]
    assert (story.failed, story.error_code, story.text) == (True, "NS-E304", "")
