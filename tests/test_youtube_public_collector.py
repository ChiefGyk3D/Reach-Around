# SPDX-License-Identifier: Apache-2.0
"""YouTube Data API public statistics collector (#1258). Fake responses only.

Every response is SYNTHETIC, written by hand in the shape the Data API v3 docs
describe (channels.list, playlistItems.list, videos.list). No network, no real
credential: the API key is a sentinel string.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

import reach_around.commands.counts as counts_cmd
from fakenet import FakeTransport, reply
from reach_around.cli import main
from reach_around.config.numbers_sources import YoutubeSource
from reach_around.config.youtube_public import MAX_VIDEOS
from reach_around.counts.history import MAX_TEXT, read_history
from reach_around.counts.insights import collect
from reach_around.counts.youtube_public import (
    MAX_PAGES,
    YoutubePublicError,
    collect_public,
)
from reach_around.net.fetch import fetch_json

CHANNEL = "UC" + "a" * 22
UPLOADS = "UU" + "a" * 22
SENTINEL = "SENTINEL-YT-PUBLIC-API-VALUE"
ENV = {"YOUTUBE_API_KEY": SENTINEL}
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
BASE = "https://www.googleapis.com/youtube/v3/"
CHANNELS = BASE + "channels"
PLAYLIST = BASE + "playlistItems"
VIDEOS = BASE + "videos"


def source(**extra: Any) -> YoutubeSource:
    return YoutubeSource.model_validate(
        {
            "platform": "youtube",
            "kind": "youtube",
            "channel_id": CHANNEL,
            "public_stats": True,
            **extra,
        }
    )


def vid(n: int) -> str:
    return f"v{n:010d}"[:11]


def channel_answer(**stats: Any) -> dict[str, Any]:
    base = {
        "viewCount": "1234567",
        "subscriberCount": "4321",
        "hiddenSubscriberCount": False,
        "videoCount": "88",
    }
    base.update(stats)
    return {
        "items": [
            {
                "id": CHANNEL,
                "statistics": base,
                "contentDetails": {"relatedPlaylists": {"uploads": UPLOADS}},
            }
        ]
    }


def playlist_answer(count: int, more: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "items": [{"contentDetails": {"videoId": vid(n)}} for n in range(count)]
    }
    if more is not None:
        out["nextPageToken"] = more
    return out


def video_item(n: int, **stats: Any) -> dict[str, Any]:
    base = {"viewCount": str(1000 + n), "likeCount": str(50 + n), "commentCount": "7"}
    base.update(stats)
    return {
        "id": vid(n),
        "snippet": {
            "title": f"Episode {n}",
            "publishedAt": f"2026-12-{10 + n:02d}T09:30:00Z",
        },
        "statistics": base,
    }


def router(
    *,
    channel: Any = None,
    playlist: Any = None,
    videos: Any = None,
) -> FakeTransport:
    def answer(value: Any) -> Any:
        return reply(value) if isinstance(value, dict) else value

    def videos_for(request: Any) -> Any:
        ids = parse_qs(urlsplit(request.path).query)["id"][0].split(",")
        return reply({"items": [video_item(int(i[1:])) for i in ids]})

    return FakeTransport(
        {
            CHANNELS: answer(channel if channel is not None else channel_answer()),
            PLAYLIST: answer(playlist if playlist is not None else playlist_answer(3)),
            VIDEOS: answer(videos) if videos is not None else videos_for,
        }
    )


def fetch_for(transport: FakeTransport) -> Any:
    return partial(fetch_json, transport=transport, sleep=lambda s: None)


def run(transport: FakeTransport, env: Any = None, **extra: Any) -> Any:
    return collect_public(
        source(**extra), ENV if env is None else env, fetch_for(transport)
    )


def by_metric(figures: Any) -> dict[str, Any]:
    return {f.metric: f for f in figures}


# ---- what is collected ----


def test_channel_statistics_and_recent_videos_are_collected() -> None:
    figures = by_metric(run(router()))
    assert figures["channel_views"].value == 1_234_567
    assert figures["channel_videos"].value == 88
    # newest first: video_item(2) is the newest of the three
    assert figures["video_01_views"].value == 1002
    assert figures["video_01_likes"].value == 52
    assert figures["video_01_comments"].value == 7
    assert figures["video_03_views"].value == 1000
    assert "video_04_views" not in figures
    # subscribers are not collected here: the follower read already stores them
    assert "subscribers" not in figures


def test_the_video_note_carries_id_title_and_publish_date_and_fits_history() -> None:
    figures = by_metric(run(router()))
    note = json.loads(figures["video_02_views"].note)
    assert note == {"v": vid(1), "p": "2026-12-11", "t": "Episode 1"}
    assert json.loads(figures["channel_views"].note) == {"c": CHANNEL}
    assert all(1 <= len(f.note) <= MAX_TEXT for f in figures.values())


def test_a_hidden_like_or_comment_count_is_a_gap_never_a_zero() -> None:
    def videos(request: Any) -> Any:
        item = video_item(0)
        del item["statistics"]["likeCount"]
        del item["statistics"]["commentCount"]
        return reply({"items": [item]})

    figures = by_metric(run(router(playlist=playlist_answer(1), videos=videos)))
    assert figures["video_01_views"].value == 1000
    assert "video_01_likes" not in figures
    assert "video_01_comments" not in figures


def test_a_video_with_no_view_count_is_skipped_and_slots_stay_consecutive() -> None:
    def videos(request: Any) -> Any:
        bad = video_item(0)
        del bad["statistics"]["viewCount"]
        return reply({"items": [bad, video_item(1)]})

    figures = by_metric(run(router(playlist=playlist_answer(2), videos=videos)))
    assert json.loads(figures["video_01_views"].note)["v"] == vid(1)
    assert "video_02_views" not in figures


def test_recent_videos_are_newest_first_whatever_the_playlist_order() -> None:
    # video_item(n) is published on 2026-12-(10+n): a larger n is newer
    shuffled = {
        "items": [{"contentDetails": {"videoId": vid(n)}} for n in (1, 4, 0, 3, 2)]
    }
    figures = by_metric(run(router(playlist=shuffled)))
    order = [json.loads(figures[f"video_{i:02d}_views"].note)["v"] for i in range(1, 6)]
    assert order == [vid(n) for n in (4, 3, 2, 1, 0)]


def test_a_video_with_no_readable_publish_time_is_dropped_before_sorting() -> None:
    def videos(request: Any) -> Any:
        a, b = video_item(0), video_item(1)
        del a["snippet"]["publishedAt"]
        return reply({"items": [a, b]})

    figures = by_metric(run(router(playlist=playlist_answer(2), videos=videos)))
    assert json.loads(figures["video_01_views"].note)["v"] == vid(1)
    assert "video_02_views" not in figures


# ---- bounds ----


def test_at_most_ten_videos_and_one_page_and_three_requests() -> None:
    transport = router(playlist=playlist_answer(50, more="NEXT"))
    figures = by_metric(run(transport))
    assert MAX_VIDEOS == 10 and MAX_PAGES == 1
    assert "video_10_views" in figures and "video_11_views" not in figures
    assert len(transport.calls) == 3  # channel, one playlist page, one videos call
    playlist_query = parse_qs(urlsplit(transport.calls[1].path).query)
    assert playlist_query["maxResults"] == ["10"]
    assert "pageToken" not in playlist_query  # nextPageToken is never followed
    asked = parse_qs(urlsplit(transport.calls[2].path).query)["id"][0].split(",")
    assert len(asked) == 10


def test_a_videos_answer_larger_than_asked_for_is_cut_to_the_asked_ids() -> None:
    def videos(request: Any) -> Any:
        return reply({"items": [video_item(n) for n in range(40)]})

    figures = by_metric(run(router(playlist=playlist_answer(2), videos=videos)))
    assert "video_03_views" not in figures


# ---- request shape and secrets ----


def test_the_key_travels_in_a_header_and_every_request_is_to_the_api_host() -> None:
    transport = router()
    run(transport)
    assert transport.calls
    for call in transport.calls:
        assert call.host == "www.googleapis.com"
        assert SENTINEL not in call.path
        assert call.headers["x-goog-api-key"] == SENTINEL
    assert parse_qs(urlsplit(transport.calls[0].path).query)["part"] == [
        "statistics,contentDetails"
    ]


@pytest.mark.parametrize("missing", ["", "bad value"])
def test_a_missing_or_bad_credential_fails_before_any_request(missing: str) -> None:
    transport = router()
    with pytest.raises(YoutubePublicError):
        run(transport, env={"YOUTUBE_API_KEY": missing})
    assert not transport.calls


def test_an_unexpected_exception_carries_no_secret() -> None:
    def boom(url: str, **kw: Any) -> Any:
        raise RuntimeError(f"leaked {kw['headers']['x-goog-api-key']} {url}")

    with pytest.raises(YoutubePublicError) as err:
        collect_public(source(), ENV, boom)
    text = repr(err.value) + str(err.value) + repr(err.value.args)
    assert SENTINEL not in text
    assert err.value.__cause__ is None
    assert err.value.__context__ is None or SENTINEL not in repr(err.value.__context__)


def test_no_request_follows_a_redirect() -> None:
    transport = FakeTransport(
        {CHANNELS: reply({}, status=302, headers={"location": "https://evil.example/"})}
    )
    with pytest.raises(YoutubePublicError):
        run(transport)
    assert len(transport.calls) == 1


# ---- hostile answers ----


@pytest.mark.parametrize(
    "bad",
    [
        {"items": []},
        {"items": [{"statistics": {}}]},
        {"items": [{"id": CHANNEL, "statistics": {"viewCount": "1"}}]},
        {"items": ["x"]},
    ],
)
def test_a_malformed_channel_answer_stores_nothing(bad: Any) -> None:
    with pytest.raises(YoutubePublicError):
        run(router(channel=bad))


@pytest.mark.parametrize("value", ["-1", "1e3", "12 ", "٣", "９", 1.5, True, None])
def test_a_bad_channel_count_stores_nothing(value: Any) -> None:
    with pytest.raises(YoutubePublicError):
        run(router(channel=channel_answer(viewCount=value)))


def test_a_count_up_to_the_model_bound_is_stored() -> None:
    """YT-08: 12 and 13 digit counts up to 10**12 are real; the follower read's
    11-digit limit does not apply to the collector."""
    for text in ("100000000000", "999999999999", "1000000000000"):
        figures = by_metric(run(router(channel=channel_answer(viewCount=text))))
        assert figures["channel_views"].value == int(text)


@pytest.mark.parametrize("text", ["1000000000001", "99999999999999999999"])
def test_a_count_above_the_model_bound_is_refused(text: str) -> None:
    with pytest.raises(YoutubePublicError):
        run(router(channel=channel_answer(viewCount=text)))


def test_a_hostile_uploads_playlist_id_is_refused() -> None:
    answer = channel_answer()
    answer["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"] = "UU/../x"
    transport = router(channel=answer)
    with pytest.raises(YoutubePublicError):
        run(transport)
    assert len(transport.calls) == 1


def test_a_bad_video_id_in_the_playlist_is_skipped() -> None:
    playlist = {
        "items": [
            {"contentDetails": {"videoId": "a,b&part=x"}},
            {"contentDetails": {"videoId": vid(1)}},
        ]
    }
    transport = router(playlist=playlist)
    figures = by_metric(run(transport))
    asked = parse_qs(urlsplit(transport.calls[2].path).query)["id"][0]
    assert asked == vid(1)
    assert json.loads(figures["video_01_views"].note)["v"] == vid(1)


def test_a_title_is_cleaned_and_the_note_always_fits() -> None:
    def videos(request: Any) -> Any:
        item = video_item(0)
        item["snippet"]["title"] = 'Line\none‮​\x00 "quoted" \\ ' + "é" * 400
        return reply({"items": [item]})

    figures = by_metric(run(router(playlist=playlist_answer(1), videos=videos)))
    note = figures["video_01_views"].note
    assert len(note) <= MAX_TEXT
    title = json.loads(note)["t"]
    assert title.startswith('Line one "quoted" \\ ')
    assert not any(ord(c) < 32 or c in "‮​" for c in title)


def test_a_video_with_an_unusable_title_or_date_is_skipped() -> None:
    def videos(request: Any) -> Any:
        a, b, c = video_item(0), video_item(1), video_item(2)
        a["snippet"]["title"] = "​‮"
        b["snippet"]["publishedAt"] = "not a date"
        return reply({"items": [a, b, c]})

    figures = by_metric(run(router(playlist=playlist_answer(3), videos=videos)))
    assert json.loads(figures["video_01_views"].note)["v"] == vid(2)
    assert "video_02_views" not in figures


# ---- wiring ----


def test_collect_is_opt_in() -> None:
    transport = router()
    plain = source(public_stats=False)
    result = collect([plain], frozenset({"youtube"}), ENV, fetch_for(transport), NOW)
    assert result == ([], [])
    assert not transport.calls


def test_an_analytics_only_source_makes_no_public_request() -> None:
    transport = router()
    analytics_only = source(public_stats=False, analytics=True)
    figures, failures = collect(
        [analytics_only], frozenset({"youtube"}), ENV, fetch_for(transport), NOW
    )
    assert figures == []
    assert [f.platform for f in failures] == ["youtube"]  # no OAuth values here
    assert not [c for c in transport.calls if "googleapis.com/youtube/v3" in c.path]


def test_collect_needs_a_good_follower_read() -> None:
    transport = router()
    result = collect([source()], frozenset(), ENV, fetch_for(transport), NOW)
    assert result == ([], [])
    assert not transport.calls


def test_collect_tags_every_figure_as_the_public_data_api() -> None:
    figures, failures = collect(
        [source()], frozenset({"youtube"}), ENV, fetch_for(router()), NOW
    )
    assert failures == []
    assert figures
    assert {f.api_provider for f in figures} == {"youtube_data_api"}
    assert {f.platform for f in figures} == {"youtube"}


def test_collect_reports_a_failure_as_a_word_and_keeps_nothing() -> None:
    transport = router(channel=reply({}, status=500))
    figures, failures = collect(
        [source()], frozenset({"youtube"}), ENV, fetch_for(transport), NOW
    )
    assert figures == []
    assert [f.platform for f in failures] == ["youtube"]
    assert SENTINEL not in repr(failures)


def test_public_stats_is_its_own_switch_and_a_strict_bool() -> None:
    src = source()
    assert src.analytics is False and src.public_stats is True
    plain = YoutubeSource.model_validate(
        {"platform": "youtube", "kind": "youtube", "channel_id": CHANNEL}
    )
    assert plain.public_stats is False
    with pytest.raises(ValueError, match="public_stats"):
        source(public_stats="yes")


CONFIG = f"""\
version: 1
creator: {{name: Test Creator}}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {{platform: youtube, handle: "@example", url: "https://example.com/yt"}}
numbers:
  history_file: history/social.jsonl
  sources:
    - {{platform: youtube, kind: youtube, channel_id: {CHANNEL}, public_stats: true}}
"""


def refresh(
    root: Path, monkeypatch: pytest.MonkeyPatch, transport: FakeTransport
) -> int:
    (root / "history").mkdir(exist_ok=True)
    (root / "site.yaml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda s: None)
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: transport)
    monkeypatch.setenv("YOUTUBE_API_KEY", SENTINEL)
    return main(["counts", "refresh", "--config", str(root / "site.yaml")])


def test_refresh_stores_the_public_statistics_dated_in_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # the follower read (part=statistics only) shares the channels route
    assert refresh(tmp_path, monkeypatch, router()) == 0
    history = tmp_path / "history" / "social.jsonl"
    records = read_history(history).records
    assert {r.api_provider for r in records} == {"youtube_data_api"}
    assert {r.source for r in records} == {"api"}
    metrics = {r.metric for r in records}
    assert {"subscribers", "channel_views", "channel_videos"} <= metrics
    assert "video_03_comments" in metrics
    assert len({r.as_of_utc for r in records}) == 1  # one dated snapshot
    out = capsys.readouterr()
    assert SENTINEL not in out.out + out.err
    before = history.read_bytes()
    assert refresh(tmp_path, monkeypatch, router()) == 0
    assert history.read_bytes() == before  # a repeat the same day adds nothing
