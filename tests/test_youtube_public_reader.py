# SPDX-License-Identifier: Apache-2.0
"""The reader that turns collected public records into the kit's tab data (#1258).

It selects by provider tag and metric name. YouTube Analytics
records, hand-kept records and other platforms are never read.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from reach_around.config.youtube_public import YoutubePublic
from reach_around.counts.history import (
    History,
    Record,
    append_records,
    read_history,
)
from reach_around.counts.youtube_public import PROVIDER, select

CHANNEL = "UC" + "b" * 22
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
DAY1 = "2026-12-01T06:00:00Z"
DAY2 = "2026-12-12T06:00:00Z"


def rec(
    metric: str,
    value: int,
    stamp: str = DAY2,
    *,
    note: str | None = None,
    provider: str | None = PROVIDER,
    source: str = "api",
    platform: str = "youtube",
    type_: str = "record",
) -> Record:
    return Record(
        platform,
        metric,
        value,
        stamp,
        source,
        "run-" + stamp.replace(":", ""),
        note=note,
        type=type_,
        api_provider=provider if source == "api" else None,
    )


def video_note(n: int, title: str = "Episode") -> str:
    return json.dumps(
        {"v": f"v{n:010d}"[:11], "p": f"2026-12-{10 + n:02d}", "t": title}
    )


def snapshot(stamp: str = DAY2, videos: int = 2, base: int = 1000) -> list[Record]:
    out = [
        rec("subscribers", 4321, stamp),
        rec("channel_views", 1_234_567, stamp, note=json.dumps({"c": CHANNEL})),
        rec("channel_videos", 88, stamp, note="n"),
    ]
    for n in range(videos):
        slot = f"video_{n + 1:02d}"
        out += [
            rec(f"{slot}_views", base + n, stamp, note=video_note(n, f"Title {n}")),
            rec(f"{slot}_likes", 50 + n, stamp, note="n"),
            rec(f"{slot}_comments", 7, stamp, note="n"),
        ]
    return out


def history(records: list[Record]) -> History:
    return History(tuple(records))


def test_a_snapshot_becomes_the_tab_data() -> None:
    found = select(history(snapshot()), "youtube", CHANNEL)
    assert isinstance(found, YoutubePublic)
    assert found.channel_id == CHANNEL
    assert found.as_of == date(2026, 12, 12)
    assert (found.subscribers, found.views, found.videos) == (4321, 1_234_567, 88)
    assert found.recent_as_of == date(2026, 12, 12)
    assert [v.title for v in found.recent] == ["Title 0", "Title 1"]
    assert found.recent[0].published == date(2026, 12, 10)
    assert (found.recent[1].views, found.recent[1].likes) == (1001, 51)
    assert found.channel_url == f"https://www.youtube.com/channel/{CHANNEL}"


def test_the_newest_snapshot_wins_and_older_ones_are_not_mixed_in() -> None:
    older = snapshot(DAY1, videos=3, base=10)
    newer = snapshot(DAY2, videos=1, base=2000)
    found = select(history(older + newer), "youtube", CHANNEL)
    assert found is not None
    assert found.as_of == date(2026, 12, 12)
    assert [v.views for v in found.recent] == [2000]


def test_a_youtube_analytics_record_is_never_read() -> None:
    """Analytics rows named like a public metric, and rows with the Analytics
    tag, change nothing: the provider tag decides."""
    clean = select(history(snapshot()), "youtube", CHANNEL)
    hostile = [
        rec("subscribers", 999_999, provider="youtube_analytics"),
        rec("channel_views", 888_888, DAY2 + "", provider="youtube_analytics"),
        rec("views_1d", 777_777, provider="youtube_analytics"),
        rec("watch_minutes_1d", 666_666, provider="youtube_analytics"),
        rec(
            "video_01_views", 555_555, provider="youtube_analytics", note=video_note(9)
        ),
    ]
    # the validator allows only one record per metric and day, so use other days
    hostile = [
        Record(
            r.platform,
            r.metric,
            r.value,
            "2026-12-13T01:00:00Z",
            r.source,
            r.run_id,
            note=r.note,
            api_provider=r.api_provider,
        )
        for r in hostile
    ]
    found = select(history(snapshot() + hostile), "youtube", CHANNEL)
    assert found == clean


def test_an_untagged_or_hand_kept_record_is_not_read() -> None:
    mixed = [
        rec("channel_views", 5, DAY2, provider=None),
        rec("channel_views", 6, DAY2, source="hand_kept"),
    ]
    assert select(history(mixed), "youtube", CHANNEL) is None


def test_another_platform_slug_is_not_read() -> None:
    assert select(history(snapshot()), "tiktok", CHANNEL) is None
    renamed = [
        Record(
            "yt-main",
            r.metric,
            r.value,
            r.as_of_utc,
            r.source,
            r.run_id,
            note=r.note,
            api_provider=r.api_provider,
        )
        for r in snapshot()
    ]
    assert select(history(renamed), "yt-main", CHANNEL) is not None
    assert select(history(renamed), "youtube", CHANNEL) is None


def test_no_channel_record_means_no_tab() -> None:
    only = [r for r in snapshot() if r.metric != "channel_views"]
    assert select(history(only), "youtube", CHANNEL) is None
    assert select(History(()), "youtube", CHANNEL) is None


def test_a_missing_or_bad_channel_id_note_means_no_tab() -> None:
    for note in (None, "not json", json.dumps({"c": "UC-short"}), json.dumps({"x": 1})):
        records = [
            rec("channel_views", 5, DAY2, note=note)
            if r.metric == "channel_views"
            else r
            for r in snapshot()
        ]
        assert select(history(records), "youtube", CHANNEL) is None


def test_hidden_likes_and_comments_stay_none() -> None:
    records = [r for r in snapshot() if not r.metric.endswith(("_likes", "_comments"))]
    found = select(history(records), "youtube", CHANNEL)
    assert found is not None
    assert [(v.likes, v.comments) for v in found.recent] == [(None, None)] * 2


def test_subscribers_from_another_day_are_left_out_not_mixed_in() -> None:
    records = [
        rec("subscribers", 1, DAY1) if r.metric == "subscribers" else r
        for r in snapshot()
    ]
    found = select(history(records), "youtube", CHANNEL)
    assert found is not None and found.subscribers is None


def test_an_unreadable_video_note_drops_only_that_video() -> None:
    records = [
        rec("video_01_views", 1000, DAY2, note="{bad")
        if r.metric == "video_01_views"
        else r
        for r in snapshot()
    ]
    found = select(history(records), "youtube", CHANNEL)
    assert found is not None
    assert [v.title for v in found.recent] == ["Title 1"]


@pytest.mark.parametrize(
    "bad",
    [
        {"v": "short", "p": "2026-12-10", "t": "x"},
        {"v": "v000000000x", "p": "12/10/2026", "t": "x"},
        {"v": "v000000000x", "p": "2026-12-10", "t": ""},
        {"v": "v000000000x", "p": "2026-12-10", "t": "x" * 500},
        {"v": "v000000000x", "t": "x"},
        {"p": "2026-12-10", "t": "x"},
    ],
)
def test_a_hostile_video_note_is_dropped(bad: dict[str, Any]) -> None:
    records = [
        rec("video_01_views", 1000, DAY2, note=json.dumps(bad))
        if r.metric == "video_01_views"
        else r
        for r in snapshot(videos=1)
    ]
    found = select(history(records), "youtube", CHANNEL)
    assert found is not None and found.recent == ()
    assert found.recent_as_of is None


def test_a_correction_changes_the_value_but_the_note_comes_from_the_original(
    tmp_path: Path,
) -> None:
    path = tmp_path / "h.jsonl"
    append_records(path, snapshot(videos=1), now=NOW)
    append_records(
        path,
        [
            rec(
                "video_01_views",
                4000,
                DAY2,
                note="corrected: the first read was a partial count",
                type_="correction",
            )
        ],
        now=NOW,
    )
    found = select(read_history(path), "youtube", CHANNEL)
    assert found is not None
    assert found.recent[0].views == 4000
    assert found.recent[0].title == "Title 0"


def test_the_data_model_has_no_analytics_field() -> None:
    from reach_around.config.youtube_public import YoutubeVideo

    fields = set(YoutubePublic.model_fields) | set(YoutubeVideo.model_fields)
    assert fields == {
        "channel_id",
        "as_of",
        "subscribers",
        "views",
        "videos",
        "recent_as_of",
        "recent",
        "video_id",
        "title",
        "published",
        "likes",
        "comments",
    }


def test_the_note_is_the_originals_even_if_the_correction_is_listed_first() -> None:
    records = snapshot(videos=1)
    fix = rec(
        "video_01_views",
        4000,
        DAY2,
        note="corrected: the first read was a partial count",
        type_="correction",
    )
    found = select(history([fix, *records]), "youtube", CHANNEL)
    assert found is not None
    assert (found.recent[0].views, found.recent[0].title) == (4000, "Title 0")


def test_a_channel_change_shows_none_of_the_old_channels_values() -> None:
    """YT-07: the slug moved from channel A to B. B's latest run has no videos and
    A's old videos and a same-day A subscriber record are still in the file."""
    other = "UC" + "d" * 22
    earlier = "2026-12-12T01:00:00Z"
    old = snapshot(DAY1) + [rec("subscribers", 999, earlier)]
    new = [
        rec("channel_views", 55, DAY2, note=json.dumps({"c": other})),
        rec("channel_videos", 3, DAY2, note="n"),
    ]
    found = select(history(old + new), "youtube", other)
    assert found is not None
    assert found.recent == ()
    assert found.subscribers is None
    assert found.views == 55 and found.videos == 3


def test_the_numbers_of_the_selected_run_still_show() -> None:
    found = select(history(snapshot()), "youtube", CHANNEL)
    assert found is not None and found.subscribers == 4321 and len(found.recent) == 2
