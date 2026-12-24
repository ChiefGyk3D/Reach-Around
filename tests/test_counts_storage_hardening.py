# SPDX-License-Identifier: Apache-2.0
"""Regression tests for counts storage, recovery, redaction, and compare guards."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.counts as counts_cmd
import reach_around.counts.history as hist
import reach_around.counts.pending as pending_mod
from fakenet import FakeTransport, reply
from reach_around.cli import main
from reach_around.config import load_site_config
from reach_around.config.numbers import NumbersEntry
from reach_around.counts.fediverse_commit import (
    day_conflicts,
    rows_present,
    snapshot_rows,
    unit_path,
)
from reach_around.counts.fediverse_store import load_snapshots, snapshot_path
from reach_around.counts.files import plan_paths, write_atomic
from reach_around.counts.history import (
    HistoryError,
    OldCopyRemainsError,
    Record,
    RedactDurabilityError,
    append_records,
    find_stale_redaction_temps,
    find_unmarked_redaction_temps,
    plan_redaction,
    read_history,
    redact_records,
    rewrite_metadata,
)
from reach_around.counts.history_compare import compare_history
from reach_around.counts.kit_collected import feed_collected
from reach_around.counts.pending import (
    PendingError,
    pending_path,
    read_pending,
    reconcile,
    require_no_stranded,
)
from test_fediverse_commit import (
    BASE,
    CONFIG_BOTH,
    day_one,
    make,
    second_day,
)
from test_fediverse_wiring import (
    FEED,
    PROFILE,
    committed,
    frozen_clock,
)
from test_fediverse_wiring import (
    NOW as FED_NOW,
)

SHARED_FIXTURES = (frozen_clock,)

BSKY = "https://public.api.bsky.app/"
MASTO = "https://example.social/"
DAY0 = datetime(2026, 11, 19, 9, 0, tzinfo=UTC)
DAY1_AM = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
DAY1_MID = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
DAY1_PM = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
DAY1_LATE = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
HISTORY_NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)

TWO_SOURCE_CONFIG = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: bluesky, handle: "@example", url: "https://example.com/b"}
          - {platform: mastodon, handle: "@someone", url: "https://example.social/@someone"}
numbers:
  history_file: history/social.jsonl
  sources:
    - {platform: bluesky, kind: bluesky, actor: example.bsky.social}
    - {platform: mastodon, kind: mastodon, host: example.social, acct: someone}
"""


def _rec(**over: Any) -> Record:
    fields: dict[str, Any] = {
        "platform": "youtube",
        "metric": "subscribers",
        "value": 100,
        "as_of_utc": "2026-10-01T09:00:00Z",
        "source": "api",
        "run_id": "run-1",
    }
    fields.update(over)
    return Record(**fields)


def _setup_two_sources(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (root / "site.yaml").write_text(TWO_SOURCE_CONFIG, encoding="utf-8")
    (root / "history").mkdir()
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    return root


def _serve_two(
    monkeypatch: pytest.MonkeyPatch, bsky: int | None, masto: int | None
) -> None:
    routes: dict[str, Any] = {
        BSKY: (
            reply({"followersCount": bsky})
            if bsky is not None
            else reply({"error": "down"}, status=503)
        ),
        MASTO: (
            reply({"followers_count": masto})
            if masto is not None
            else reply({"error": "down"}, status=503)
        ),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))


def _fail_numbers_once(monkeypatch: pytest.MonkeyPatch) -> None:
    real = write_atomic
    armed = [True]

    def write(path: Path, text: str, **kwargs: Any) -> None:
        if armed[0] and path.name == "numbers.json":
            armed[0] = False
            raise OSError(28, "No space left on device")
        real(path, text, **kwargs)

    monkeypatch.setattr(counts_cmd, "write_atomic", write)


def _numbers_count(root: Path, platform: str) -> int:
    data = json.loads((root / "numbers.json").read_text(encoding="utf-8"))
    return int(data["platforms"][platform]["count"])


def _series_values(root: Path, platform: str, metric: str) -> list[int]:
    series = read_history(root / "history" / "social.jsonl").series(platform, metric)
    return [p.value for p in series.points()]


# --- Pending reconciliation on partial retry ---------------------------------


def test_partial_retry_retains_unresolved_pending_run_id_until_reconciled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A appends Day 1 values for both sources, then fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(root / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # Run B: bluesky fails, mastodon succeeds. Mastodon is reconciled, but
    # bluesky's Day 1 history row from Run A is still unpublished in numbers.json.
    _serve_two(monkeypatch, None, 60)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 100
    assert _numbers_count(root, "mastodon") == 60
    assert pending.exists()
    assert read_pending(pending) == run_a_ids

    # Run C: bluesky recovers with 250 while mastodon fails. Because Run A's ID
    # was retained, bluesky is corrected to 250 and the note finally clears.
    _serve_two(monkeypatch, 250, None)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 250
    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert not pending.exists()


def test_partial_retry_does_not_overwrite_already_settled_day_when_both_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A appends Day 1 values for both sources, then fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(root / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # Run B: bluesky fails, mastodon succeeds with 60. Mastodon is settled in
    # history and numbers.json; Run A stays pending for bluesky.
    _serve_two(monkeypatch, None, 60)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 100
    assert _numbers_count(root, "mastodon") == 60
    assert read_pending(pending) == run_a_ids

    # Run C: BOTH bluesky=250 and mastodon=65 succeed the same day.
    # Bluesky must reconcile to 250, while mastodon must keep Run B's settled 60
    # in history instead of emitting a spurious correction to 65.
    _serve_two(monkeypatch, 250, 65)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_OK
    )
    assert _numbers_count(root, "bluesky") == 250
    assert _numbers_count(root, "mastodon") == 65
    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert not pending.exists()


def test_partial_retry_crash_before_settle_still_retains_unresolved_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )

    # Run B writes numbers.json (mastodon=60, bluesky still 100) then crashes
    # before settling the pending note.
    _serve_two(monkeypatch, None, 60)
    real_write = write_atomic

    def crash_after_numbers(path: Path, text: str, **kwargs: Any) -> None:
        real_write(path, text, **kwargs)
        if path.name == "numbers.json":
            raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", crash_after_numbers)
        with pytest.raises(KeyboardInterrupt):
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
            )

    # Run C: bluesky succeeds with 250. Run A's ID must still be live so Day 1
    # bluesky is reconciled to 250.
    _serve_two(monkeypatch, 250, None)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 250
    assert _series_values(root, "bluesky", "followers") == [100, 250]


