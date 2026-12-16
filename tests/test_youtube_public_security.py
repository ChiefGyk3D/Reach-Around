# SPDX-License-Identifier: Apache-2.0
"""Round 1 security findings of #1258: the confined history read (YT-01), the
request bound (YT-02) and the channel identity check (YT-03)."""

from __future__ import annotations

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.counts as counts_cmd
from fakenet import FakeTransport, reply
from reach_around.commands.counts import history_path, run_refresh
from reach_around.config import load_site_config
from reach_around.config.numbers_sources import YoutubeSource
from reach_around.counts import youtube_feed
from reach_around.counts.history import (
    HistoryError,
    Record,
    append_records,
    read_history,
)
from reach_around.counts.youtube_feed import feed_youtube
from reach_around.counts.youtube_public import PROVIDER, YoutubePublicError
from test_youtube_public_collector import (
    CHANNEL,
    CHANNELS,
    ENV,
    PLAYLIST,
    VIDEOS,
    channel_answer,
    router,
    run,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
STAMP = "2026-12-05T06:00:00Z"


def records(views: int) -> list[Record]:
    note = f'{{"c":"{CHANNEL}"}}'
    return [
        Record(
            "youtube",
            "channel_views",
            views,
            STAMP,
            "api",
            "r",
            note=note,
            api_provider=PROVIDER,
        )
    ]


# ---- YT-01: the history read is bound to the folder that was checked ----


def test_a_confined_read_reads_the_file_inside_the_folder(tmp_path: Path) -> None:
    (tmp_path / "history").mkdir()
    path = tmp_path / "history" / "h.jsonl"
    append_records(path, records(7), now=NOW)
    assert read_history(path, within=tmp_path).records[0].value == 7


def test_a_confined_read_refuses_an_ancestor_swapped_for_a_symlink(
    tmp_path: Path,
) -> None:
    (tmp_path / "root" / "data" / "history").mkdir(parents=True)
    (tmp_path / "outside" / "history").mkdir(parents=True)
    path = tmp_path / "root" / "data" / "history" / "h.jsonl"
    append_records(path, records(7), now=NOW)
    append_records(tmp_path / "outside" / "history" / "h.jsonl", records(9), now=NOW)
    shutil.rmtree(tmp_path / "root" / "data")
    os.symlink(tmp_path / "outside", tmp_path / "root" / "data")
    # the unconfined read follows the ancestor link and reads the outside file
    assert read_history(path).records[0].value == 9
    with pytest.raises(HistoryError):
        read_history(path, within=tmp_path / "root")


def test_a_confined_read_refuses_a_path_outside_the_folder(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    (tmp_path / "other").mkdir()
    path = tmp_path / "other" / "h.jsonl"
    append_records(path, records(7), now=NOW)
    with pytest.raises(HistoryError):
        read_history(path, within=tmp_path / "root")


def test_a_symlinked_ancestor_above_the_folder_is_still_fine(tmp_path: Path) -> None:
    (tmp_path / "actual" / "root" / "history").mkdir(parents=True)
    os.symlink(tmp_path / "actual", tmp_path / "link")
    root = tmp_path / "link" / "root"
    append_records(root / "history" / "h.jsonl", records(5), now=NOW)
    found = read_history(root / "history" / "h.jsonl", within=root)
    assert found.records[0].value == 5


def test_a_root_replaced_by_a_symlink_is_refused(tmp_path: Path) -> None:
    """YT-06: the folder named as the root is itself never followed."""
    (tmp_path / "actual" / "history").mkdir(parents=True)
    append_records(tmp_path / "actual" / "history" / "h.jsonl", records(5), now=NOW)
    os.symlink(tmp_path / "actual", tmp_path / "root")
    path = tmp_path / "root" / "history" / "h.jsonl"
    with pytest.raises(HistoryError):
        read_history(path, within=tmp_path / "root")


SITE = f"""\
version: 1
creator: {{name: Example Creator}}
tabs:
  - id: start
    title: Start
    blocks:
      - id: socials
        items:
          - {{platform: youtube, handle: "@example", url: "https://example.com/yt"}}
features: {{kit_gate: true}}
privacy: {{controller_name: Example Creator, contact: example.com/contact}}
kit:
  title: Example Creator media kit
  about: A fake creator used in tests.
  youtube_stats: true
numbers:
  history_file: data/history/social.jsonl
  sources:
    - {{platform: youtube, kind: youtube, channel_id: {CHANNEL}, public_stats: true}}
"""


def test_the_feed_never_reads_a_folder_swapped_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "inst"
    (root / "data" / "history").mkdir(parents=True)
    (tmp_path / "outside" / "history").mkdir(parents=True)
    (root / "site.yaml").write_text(SITE, encoding="utf-8")
    append_records(root / "data" / "history" / "social.jsonl", records(7), now=NOW)
    append_records(
        tmp_path / "outside" / "history" / "social.jsonl", records(99), now=NOW
    )
    config_path = root / "site.yaml"
    honest = history_path

    def swapped(*args: Any, **kwargs: Any) -> Path | None:
        found = honest(*args, **kwargs)  # the check passes on the real folder
        (root / "data" / "history" / "social.jsonl").unlink()
        shutil.rmtree(root / "data")
        os.symlink(tmp_path / "outside", root / "data")  # then it is swapped
        return found

    monkeypatch.setattr(youtube_feed, "history_path", swapped)
    fed = feed_youtube(load_site_config(config_path), config_path)
    assert fed.kit is not None and fed.kit.collected_youtube is None


def test_the_feed_reads_the_real_folder_when_nothing_is_swapped(
    tmp_path: Path,
) -> None:
    root = tmp_path / "inst"
    (root / "data" / "history").mkdir(parents=True)
    (root / "site.yaml").write_text(SITE, encoding="utf-8")
    append_records(root / "data" / "history" / "social.jsonl", records(7), now=NOW)
    fed = feed_youtube(load_site_config(root / "site.yaml"), root / "site.yaml")
    assert fed.kit is not None and fed.kit.collected_youtube is not None
    assert fed.kit.collected_youtube.views == 7


def test_the_feed_never_reads_a_root_swapped_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YT-06: the config folder is replaced by a link between check and open."""
    root = tmp_path / "inst"
    other = tmp_path / "outside"
    for base, views in ((root, 7), (other, 99)):
        (base / "data" / "history").mkdir(parents=True)
        target = base / "data" / "history" / "social.jsonl"
        append_records(target, records(views), now=NOW)
    (root / "site.yaml").write_text(SITE, encoding="utf-8")
    config_path = root / "site.yaml"
    honest = history_path

    def swapped(*args: Any, **kwargs: Any) -> Path | None:
        found = honest(*args, **kwargs)
        root.rename(tmp_path / "moved")
        os.symlink(other, root)
        return found

    monkeypatch.setattr(youtube_feed, "history_path", swapped)
    config = load_site_config(config_path)
    fed = feed_youtube(config, config_path)
    assert fed.kit is not None and fed.kit.collected_youtube is None


# ---- YT-05: the snapshot must be of the configured channel ----


def test_a_snapshot_of_another_channel_is_no_tab(tmp_path: Path) -> None:
    root = tmp_path / "inst"
    (root / "data" / "history").mkdir(parents=True)
    changed = SITE.replace(CHANNEL, "UC" + "c" * 22)
    (root / "site.yaml").write_text(changed, encoding="utf-8")
    append_records(root / "data" / "history" / "social.jsonl", records(7), now=NOW)
    fed = feed_youtube(load_site_config(root / "site.yaml"), root / "site.yaml")
    assert fed.kit is not None and fed.kit.collected_youtube is None


def test_public_stats_needs_a_channel_id_not_a_handle() -> None:
    with pytest.raises(ValueError):
        YoutubeSource.model_validate(
            {
                "platform": "youtube",
                "kind": "youtube",
                "handle_env": "YOUTUBE_USERNAME",
                "public_stats": True,
            }
        )


# ---- YT-04: a whole refresh is four requests at most ----

REFRESH_SITE = f"""\
version: 1
creator: {{name: Example Creator}}
tabs:
  - id: start
    title: Start
    blocks:
      - id: socials
        items:
          - {{platform: youtube, handle: "@example", url: "https://example.com/yt"}}
numbers:
  history_file: history/social.jsonl
  sources:
    - {{platform: youtube, kind: youtube, channel_id: {CHANNEL}, public_stats: true}}
"""


GOOD_SUBSCRIBER = reply({"items": [{"statistics": {"subscriberCount": "4321"}}]})
BUSY = reply({"error": "busy"}, status=429)


def refresh_transport(
    follower: list[Any], *, collector: dict[str, Any] | None = None
) -> FakeTransport:
    """The follower read gets ``follower`` answers in turn (the last repeats);
    the collector's channel, playlist and video routes may be overridden."""
    inner = router()
    queue = list(follower)

    def channels(request: Any) -> Any:
        if "contentDetails" in request.path:
            return (collector or {}).get(CHANNELS, inner.routes[CHANNELS])
        return queue.pop(0) if len(queue) > 1 else queue[0]

    routes = dict(inner.routes)
    routes.update(collector or {})
    routes[CHANNELS] = channels
    return FakeTransport(routes)


def refreshed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: FakeTransport
) -> None:
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    (tmp_path / "history").mkdir()
    (tmp_path / "site.yaml").write_text(REFRESH_SITE, encoding="utf-8")
    run_refresh(
        tmp_path / "site.yaml",
        None,
        None,
        False,
        env=ENV,
        transport=transport,
        now=lambda: NOW,
    )


def collector_calls(transport: FakeTransport) -> list[str]:
    return [
        u
        for u in transport.urls
        if "contentDetails" in u or "/videos" in u or "playlistItems" in u
    ]


def test_a_good_refresh_is_four_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = refresh_transport([GOOD_SUBSCRIBER])
    refreshed(tmp_path, monkeypatch, transport)
    assert len(transport.calls) == 4  # 1 follower read + the collector's 3


def test_a_retried_follower_read_still_lets_the_collector_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = refresh_transport([BUSY, GOOD_SUBSCRIBER])
    refreshed(tmp_path, monkeypatch, transport)
    assert len(transport.calls) == 5  # 429, 200 (the existing retry) + 3
    assert len(collector_calls(transport)) == 3


@pytest.mark.parametrize("failing", [CHANNELS, PLAYLIST, VIDEOS])
def test_a_collector_call_is_never_retried_in_a_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    routes = {failing: reply({"error": "busy"}, status=503)}
    transport = refresh_transport([GOOD_SUBSCRIBER], collector=routes)
    refreshed(tmp_path, monkeypatch, transport)
    hits = [u for u in transport.urls if u.startswith(failing)]
    expected = 2 if failing == CHANNELS else 1  # the follower read shares the URL
    assert len(hits) == expected
    assert len(transport.calls) <= 6


def test_a_refresh_never_sends_more_than_six(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = refresh_transport([BUSY, BUSY, GOOD_SUBSCRIBER])
    refreshed(tmp_path, monkeypatch, transport)
    assert len(transport.calls) == 6  # 3 follower attempts + 3 collector, no more


# ---- YT-02: three requests, whatever the server says ----


@pytest.mark.parametrize("status", [429, 500, 502, 503])
@pytest.mark.parametrize("failing", [CHANNELS, PLAYLIST, VIDEOS])
def test_a_transient_error_is_never_retried(status: int, failing: str) -> None:
    base = router()
    routes = dict(base.routes)
    routes[failing] = reply({"error": "busy"}, status=status)
    transport = FakeTransport(routes)
    with pytest.raises(YoutubePublicError):
        run(transport)
    hits = [c for c in transport.calls if failing.endswith(c.path.split("?")[0])]
    assert len(hits) == 1  # sent once, not three times
    assert len(transport.calls) <= 3


def test_a_whole_good_run_is_exactly_three_requests() -> None:
    transport = router()
    run(transport)
    assert len(transport.calls) == 3


# ---- YT-03: the channel answered is the channel configured ----


def test_a_response_for_another_channel_is_refused() -> None:
    other = "UC" + "z" * 22
    answer = channel_answer()
    answer["items"][0]["id"] = other
    transport = router(channel=answer)
    with pytest.raises(YoutubePublicError):
        run(transport)
    assert len(transport.calls) == 1


def test_a_response_for_the_configured_channel_is_accepted() -> None:
    assert run(router())


def test_the_kit_commands_pass_the_published_folder_to_the_youtube_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``kit pdf`` and ``kit private-measures`` refuse a YouTube history file
    inside the published folder, as the build does."""
    import argparse

    from reach_around.commands import kit as kit_command

    sentinel = object()
    seen: list[object] = []

    def spy(cfg: object, path: Path, **kw: object) -> object:
        seen.append(kw.get("published"))
        return cfg

    monkeypatch.setattr(kit_command, "load_site_config", lambda _p: sentinel)
    monkeypatch.setattr(kit_command, "feed_kit", lambda cfg, *_a: cfg)
    monkeypatch.setattr(kit_command, "feed_collected", lambda cfg, *_a, **_k: (cfg, []))
    monkeypatch.setattr(kit_command, "feed_youtube", spy)
    site_out = tmp_path / "public"
    args = argparse.Namespace(
        config=tmp_path / "site.yaml", numbers=None, site_out=site_out
    )
    assert kit_command._config(args) is sentinel
    assert seen == [site_out]
