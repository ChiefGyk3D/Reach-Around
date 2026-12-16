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

from fakenet import FakeTransport, reply
from reach_around.commands.counts import history_path
from reach_around.config import load_site_config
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
    real = tmp_path / "real"
    (real / "history").mkdir(parents=True)
    append_records(real / "history" / "h.jsonl", records(5), now=NOW)
    os.symlink(real, tmp_path / "link")
    found = read_history(
        tmp_path / "link" / "history" / "h.jsonl", within=tmp_path / "link"
    )
    assert found.records[0].value == 5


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