def test_partial_retry_retains_pending_id_across_intervening_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A appends Day 1 values for both sources, then fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(root / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # An intervening manual correction gives Day 1 bluesky a new standing value
    # with a different run ID while numbers.json still holds Day 0's value.
    assert (
        main(
            [
                "counts",
                "history-add",
                "--config",
                str(root / "site.yaml"),
                "--platform",
                "bluesky",
                "--metric",
                "followers",
                "--value",
                "220",
                "--as-of",
                "2026-11-20T09:00:00Z",
                "--source",
                "api",
                "--correction",
                "--note",
                "intervening manual correction",
            ]
        )
        == 0
    )
    assert _series_values(root, "bluesky", "followers") == [100, 220]
    assert _numbers_count(root, "bluesky") == 100

    # Run B: bluesky fails, mastodon succeeds. Because bluesky Day 1 was opened
    # by Run A and numbers.json is still stale, Run A's pending ID must remain.
    _serve_two(monkeypatch, None, 60)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 100
    assert _numbers_count(root, "mastodon") == 60
    assert pending.exists()
    assert read_pending(pending) == run_a_ids

    # Run C: bluesky recovers with a third value (250). History and numbers.json
    # must reconcile to 250 instead of diverging (220 vs 250), then clear pending.
    _serve_two(monkeypatch, 250, None)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 250
    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert not pending.exists()


def test_intervening_correction_reconciles_back_to_original_pending_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A appends bluesky=200 and mastodon=55, then fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )

    # Intervening manual correction changes standing Day 1 bluesky to 220.
    assert (
        main(
            [
                "counts",
                "history-add",
                "--config",
                str(root / "site.yaml"),
                "--platform",
                "bluesky",
                "--metric",
                "followers",
                "--value",
                "220",
                "--as-of",
                "2026-11-20T09:00:00Z",
                "--source",
                "api",
                "--correction",
                "--note",
                "intervening manual correction",
            ]
        )
        == 0
    )

    # Partial retry reconciles mastodon only and keeps Run A pending.
    _serve_two(monkeypatch, None, 60)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )

    # Run C fetches 200 (matching Run A's original value, not standing 220).
    # Reconciliation must compare against standing 220 and append a correction.
    _serve_two(monkeypatch, 200, None)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 200
    assert _series_values(root, "bluesky", "followers") == [100, 200]
    assert not pending_path(root / "numbers.json").exists()


def test_unresolved_ids_tracks_pending_owner_and_standing_consistency() -> None:
    from reach_around.config.numbers import NumbersEntry
    from reach_around.counts.history import History
    from reach_around.counts.pending import unresolved_ids

    day1_rec = _rec(
        platform="bluesky",
        metric="followers",
        value=200,
        as_of_utc="2026-11-20T09:00:00Z",
        source="api",
        run_id="run-a",
    )
    manual_corr = _rec(
        platform="bluesky",
        metric="followers",
        value=220,
        as_of_utc="2026-11-20T09:00:00Z",
        source="api",
        run_id="run-manual",
        type="correction",
        note="manual fix",
    )
    history = History(records=(day1_rec, manual_corr))

    # Stale Day 0 numbers -> run-a stays unresolved.
    stale_numbers = {"bluesky": NumbersEntry(100, DAY0, "api")}
    assert unresolved_ids(history, ["run-a"], [], stale_numbers) == ["run-a"]

    # Day 1 numbers matching Run A's old 200 (not standing 220) -> still unresolved.
    old_value_numbers = {"bluesky": NumbersEntry(200, DAY1_AM, "api")}
    assert unresolved_ids(history, ["run-a"], [], old_value_numbers) == ["run-a"]

    # Day 1 numbers matching standing 220 -> resolved.
    matching_numbers = {"bluesky": NumbersEntry(220, DAY1_AM, "api")}
    assert unresolved_ids(history, ["run-a"], [], matching_numbers) == []

    # Proposed record in records must also agree with numbers when supplied.
    proposed_250 = _rec(
        platform="bluesky",
        metric="followers",
        value=250,
        as_of_utc="2026-11-20T15:00:00Z",
        source="api",
        run_id="run-c",
    )
    assert unresolved_ids(history, ["run-a"], [proposed_250], stale_numbers) == [
        "run-a"
    ]
    assert (
        unresolved_ids(
            history,
            ["run-a"],
            [proposed_250],
            {"bluesky": NumbersEntry(250, DAY1_PM, "api")},
        )
        == []
    )

    # Hand-kept history record matches numbers.json source="hand".
    hand_rec = _rec(
        platform="linkedin",
        metric="followers",
        value=500,
        as_of_utc="2026-11-20T00:00:00Z",
        source="hand_kept",
        run_id="run-hand",
    )
    hand_history = History(records=(hand_rec,))
    assert (
        unresolved_ids(
            hand_history,
            ["run-hand"],
            [],
            {"linkedin": NumbersEntry(500, DAY1_AM, "hand")},
        )
        == []
    )
    assert unresolved_ids(
        hand_history,
        ["run-hand"],
        [],
        {"linkedin": NumbersEntry(400, DAY1_AM, "hand")},
    ) == ["run-hand"]

    # An untagged hand-typed entry (source=None) must NOT falsely resolve an
    # "api" pending record or suppress reconciling it, while it DOES match a
    # "hand_kept" record.
    api_only = History(records=(day1_rec,))
    untagged_api_match = {"bluesky": NumbersEntry(200, DAY1_AM, None)}
    assert unresolved_ids(api_only, ["run-a"], [], untagged_api_match) == ["run-a"]
    reconciled = reconcile(
        api_only,
        ["run-a"],
        [proposed_250],
        numbers=untagged_api_match,
    )
    assert len(reconciled) == 1
    assert reconciled[0].type == "correction"
    assert reconciled[0].value == 250

    untagged_hand_match = {"linkedin": NumbersEntry(500, DAY1_AM, None)}
    assert unresolved_ids(hand_history, ["run-hand"], [], untagged_hand_match) == []


