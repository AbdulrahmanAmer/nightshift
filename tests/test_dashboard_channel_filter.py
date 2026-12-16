# ruff: noqa: E501
"""The channel switch (T18): the counts and the Results numbers can be asked for one channel.

Without `channel` every answer is what it was; with it the answer covers that channel only. The Queue's tab counts,
the Results page and the Library lists must agree with the list a page shows, so the server counts the same way it lists.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ns_dashboard.fakes import seed_channel, seed_output
from tests.test_dashboard_api import make_env
from tests.test_dashboard_handlers import make


def two_channels_with_outputs(state):
    seed_channel(state.db, state.paths, "after-dark")
    seed_channel(state.db, state.paths, "daylight")
    ids = {
        "a_pending": seed_output(state.db, state.paths, channel="after-dark", status="pending", title="A pending"),
        "a_rejected": seed_output(state.db, state.paths, channel="after-dark", status="rejected", title="A rejected", k=2),
        "d_pending": seed_output(state.db, state.paths, channel="daylight", status="pending", title="D pending"),
        "d_pending2": seed_output(state.db, state.paths, channel="daylight", status="pending", title="D pending 2", k=2),
        "d_approved": seed_output(state.db, state.paths, channel="daylight", status="approved", title="D approved", k=3),
    }
    return ids


def test_outputs_counts_without_a_channel_are_the_status_counts(tmp_home: Path):
    dash, state = make(tmp_home)
    two_channels_with_outputs(state)
    assert dash.outputs.counts() == {"pending": 3, "approved": 1, "rejected": 1, "uploaded": 0}


def test_outputs_counts_for_one_channel_match_its_own_list(tmp_home: Path):
    dash, state = make(tmp_home)
    two_channels_with_outputs(state)
    got = dash.outputs.counts("daylight")
    assert got == {"pending": 2, "approved": 1, "rejected": 0, "uploaded": 0}
    # the count beside a tab is the length of the list the tab shows
    for status, n in got.items():
        assert len(dash.outputs.list_outputs(status, None, "daylight")) == n
    assert dash.outputs.counts("after-dark") == {"pending": 1, "approved": 0, "rejected": 1, "uploaded": 0}


def test_outputs_counts_for_a_channel_that_has_nothing_are_zero(tmp_home: Path):
    dash, state = make(tmp_home)
    two_channels_with_outputs(state)
    assert dash.outputs.counts("gone") == {"pending": 0, "approved": 0, "rejected": 0, "uploaded": 0}


def test_outputs_counts_over_http_take_an_optional_channel(tmp_home: Path):
    pytest.importorskip("fastapi")
    client, state = make_env(tmp_home)
    two_channels_with_outputs(state)
    assert client.get("/api/outputs/counts").json()["pending"] == 3
    r = client.get("/api/outputs/counts", params={"channel": "daylight"})
    assert r.status_code == 200 and r.json() == {"pending": 2, "approved": 1, "rejected": 0, "uploaded": 0}
    # the counts path is not read as an output id
    assert client.get("/api/outputs/counts").status_code == 200


def seed_analytics(state, channel_outputs: dict[str, list[tuple[str, int, float]]]) -> None:
    for oid, rows in channel_outputs.items():
        for day, views, pct in rows:
            state.db.execute(
                "INSERT INTO analytics(output_id, date, views, viewed_pct, avg_view_duration_s, subs_gained) VALUES (?, ?, ?, ?, 120, 2)",
                (oid, day, views, pct),
            )


def test_learn_summary_for_one_channel_covers_that_channel_only(tmp_home: Path):
    dash, state = make(tmp_home)
    seed_channel(state.db, state.paths, "after-dark")
    seed_channel(state.db, state.paths, "daylight")
    a = seed_output(state.db, state.paths, channel="after-dark", kind="short", title="Floor 13")
    d = seed_output(state.db, state.paths, channel="daylight", kind="long", title="Sunny Day", k=1)
    seed_analytics(state, {a: [("2026-11-02", 900, 61.5)], d: [("2026-11-02", 40, 33.0)]})

    everyone = dash.settings.learn_summary()
    assert sorted(r["title"] for r in everyone["top"]) == ["Floor 13", "Sunny Day"]
    assert everyone["daily"][-1] == {"date": "2026-11-02", "shorts": 900, "long": 40}

    mine = dash.settings.learn_summary("daylight")
    assert [r["title"] for r in mine["top"]] == ["Sunny Day"] and mine["bottom"] == []
    assert mine["daily"][-1] == {"date": "2026-11-02", "shorts": 0, "long": 40}
    assert mine["milestone"] is None or "daylight" in mine["milestone"]["label"]

    nothing = dash.settings.learn_summary("gone")
    assert nothing["top"] == [] and nothing["bottom"] == [] and nothing["daily"] == [] and nothing["milestone"] is None


def test_learn_summary_over_http_takes_an_optional_channel(tmp_home: Path):
    pytest.importorskip("fastapi")
    client, state = make_env(tmp_home)
    seed_channel(state.db, state.paths, "after-dark")
    seed_channel(state.db, state.paths, "daylight")
    a = seed_output(state.db, state.paths, channel="after-dark", kind="short", title="Floor 13")
    d = seed_output(state.db, state.paths, channel="daylight", kind="long", title="Sunny Day", k=1)
    seed_analytics(state, {a: [("2026-11-02", 900, 61.5)], d: [("2026-11-02", 40, 33.0)]})
    assert len(client.get("/api/learn/summary").json()["top"]) == 2
    assert [r["title"] for r in client.get("/api/learn/summary", params={"channel": "after-dark"}).json()["top"]] == ["Floor 13"]


def test_the_learned_pools_for_one_channel_use_its_own_weights(tmp_home: Path):
    from ns_dashboard.adapters import AdapterUnavailable

    dash, state = make(tmp_home)

    def unavailable():
        raise AdapterUnavailable("no C7")

    state.adapters.learn.summary = unavailable  # type: ignore[attr-defined]
    for ch, opt, w in (("after-dark", "cold_open", 1.4), ("daylight", "question", 1.2)):
        state.db.execute("INSERT INTO pool_weights(channel, pool, option, weight, updated_at) VALUES (?, 'hooks', ?, ?, 't')", (ch, opt, w))
    assert [t["option"] for t in dash.settings.learn_summary()["pools"]["hooks"]["top"]] == ["cold_open", "question"]
    mine = dash.settings.learn_summary("daylight")
    assert [t["option"] for t in mine["pools"]["hooks"]["top"]] == ["question"]
    assert [w["channel"] for w in mine["weights"]] == ["daylight"]