def test_counts_import_partial_retry_reconciles_and_keeps_settled_hand_kept_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: linkedin, handle: "@example", url: "https://linkedin.com/in/example"}
          - {platform: kick, handle: "@example", url: "https://kick.com/example"}
numbers:
  history_file: history/social.jsonl
"""
    (tmp_path / "site.yaml").write_text(cfg, encoding="utf-8")
    (tmp_path / "history").mkdir()
    csv_path = tmp_path / "import.csv"

    # Day 0 import commits both platforms.
    csv_path.write_text(
        "platform,metric,value,as_of\n"
        "linkedin,followers,100,2026-11-19\n"
        "kick,followers,50,2026-11-19\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )

    # Import A appends Day 1 for both, then fails writing numbers.json.
    csv_path.write_text(
        "platform,metric,value,as_of\n"
        "linkedin,followers,200,2026-11-20\n"
        "kick,followers,55,2026-11-20\n",
        encoding="utf-8",
    )
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(tmp_path / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # Import B settles only kick=60; linkedin remains pending.
    csv_path.write_text(
        "platform,metric,value,as_of\nkick,followers,60,2026-11-20\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )
    assert _numbers_count(tmp_path, "linkedin") == 100
    assert _numbers_count(tmp_path, "kick") == 60
    assert read_pending(pending) == run_a_ids

    # Import C imports BOTH linkedin=250 and kick=65 the same day: linkedin
    # reconciles to 250, kick keeps settled 60 in history, pending clears.
    csv_path.write_text(
        "platform,metric,value,as_of\n"
        "linkedin,followers,250,2026-11-20\n"
        "kick,followers,65,2026-11-20\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )
    assert _numbers_count(tmp_path, "linkedin") == 250
    assert _numbers_count(tmp_path, "kick") == 65
    assert _series_values(tmp_path, "linkedin", "followers") == [100, 250]
    assert _series_values(tmp_path, "kick", "followers") == [50, 60]
    assert not pending.exists()


@pytest.mark.parametrize("outcome", ["both_succeed_d1", "mastodon_fails_d2"])
def test_partial_retry_four_runs_preserves_settled_day_and_clears_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A (Day 1 AM): appends bluesky=200 and mastodon=55, fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(root / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # Run B (Day 1 MID): bluesky fails, mastodon=60 succeeds and settles in history.
    _serve_two(monkeypatch, None, 60)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 100
    assert _numbers_count(root, "mastodon") == 60
    assert read_pending(pending) == run_a_ids

    # Run C (Day 1 PM): bluesky still fails, mastodon=65 succeeds. History keeps 60
    # while numbers.json advances to 65.
    _serve_two(monkeypatch, None, 65)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _numbers_count(root, "bluesky") == 100
    assert _numbers_count(root, "mastodon") == 65
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert read_pending(pending) == run_a_ids

    if outcome == "both_succeed_d1":
        # Run D1: bluesky=250 and mastodon=70 both succeed. Bluesky reconciles
        # to 250, mastodon keeps settled 60 in history (not 70), pending clears.
        _serve_two(monkeypatch, 250, 70)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_OK
        )
        assert _numbers_count(root, "bluesky") == 250
        assert _numbers_count(root, "mastodon") == 70
    else:
        # Run D2: bluesky=250 recovers while mastodon fails. Bluesky reconciles to
        # 250, mastodon stays settled at 60 in history (65 in numbers.json), and
        # run_a is cleared instead of staying stuck in .numbers.json.pending.
        _serve_two(monkeypatch, 250, None)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_SOURCE_FAILED
        )
        assert _numbers_count(root, "bluesky") == 250
        assert _numbers_count(root, "mastodon") == 65

    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert not pending.exists()


@pytest.mark.parametrize("outcome", ["both_succeed_d1", "mastodon_fails_d2"])
def test_partial_retry_four_runs_same_value_without_correction_preserves_settled_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    # Run A: bluesky=200, mastodon=55; fails writing numbers.json.
    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )

    # Run B: bluesky fails, mastodon=55 (matches Run A, so no correction appended).
    _serve_two(monkeypatch, None, 55)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )

    # Run C: bluesky fails, mastodon=65 updates numbers.json while history keeps 55.
    _serve_two(monkeypatch, None, 65)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert _series_values(root, "mastodon", "followers") == [50, 55]

    if outcome == "both_succeed_d1":
        _serve_two(monkeypatch, 250, 70)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_OK
        )
        assert _numbers_count(root, "mastodon") == 70
    else:
        _serve_two(monkeypatch, 250, None)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_SOURCE_FAILED
        )
        assert _numbers_count(root, "mastodon") == 65

    assert _numbers_count(root, "bluesky") == 250
    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 55]
    assert not pending_path(root / "numbers.json").exists()


@pytest.mark.parametrize("outcome", ["both_succeed_d1", "mastodon_fails_d2"])
def test_partial_retry_four_runs_crash_before_retain_preserves_settled_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = _setup_two_sources(tmp_path, monkeypatch)
    _serve_two(monkeypatch, 100, 50)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY0
        )
        == 0
    )

    _serve_two(monkeypatch, 200, 55)
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_AM
        )
        == counts_cmd.EXIT_WRITE
    )

    real_write = write_atomic

    def crash_after_numbers(path: Path, text: str, **kwargs: Any) -> None:
        real_write(path, text, **kwargs)
        if path.name == "numbers.json":
            raise KeyboardInterrupt

    # Run B writes numbers.json (mastodon=60) and crashes before retain_pending.
    _serve_two(monkeypatch, None, 60)
    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", crash_after_numbers)
        with pytest.raises(KeyboardInterrupt):
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_MID
            )

    # Run C writes numbers.json (mastodon=65) and ALSO crashes before retain_pending.
    _serve_two(monkeypatch, None, 65)
    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", crash_after_numbers)
        with pytest.raises(KeyboardInterrupt):
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_PM
            )

    if outcome == "both_succeed_d1":
        _serve_two(monkeypatch, 250, 70)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_OK
        )
        assert _numbers_count(root, "mastodon") == 70
    else:
        _serve_two(monkeypatch, 250, None)
        assert (
            counts_cmd.run_refresh(
                root / "site.yaml", None, None, False, env={}, now=lambda: DAY1_LATE
            )
            == counts_cmd.EXIT_SOURCE_FAILED
        )
        assert _numbers_count(root, "mastodon") == 65

    assert _numbers_count(root, "bluesky") == 250
    assert _series_values(root, "bluesky", "followers") == [100, 250]
    assert _series_values(root, "mastodon", "followers") == [50, 60]
    assert not pending_path(root / "numbers.json").exists()


@pytest.mark.parametrize("outcome", ["both_imported_d1", "kick_omitted_d2"])
def test_counts_import_four_runs_preserves_settled_day_and_clears_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    cfg = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: linkedin, handle: "@example", url: "https://linkedin.com/in/example"}
          - {platform: kick, handle: "@example", url: "https://kick.com/example"}
numbers:
  history_file: history/social.jsonl
"""
    (tmp_path / "site.yaml").write_text(cfg, encoding="utf-8")
    (tmp_path / "history").mkdir()
    csv_path = tmp_path / "import.csv"

    csv_path.write_text(
        "platform,metric,value,as_of\n"
        "linkedin,followers,100,2026-11-19\n"
        "kick,followers,50,2026-11-19\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )

    # Import A: appends Day 1 for both, fails writing numbers.json.
    csv_path.write_text(
        "platform,metric,value,as_of\n"
        "linkedin,followers,200,2026-11-20\n"
        "kick,followers,55,2026-11-20\n",
        encoding="utf-8",
    )
    _fail_numbers_once(monkeypatch)
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == counts_cmd.EXIT_WRITE
    )
    pending = pending_path(tmp_path / "numbers.json")
    run_a_ids = read_pending(pending)
    assert len(run_a_ids) == 1

    # Import B: settles kick=60; linkedin remains pending.
    csv_path.write_text(
        "platform,metric,value,as_of\nkick,followers,60,2026-11-20\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )
    assert read_pending(pending) == run_a_ids

    # Import C: kick moves to 65 while linkedin still pending.
    csv_path.write_text(
        "platform,metric,value,as_of\nkick,followers,65,2026-11-20\n",
        encoding="utf-8",
    )
    assert (
        counts_cmd.run_import(
            tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
        )
        == 0
    )
    assert _numbers_count(tmp_path, "kick") == 65
    assert _series_values(tmp_path, "kick", "followers") == [50, 60]
    assert read_pending(pending) == run_a_ids

    if outcome == "both_imported_d1":
        csv_path.write_text(
            "platform,metric,value,as_of\n"
            "linkedin,followers,250,2026-11-20\n"
            "kick,followers,70,2026-11-20\n",
            encoding="utf-8",
        )
        assert (
            counts_cmd.run_import(
                tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
            )
            == 0
        )
        assert _numbers_count(tmp_path, "kick") == 70
    else:
        csv_path.write_text(
            "platform,metric,value,as_of\nlinkedin,followers,250,2026-11-20\n",
            encoding="utf-8",
        )
        assert (
            counts_cmd.run_import(
                tmp_path / "site.yaml", csv_path, None, False, today=DAY1_AM.date()
            )
            == 0
        )
        assert _numbers_count(tmp_path, "kick") == 65

    assert _numbers_count(tmp_path, "linkedin") == 250
    assert _series_values(tmp_path, "linkedin", "followers") == [100, 250]
    assert _series_values(tmp_path, "kick", "followers") == [50, 60]
    assert not pending.exists()


def test_pending_note_settled_validation_bounds_and_withdraw(tmp_path: Path) -> None:
    note_path = tmp_path / ".numbers.json.pending"
    settled_key = ("mastodon", "followers", "2026-11-20", "api")

    # Round-trip settled keys through mark_pending, retain_pending, withdraw_pending.
    nonce1 = pending_mod.mark_pending(
        note_path, ["run-a"], "run-b", settled=(settled_key,)
    )
    loaded = pending_mod.read_note(note_path)
    assert loaded.ids == ["run-a", "run-b"]
    assert loaded.settled == (settled_key,)

    pending_mod.retain_pending(note_path, nonce1, ["run-a"], settled=(settled_key,))
    retained = pending_mod.read_note(note_path)
    assert retained.ids == ["run-a"]
    assert retained.settled == (settled_key,)

    nonce2 = pending_mod.mark_pending(
        note_path, retained.ids, "run-c", settled=retained.settled
    )
    pending_mod.withdraw_pending(note_path, nonce2, retained)
    restored = pending_mod.read_note(note_path)
    assert restored.ids == ["run-a"]
    assert restored.settled == (settled_key,)

    # Hostile or malformed settled lines must be rejected without modifying the note.
    for bad in (
        "run-a\nsettled mastodon followers 2026-02-30 api\n",
        "run-a\nsettled mastodon views 2026-11-20 api\n",
        "run-a\nsettled mastodon followers 2026-11-20 imported\n",
        "run-a\nsettled Mastodon followers 2026-11-20 api\n",
        (
            "run-a\n"
            "settled mastodon followers 2026-11-20 api\n"
            "settled mastodon followers 2026-11-20 api\n"
        ),
        "settled mastodon followers 2026-11-20 api\n",
    ):
        note_path.write_text(bad, encoding="ascii")
        with pytest.raises(PendingError):
            pending_mod.read_note(note_path)

    # Exceeding MAX_SETTLED on read or write is refused.
    too_many = tuple(
        (f"plat-{i}", "followers", "2026-11-20", "api")
        for i in range(pending_mod.MAX_SETTLED + 1)
    )
    note_path.write_text(
        "run-a\n" + "".join(f"settled {p} {m} {d} {s}\n" for p, m, d, s in too_many),
        encoding="ascii",
    )
    with pytest.raises(PendingError):
        pending_mod.read_note(note_path)

    note_path.unlink()
    with pytest.raises(PendingError):
        pending_mod.mark_pending(note_path, ["run-a"], "run-b", settled=too_many)
    assert not note_path.exists()

    # Exceeding MAX_BYTES on write is refused before writing an unreadable note.
    long_keys = tuple(
        (f"p{i:02d}-" + "a" * 36, "subscribers", "2026-11-20", "hand_kept")
        for i in range(pending_mod.MAX_SETTLED)
    )
    with pytest.raises(PendingError):
        pending_mod.mark_pending(note_path, ["run-a"], "run-b", settled=long_keys)
    assert not note_path.exists()


# --- Snapshot commit dir fsync durability failure ----------------------------


@pytest.mark.usefixtures("frozen_clock")
def test_commit_dir_fsync_failure_retains_unit_note_and_blocks_false_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    root = make(tmp_path / "root", CONFIG_BOTH)
    assert day_one(root) == 3
    snap = root / "numbers.fediverse.json"
    numbers = root / "numbers.json"
    snap_before = snap.read_bytes()
    numbers_before = numbers.read_bytes()

    real_replace = os.replace
    real_fsync = os.fsync
    armed = [False]

    def replace(src: str, dst: str, **kwargs: Any) -> None:
        real_replace(src, dst, **kwargs)
        if dst == snap.name and src.endswith(".staged"):
            armed[0] = True

    def fsync(fd: int) -> None:
        if armed[0]:
            armed[0] = False
            raise OSError(5, "I/O error")
        real_fsync(fd)

    with monkeypatch.context() as m:
        m.setattr("reach_around.counts.files.os.replace", replace)
        m.setattr("reach_around.counts.files.os.fsync", fsync)
        assert second_day(root, likes=77) == counts_cmd.EXIT_WRITE

    # The rename succeeded, numbers did not update, and the unit note MUST stay.
    assert snap.read_bytes() != snap_before
    assert numbers.read_bytes() == numbers_before
    assert unit_path(numbers).exists()
    assert committed(root) is False

    # A follow-up run where all sources fail repairs snapshot history rows, but
    # must NOT flip status to committed: true while numbers.json is still old.
    down = FakeTransport(
        {
            PROFILE: reply({"error": "down"}, status=503),
            FEED: reply({"error": "down"}, status=503),
            "https://social.example/": reply({"error": "down"}, status=503),
        }
    )
    moment = BASE + timedelta(days=1)
    assert (
        counts_cmd.run_refresh(
            root / "site.yaml",
            None,
            None,
            False,
            env={},
            transport=down,
            now=lambda: moment,
        )
        == counts_cmd.EXIT_SOURCE_FAILED
    )
    assert numbers.read_bytes() == numbers_before
    assert committed(root) is False

    # Once a run succeeds and writes numbers.json, the unit settles.
    assert second_day(root, likes=77) == 3
    assert committed(root) is True


# --- Redaction refuses multi-link history inodes -----------------------------


def test_redaction_refused_when_history_has_extra_hardlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = 987654321
    path = tmp_path / "social.jsonl"
    append_records(
        path,
        [
            _rec(as_of_utc="2026-10-01T09:00:00Z", value=secret),
            _rec(as_of_utc="2026-10-02T09:00:00Z", value=200),
        ],
        now=HISTORY_NOW,
    )
    before = path.read_bytes()
    alias = tmp_path / "alias.jsonl"
    os.link(path, alias)

    plan = plan_redaction(
        read_history(path), platform="youtube", source="api", before="2026-10-02"
    )
    with pytest.raises(HistoryError, match="hard link"):
        redact_records(
            path,
            plan,
            reason="platform_expiry",
            trigger_date="2026-10-20",
            now=HISTORY_NOW,
            confirm=True,
        )
    assert path.read_bytes() == before
    assert alias.read_bytes() == before
    assert [p.name for p in sorted(tmp_path.iterdir())] == [
        ".social.jsonl.lock",
        "alias.jsonl",
        "social.jsonl",
    ]

    # CLI with --derived also refuses, leaks no value, and discards staged manifest.
    code = main(
        [
            "counts",
            "history-redact",
            "--file",
            str(path),
            "--platform",
            "youtube",
            "--before",
            "2026-10-02",
            "--reason",
            "platform_expiry",
            "--trigger-date",
            "2026-10-20",
            "--derived",
            "--confirm",
        ]
    )
    err = capsys.readouterr().err
    assert code == counts_cmd.EXIT_WRITE
    assert "hard link" in err
    assert str(secret) not in err
    assert path.read_bytes() == before
    redactions = tmp_path / "redactions"
    assert not list(redactions.glob("*")) if redactions.exists() else True

    # Removing the extra hard link allows redaction to succeed.
    alias.unlink()
    assert (
        redact_records(
            path,
            plan,
            reason="platform_expiry",
            trigger_date="2026-10-20",
            now=HISTORY_NOW,
            confirm=True,
        )
        == 1
    )
    assert str(secret).encode() not in path.read_bytes()


def test_redaction_mid_flight_hardlink_race_raises_durability_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = 987654321
    path = tmp_path / "social.jsonl"
    append_records(
        path,
        [
            _rec(as_of_utc="2026-10-01T09:00:00Z", value=secret),
            _rec(as_of_utc="2026-10-02T09:00:00Z", value=200),
        ],
        now=HISTORY_NOW,
    )
    alias = tmp_path / "race-alias.jsonl"

    def link_before_exchange(stage: str) -> None:
        if stage == "redact" and not alias.exists():
            os.link(path, alias)

    plan = plan_redaction(
        read_history(path), platform="youtube", source="api", before="2026-10-02"
    )
    with monkeypatch.context() as m:
        m.setattr(hist, "_before_mutation", link_before_exchange)
        with pytest.raises(RedactDurabilityError, match="hard link"):
            redact_records(
                path,
                plan,
                reason="platform_expiry",
                trigger_date="2026-10-20",
                now=HISTORY_NOW,
                confirm=True,
            )
    assert str(secret).encode() not in path.read_bytes()
    assert alias.exists()
    assert str(secret).encode() in alias.read_bytes()

    # CLI path exits with EXIT_REPLACED_UNSURE and leaks no secret value.
    path2 = tmp_path / "cli" / "social.jsonl"
    path2.parent.mkdir()
    append_records(
        path2,
        [
            _rec(as_of_utc="2026-10-01T09:00:00Z", value=secret),
            _rec(as_of_utc="2026-10-02T09:00:00Z", value=200),
        ],
        now=HISTORY_NOW,
    )
    alias2 = path2.parent / "race-alias.jsonl"

    def link_cli(stage: str) -> None:
        if stage == "redact" and not alias2.exists():
            os.link(path2, alias2)

    with monkeypatch.context() as m:
        m.setattr(hist, "_before_mutation", link_cli)
        code = main(
            [
                "counts",
                "history-redact",
                "--file",
                str(path2),
                "--platform",
                "youtube",
                "--before",
                "2026-10-02",
                "--reason",
                "platform_expiry",
                "--trigger-date",
                "2026-10-20",
                "--confirm",
            ]
        )
    err = capsys.readouterr().err
    assert code == counts_cmd.EXIT_REPLACED_UNSURE
    assert "hard link" in err
    assert str(secret) not in err
    assert alias2.exists()


def test_redaction_post_unlink_fstat_error_does_not_retry_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = 987654321
    path = tmp_path / "social.jsonl"
    append_records(
        path,
        [
            _rec(as_of_utc="2026-10-01T09:00:00Z", value=secret),
            _rec(as_of_utc="2026-10-02T09:00:00Z", value=200),
        ],
        now=HISTORY_NOW,
    )
    plan = plan_redaction(
        read_history(path), platform="youtube", source="api", before="2026-10-02"
    )

    real_unlink = os.unlink
    real_fstat = os.fstat
    temp_unlink_calls: list[str] = []
    fail_next_fstat = [False]

    def spy_unlink(name: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(name, str) and ".redact-" in name and name.endswith(".tmp"):
            temp_unlink_calls.append(name)
            real_unlink(name, *args, **kwargs)
            fail_next_fstat[0] = True
            return
        real_unlink(name, *args, **kwargs)

    def fail_fstat(fd: int) -> os.stat_result:
        if fail_next_fstat[0]:
            fail_next_fstat[0] = False
            raise OSError(5, "I/O error")
        return real_fstat(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "unlink", spy_unlink)
        m.setattr(os, "fstat", fail_fstat)
        with pytest.raises(RedactDurabilityError) as exc_info:
            redact_records(
                path,
                plan,
                reason="platform_expiry",
                trigger_date="2026-10-20",
                now=HISTORY_NOW,
                confirm=True,
            )

    assert not isinstance(exc_info.value, OldCopyRemainsError)
    assert len(temp_unlink_calls) == 1
    assert not (tmp_path / temp_unlink_calls[0]).exists()
    assert str(secret).encode() not in path.read_bytes()


# --- Fediverse snapshot vs history standing value equality -------------------


@pytest.mark.usefixtures("frozen_clock")
def test_unit_state_and_rows_present_detect_value_mismatch_and_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    root = make(tmp_path / "root", CONFIG_BOTH)
    assert day_one(root) == 3
    paths = plan_paths(root / "site.yaml", None)
    snap = snapshot_path(paths.target)
    history_file = root / "history" / "social.jsonl"
    snapshots = load_snapshots(snap)
    rows = snapshot_rows(snapshots, "r-check", BASE.date())

    # Replace history with a valid file holding a different favorites_30d value
    # for the exact same platform, metric, and UTC day.
    history_file.unlink()
    diverged = [
        Record(
            platform=r.platform,
            metric=r.metric,
            value=99 if r.metric == "favorites_30d" else r.value,
            as_of_utc=r.as_of_utc,
            source=r.source,
            run_id="r-other",
        )
        for r in rows
    ]
    append_records(history_file, diverged, now=FED_NOW)
    held = read_history(history_file)
    assert rows_present(held, rows) is False
    missing, late, agree = counts_cmd._unit_state(
        paths, history_file, snap, BASE, "r-check"
    )
    assert missing == []
    assert late == []
    assert agree is False

    # A correction bringing the standing value back to 9 makes the unit agree.
    fav = next(r for r in diverged if r.metric == "favorites_30d")
    append_records(
        history_file,
        [
            Record(
                platform=fav.platform,
                metric=fav.metric,
                value=9,
                as_of_utc=fav.as_of_utc,
                source=fav.source,
                run_id="r-fix",
                type="correction",
                note="matches snapshot",
            )
        ],
        now=FED_NOW,
    )
    assert rows_present(read_history(history_file), rows) is True
    assert counts_cmd._unit_state(paths, history_file, snap, BASE, "r-check")[2] is True

    # A later correction diverging again flips agreement back to False.
    append_records(
        history_file,
        [
            Record(
                platform=fav.platform,
                metric=fav.metric,
                value=42,
                as_of_utc=fav.as_of_utc,
                source=fav.source,
                run_id="r-fix-2",
                type="correction",
                note="diverges again",
            )
        ],
        now=FED_NOW,
    )
    assert rows_present(read_history(history_file), rows) is False
    assert (
        counts_cmd._unit_state(paths, history_file, snap, BASE, "r-check")[2] is False
    )

    # A tombstone for that day also disagrees and flags a day conflict.
    plan = plan_redaction(
        read_history(history_file),
        platform="bluesky",
        metric="favorites_30d",
        source="api",
    )
    redact_records(
        history_file,
        plan,
        reason="platform_expiry",
        trigger_date=BASE.strftime("%Y-%m-%d"),
        now=FED_NOW,
        confirm=True,
    )
    tombstoned_history = read_history(history_file)
    assert rows_present(tombstoned_history, rows) is False
    assert day_conflicts(tombstoned_history, rows) == {"bluesky"}
    missing, _, agree = counts_cmd._unit_state(
        paths, history_file, snap, BASE, "r-check"
    )
    assert missing == []
    assert agree is False


# --- history-compare requires both numbers inputs on rewrite -----------------


def test_history_compare_rewrite_requires_both_numbers_inputs(tmp_path: Path) -> None:
    path = tmp_path / "h.jsonl"
    for n in range(1, 21):
        append_records(
            path,
            [_rec(as_of_utc=f"2026-10-{n:02d}T09:00:00Z", value=50000 + n)],
            now=HISTORY_NOW,
        )
    old = path.read_bytes()
    plan = plan_redaction(
        read_history(path), platform="youtube", source="api", before="2026-10-02"
    )
    redact_at = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    redact_records(
        path,
        plan,
        reason="platform_expiry",
        trigger_date="2026-10-20",
        now=redact_at,
        confirm=True,
        derived=True,
    )
    new = path.read_bytes()
    run_id, _, manifest_text = rewrite_metadata(
        [r.key for r in plan], "platform_expiry", "2026-10-20", "2026-11-25"
    )
    manifest = manifest_text.encode("ascii")
    manifest_name = f"{run_id}.manifest"
    empty_numbers = json.dumps({"version": 1, "platforms": {}}).encode("ascii") + b"\n"

    # Both omitted -> refused.
    with pytest.raises(HistoryError, match="numbers"):
        compare_history(
            old,
            new,
            allow_tombstones=True,
            manifest=manifest,
            manifest_name=manifest_name,
            pr_day="2026-11-25",
        )
    # One-sided omissions -> refused even when the present side is empty.
    with pytest.raises(HistoryError, match="numbers"):
        compare_history(
            old,
            new,
            allow_tombstones=True,
            manifest=manifest,
            manifest_name=manifest_name,
            pr_day="2026-11-25",
            numbers_old=empty_numbers,
            numbers_new=None,
        )
    with pytest.raises(HistoryError, match="numbers"):
        compare_history(
            old,
            new,
            allow_tombstones=True,
            manifest=manifest,
            manifest_name=manifest_name,
            pr_day="2026-11-25",
            numbers_old=None,
            numbers_new=empty_numbers,
        )
    # Providing both succeeds.
    assert (
        compare_history(
            old,
            new,
            allow_tombstones=True,
            manifest=manifest,
            manifest_name=manifest_name,
            pr_day="2026-11-25",
            numbers_old=empty_numbers,
            numbers_new=empty_numbers,
        ).mode
        == "rewrite"
    )

    # CLI omitting both numbers inputs must refuse a rewrite (exit 1), while an
    # append-only compare still exits 0 without numbers inputs.
    old_file = tmp_path / "old.jsonl"
    new_file = tmp_path / "new.jsonl"
    man_file = tmp_path / manifest_name
    old_file.write_bytes(old)
    new_file.write_bytes(new)
    man_file.write_bytes(manifest)
    assert (
        main(
            [
                "counts",
                "history-compare",
                "--old",
                str(old_file),
                "--new",
                str(new_file),
                "--allow-tombstones",
                "--manifest",
                str(man_file),
                "--manifest-name",
                manifest_name,
                "--pr-day",
                "2026-11-25",
            ]
        )
        == counts_cmd.EXIT_WRITE
    )
    assert (
        main(
            [
                "counts",
                "history-compare",
                "--old",
                str(old_file),
                "--new",
                str(old_file),
            ]
        )
        == 0
    )


# --- Confined traversal below trusted root for ordinary history opens --------


def test_ordinary_history_read_and_append_refuse_swapped_ancestor_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "inst"
    nested = root / "nested" / "sub"
    nested.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    outside_history = outside / "sub" / "social.jsonl"
    append_records(
        outside_history,
        [_rec(as_of_utc="2026-10-01T09:00:00Z", value=777)],
        now=HISTORY_NOW,
    )
    outside_before = outside_history.read_bytes()

    cfg_text = TWO_SOURCE_CONFIG.replace(
        "history_file: history/social.jsonl",
        "history_file: nested/sub/social.jsonl",
    )
    cfg_path = root / "site.yaml"
    cfg_path.write_text(cfg_text, encoding="utf-8")

    # Direct append_records with within=root refuses an ancestor symlink swap.
    target = nested / "social.jsonl"
    shutil.rmtree(root / "nested")
    (root / "nested").symlink_to(outside)
    with pytest.raises(HistoryError):
        read_history(target, within=root)
    with pytest.raises(HistoryError):
        append_records(
            target,
            [_rec(as_of_utc="2026-10-02T09:00:00Z", value=888)],
            now=HISTORY_NOW,
            within=root,
        )
    assert outside_history.read_bytes() == outside_before

    # End-to-end run_refresh: swap nested -> outside AFTER history_path validates.
    (root / "nested").unlink()
    nested.mkdir(parents=True)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    real_history_path = counts_cmd.history_path

    def swap_after_check(*args: Any, **kwargs: Any) -> Path | None:
        resolved = real_history_path(*args, **kwargs)
        shutil.rmtree(root / "nested")
        (root / "nested").symlink_to(outside)
        return resolved

    _serve_two(monkeypatch, 123, 456)
    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "history_path", swap_after_check)
        code = counts_cmd.run_refresh(
            cfg_path, None, None, False, env={}, now=lambda: DAY1_AM
        )
    assert code == counts_cmd.EXIT_WRITE
    assert outside_history.read_bytes() == outside_before

    # Sibling kit_collected.feed_collected also refuses a swapped ancestor.
    (root / "nested").unlink()
    nested.mkdir(parents=True)
    kit_cfg_text = (
        cfg_text + "\nkit:\n  title: Kit\n  about: About\n  contact: a@example.com\n"
    )
    cfg_path.write_text(kit_cfg_text, encoding="utf-8")
    loaded = load_site_config(cfg_path)
    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "history_path", swap_after_check)
        _, warnings = feed_collected(loaded, cfg_path, DAY1_AM.date())
    assert any("could not be read" in w for w in warnings)


# --- Bounded directory scans for .take and redaction temps -------------------


def test_bounded_directory_scans_for_pending_take_and_redaction_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(25):
        (tmp_path / f"filler-{i:03d}.txt").write_text("x", encoding="ascii")

    monkeypatch.setattr(pending_mod, "MAX_DIR_ENTRIES", 20)
    with pytest.raises(PendingError, match="too many"):
        require_no_stranded(pending_path(tmp_path / "numbers.json"))

    hist_file = tmp_path / "h.jsonl"
    append_records(hist_file, [_rec()], now=HISTORY_NOW)
    monkeypatch.setattr(hist, "MAX_DIR_ENTRIES", 20)
    with pytest.raises(HistoryError, match="too many"):
        find_stale_redaction_temps(hist_file)
    with pytest.raises(HistoryError, match="too many"):
        find_unmarked_redaction_temps(hist_file)

    # Matching temp cap also fails closed even when total directory entries fit.
    small = tmp_path / "small"
    small.mkdir()
    small_hist = small / "h.jsonl"
    append_records(small_hist, [_rec()], now=HISTORY_NOW)
    for i in range(5):
        (small / f".h.jsonl.redact-{i:08x}.tmp").write_text("x", encoding="ascii")
    monkeypatch.setattr(hist, "MAX_DIR_ENTRIES", 1000)
    monkeypatch.setattr(hist, "MAX_REDACTION_TEMPS", 4)
    with pytest.raises(HistoryError, match="too many"):
        find_stale_redaction_temps(small_hist)
    with pytest.raises(HistoryError, match="too many"):
        find_unmarked_redaction_temps(small_hist)


# --- Short pread + EOF / mid-read size or identity change --------------------


def test_read_history_refuses_file_truncated_or_grown_mid_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "h.jsonl"
    for n in range(1, 6):
        append_records(
            path,
            [_rec(as_of_utc=f"2026-10-{n:02d}T09:00:00Z", value=100 + n)],
            now=HISTORY_NOW,
        )
    full_bytes = path.read_bytes()
    first_line_len = full_bytes.index(b"\n") + 1

    # Case 1: file is truncated to a valid newline-terminated prefix after a
    # short pread, so the next pread returns EOF.
    real_pread = os.pread
    step = [0]

    def short_then_truncate(fd: int, length: int, offset: int) -> bytes:
        step[0] += 1
        if step[0] == 1:
            chunk = real_pread(fd, first_line_len, offset)
            os.truncate(path, first_line_len)
            return chunk
        return real_pread(fd, length, offset)

    with monkeypatch.context() as m:
        m.setattr(os, "pread", short_then_truncate)
        with pytest.raises(HistoryError, match="changed while it was read"):
            read_history(path)

    # Case 2: file grows after the initial fstat / during the read.
    path.write_bytes(full_bytes)
    grown = [False]

    def grow_on_read(fd: int, length: int, offset: int) -> bytes:
        data = real_pread(fd, length, offset)
        if not grown[0]:
            grown[0] = True
            with open(path, "ab") as handle:
                handle.write(b"\n")
        return data

    with monkeypatch.context() as m:
        m.setattr(os, "pread", grow_on_read)
        with pytest.raises(HistoryError, match="changed while it was read"):
            read_history(path)

    # Case 3: file is replaced with a different inode while read_history reads it.
    path.write_bytes(full_bytes)
    replaced = [False]

    def replace_on_read(fd: int, length: int, offset: int) -> bytes:
        data = real_pread(fd, length, offset)
        if not replaced[0]:
            replaced[0] = True
            other = tmp_path / "other.jsonl"
            other.write_bytes(full_bytes)
            os.replace(other, path)
        return data

    with monkeypatch.context() as m:
        m.setattr(os, "pread", replace_on_read)
        with pytest.raises(HistoryError, match="changed while it was read"):
            read_history(path)


def test_imported_records_never_enter_kept_settled(tmp_path: Path) -> None:
    """Imported history records are excluded from numbers-file settlement."""
    imported_rec = _rec(
        platform="youtube",
        metric="subscribers",
        value=500,
        as_of_utc="2026-10-01T09:00:00Z",
        source="imported",
        run_id="run-1",
    )
    api_rec = _rec(
        platform="twitch",
        metric="followers",
        value=200,
        as_of_utc="2026-10-01T09:00:00Z",
        source="api",
        run_id="run-1",
    )
    hist_path = tmp_path / "h.jsonl"
    append_records(hist_path, [imported_rec, api_rec], now=HISTORY_NOW)
    loaded = read_history(hist_path)

    numbers = {
        "youtube": NumbersEntry(
            count=500,
            as_of=datetime(2026, 10, 1, 9, 0, tzinfo=UTC),
            source="api",
        ),
    }
    assert pending_mod.settled_days(loaded, ["run-1"], numbers) == ()
    # Even when a reconciled imported record is passed with numbers=None,
    # it must never enter kept_settled or cause mark_pending to fail.
    remaining, kept_settled = pending_mod.resolve_pending(
        loaded, ["run-1"], [imported_rec], None
    )
    assert remaining == ["run-1"]
    assert kept_settled == ()
    pending_mod.mark_pending(
        pending_path(tmp_path / "numbers.json"),
        remaining,
        "run-2",
        settled=kept_settled,
    )

    # An imported-only history never keeps a run id pending on its own.
    only_imported = tmp_path / "imported.jsonl"
    append_records(only_imported, [imported_rec], now=HISTORY_NOW)
    assert pending_mod.resolve_pending(
        read_history(only_imported), ["run-1"], [], numbers
    ) == ([], ())
