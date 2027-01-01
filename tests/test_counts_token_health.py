# SPDX-License-Identifier: Apache-2.0
"""Token health report (#390): fixed vocabulary, boundary days, every platform
state, unknown expiry, and no token value anywhere."""

from __future__ import annotations

import ast
import inspect
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.counts as counts_cmd
from fakenet import FakeTransport, reply
from reach_around.cli import main
from reach_around.config.numbers_sources import (
    InstagramSource,
    ThreadsSource,
    TiktokSource,
    TwitchSource,
    YoutubeSource,
)
from reach_around.counts import meta_user, providers, tiktok_user, twitch_user
from reach_around.counts import token_health as th
from reach_around.counts.fediverse_store import snapshot_path
from reach_around.counts.files import plan_paths, write_atomic
from reach_around.counts.refresh import load_status_strict

TODAY = date(2026, 11, 20)
CANARY = "SENTINEL-TOKEN-VALUE-do-not-print"


def ig(expires: date | None, within: int = 10) -> InstagramSource:
    return InstagramSource(
        platform="instagram", kind="instagram", token_expires=expires,
        refresh_within_days=within,
    )  # fmt: skip


def threads(expires: date | None) -> ThreadsSource:
    return ThreadsSource(
        platform="threads", kind="threads", user_id="12345", token_expires=expires
    )


def yt() -> YoutubeSource:
    return YoutubeSource(
        platform="youtube", kind="youtube", channel_id="UCabcdefghijklmnopqrstuv"
    )


def tw() -> TwitchSource:
    return TwitchSource(platform="twitch", kind="twitch", login="some_user")


def tt() -> TiktokSource:
    return TiktokSource(platform="tiktok", kind="tiktok")


def state_of(
    source: object, status: dict[str, dict[str, str]] | None = None
) -> th.TokenHealth:
    (item,) = th.assess([source], status or {}, TODAY)
    return item


@pytest.mark.parametrize(
    ("delta", "state"),
    [(11, "ok"), (10, "expiring"), (1, "expiring"), (0, "expiring"), (-1, "expired")],
)
def test_meta_boundary_days(delta: int, state: str) -> None:
    expires = date.fromordinal(TODAY.toordinal() + delta)
    item = state_of(ig(expires))
    assert (item.state, item.days_left) == (state, delta)


def test_meta_window_follows_refresh_within_days() -> None:
    expires = date.fromordinal(TODAY.toordinal() + 5)
    assert state_of(ig(expires, within=4)).state == "ok"
    assert state_of(ig(expires, within=5)).state == "expiring"


def test_unknown_expiry_is_ok_with_unknown_days() -> None:
    item = state_of(threads(None))
    assert (item.state, item.days_left) == ("ok", None)
    assert "days_left=unknown" in item.line()


@pytest.mark.parametrize(
    ("source", "word", "state"),
    [
        (tw(), "token_expired", "expired"),
        (tw(), "token_rejected", "rejected"),
        (tw(), "refresh_failed", "rejected"),
        (tt(), "token_expired", "expired"),
        (tt(), "scope_missing", "rejected"),
        (ig(None), "token_rejected", "rejected"),
        (yt(), "http_400", "rejected"),
        (yt(), "http_401", "rejected"),
    ],
)
def test_error_words_map_to_states(source: object, word: str, state: str) -> None:
    status = {source.platform: {"status": "error", "detail": word}}  # type: ignore[attr-defined]
    assert state_of(source, status).state == state


@pytest.mark.parametrize("word", ["http_403", "http_429", "timeout", "missing_field"])
def test_other_youtube_failures_are_not_a_token_verdict(word: str) -> None:
    assert (
        state_of(yt(), {"youtube": {"status": "error", "detail": word}}).state == "ok"
    )


def test_youtube_words_do_not_mark_other_platforms() -> None:
    status = {"twitch": {"status": "error", "detail": "http_401"}}
    assert state_of(tw(), status).state == "ok"


def test_a_word_wins_over_the_date_and_only_when_the_source_errored() -> None:
    far = date.fromordinal(TODAY.toordinal() + 40)
    bad = {"instagram": {"status": "error", "detail": "token_rejected"}}
    assert state_of(ig(far), bad).state == "rejected"
    ok = {"instagram": {"status": "ok", "detail": "token_rejected"}}
    assert state_of(ig(far), ok).state == "ok"


@pytest.mark.parametrize("delta", [40, 5, -3])  # ok, expiring, expired dates
def test_a_rejection_word_beats_every_date(delta: int) -> None:
    expires = date.fromordinal(TODAY.toordinal() + delta)
    bad = {"instagram": {"status": "error", "detail": "token_rejected"}}
    assert state_of(ig(expires), bad).state == "rejected"


@pytest.mark.parametrize("delta", [40, 5])
def test_an_expired_word_beats_an_ok_or_expiring_date(delta: int) -> None:
    expires = date.fromordinal(TODAY.toordinal() + delta)
    bad = {"instagram": {"status": "error", "detail": "token_expired"}}
    assert state_of(ig(expires), bad).state == "expired"


def test_sources_without_a_token_are_left_out() -> None:
    class Other:
        kind = "bluesky"
        platform = "bluesky"

    assert th.assess([Other()], {}, TODAY) == []


def test_exit_codes() -> None:
    def mk(state: str) -> th.TokenHealth:
        return th.TokenHealth("x", "twitch", state)

    assert th.exit_code([mk("ok")], 3, 4) == 0
    assert th.exit_code([mk("ok"), mk("expiring")], 3, 4) == 4
    assert th.exit_code([mk("expiring"), mk("rejected")], 3, 4) == 3
    assert th.exit_code([mk("expired")], 3, 4) == 3
    assert th.exit_code([], 3, 4) == 0


def test_renderers_use_only_the_fixed_vocabulary() -> None:
    report = [
        th.TokenHealth("instagram", "instagram", "expiring", 3),
        th.TokenHealth("twitch", "twitch", "rejected", None),
        th.TokenHealth("youtube", "youtube", "ok", None),
    ]
    assert th.render_text(report).splitlines() == [
        "token-health: source=instagram state=expiring days_left=3",
        "token-health: source=twitch state=rejected days_left=unknown",
        "token-health: source=youtube state=ok days_left=unknown",
    ]
    gh = th.render_github(report).splitlines()
    assert gh[0].startswith("::warning title=Token health::instagram token expiring")
    assert gh[1].startswith("::error title=Token health::twitch token rejected")
    assert len(gh) == 2  # ok is silent
    md = th.render_markdown(report)
    assert (
        "| instagram | expiring | 3 |" in md and "| twitch | rejected | unknown |" in md
    )
    data = json.loads(th.render_json(report))
    assert data["tokens"][0] == {
        "source": "instagram",
        "kind": "instagram",
        "state": "expiring",
        "days_left": 3,
    }
    assert {t["state"] for t in data["tokens"]} <= set(th.STATES)


def test_repr_and_lines_hold_no_value() -> None:
    item = state_of(tw(), {"twitch": {"status": "error", "detail": CANARY}})
    for text in (repr(item), item.line(), th.render_markdown([item]),
                 th.render_github([item]), th.render_json([item])):  # fmt: skip
        assert CANARY not in text
    assert item.state == "ok"  # an unknown word is never echoed or promoted


# ---- the commands -------------------------------------------------------

CONFIG = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: instagram, handle: "@example", url: "https://example.com/i"}
          - {platform: youtube, handle: "@example", url: "https://example.com/y"}
numbers:
  sources:
    - {platform: instagram, kind: instagram, token_expires: "%s"}
    - {platform: youtube, kind: youtube, channel_id: UCabcdefghijklmnopqrstuv}
"""


def write_config(root: Path, expires: str) -> Path:
    path = root / "site.yaml"
    path.write_text(CONFIG % expires, encoding="utf-8")
    return path


def write_status(
    root: Path,
    sources: dict[str, dict[str, str]],
    *,
    committed: bool = True,
    updated_at: str | None = "2026-11-20T07:17:00Z",
    health_history: dict[str, object] | None = None,
) -> Path:
    doc: dict[str, object] = {
        "version": 1,
        "committed": committed,
        "sources": sources,
    }
    if updated_at is not None:
        doc["updated_at"] = updated_at
    if health_history is not None:
        doc["health_history"] = health_history
    path = root / "numbers.status.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def run_tokens(root: Path, *extra: str, today: date = TODAY) -> int:
    return counts_cmd.run_tokens(
        root / "site.yaml", None, extra[0] if extra else "text", today=today
    )


def test_tokens_command_exit_codes_and_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")  # 56 days out
    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
            "youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
        },
    )
    assert run_tokens(tmp_path) == 0
    assert "source=instagram state=ok days_left=56" in capsys.readouterr().out

    write_config(tmp_path, "2026-11-25")  # 5 days
    assert run_tokens(tmp_path) == counts_cmd.EXIT_TOKEN_WARNING == 4
    assert "state=expiring days_left=5" in capsys.readouterr().out

    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
            "youtube": {
                "status": "error",
                "at": "2026-11-20T07:17:00Z",
                "detail": "http_400",
            },
        },
    )
    assert run_tokens(tmp_path) == counts_cmd.EXIT_SOURCE_FAILED == 3
    assert "source=youtube state=rejected" in capsys.readouterr().out


def test_tokens_command_formats(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2026-11-25")
    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
            "youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
        },
    )
    assert run_tokens(tmp_path, "github") == 4
    assert capsys.readouterr().out.startswith("::warning title=Token health::")
    run_tokens(tmp_path, "markdown")
    assert "### Token health" in capsys.readouterr().out
    run_tokens(tmp_path, "json")
    assert json.loads(capsys.readouterr().out)["tokens"][0]["state"] == "expiring"
    assert run_tokens(tmp_path, "notify") == 4
    assert (
        capsys.readouterr().out.strip()
        == "instagram token expiring, 5 days left; renew it soon"
    )


def test_tokens_command_fails_closed_when_a_configured_source_is_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(
        tmp_path,
        {"youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"}},
    )
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "missing from the status file" in captured.err


@pytest.mark.parametrize("bad_at", ["2026-11-10T07:17:00Z", "2026-11-21T07:17:00Z"])
def test_tokens_command_fails_closed_on_stale_or_future_source_timestamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_at: str
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": bad_at},
            "youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
        },
    )
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stale or in the future" in captured.err


def test_tokens_command_fails_closed_on_invalid_source_timestamp(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": "bad"},
            "youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"},
        },
    )
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "invalid timestamp" in capsys.readouterr().err


def test_assess_require_present_raises_for_missing_source() -> None:
    with pytest.raises(ValueError, match="missing from status file"):
        th.assess([yt()], {}, TODAY, require_present=True)


def test_tokens_command_fails_closed_when_status_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")  # far future date must NOT allow exit 0
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "status" in captured.err.lower()


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        "[]",
        '{"version": 2, "committed": true, "sources": {}}',
        '{"version": true, "committed": true, "sources": {}}',
        '{"version": 1, "committed": true, "sources": []}',
        '{"version": 1, "committed": true, '
        '"sources": {"youtube": {"status": "weird", "at": "2026-11-20T07:17:00Z"}}}',
        '{"version": 1, "committed": true, "sources": {}, "sources": {}}',
    ],
)
def test_tokens_command_fails_closed_when_status_damaged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], payload: str
) -> None:
    write_config(tmp_path, "2027-01-15")
    (tmp_path / "numbers.status.json").write_text(payload, encoding="utf-8")
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error:" in captured.err


def test_tokens_command_fails_closed_on_symlink_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")
    real = tmp_path / "real.json"
    real.write_text(
        json.dumps(
            {
                "version": 1,
                "committed": True,
                "updated_at": "2026-11-20T07:17:00Z",
                "sources": {},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "numbers.status.json").symlink_to(real)
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "error:" in capsys.readouterr().err


def test_tokens_command_fails_closed_when_status_uncommitted_or_stale_or_future(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(tmp_path, {}, committed=False, updated_at="2026-11-20T07:17:00Z")
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "committed" in capsys.readouterr().err.lower()

    # Stale (> 36h old relative to 2026-11-20T12:00:00Z)
    write_status(tmp_path, {}, committed=True, updated_at="2026-11-18T00:00:00Z")
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "stale" in capsys.readouterr().err.lower()

    # Future-skewed (> 5 min ahead of 2026-11-20T12:00:00Z)
    write_status(tmp_path, {}, committed=True, updated_at="2026-11-21T00:00:00Z")
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "future" in capsys.readouterr().err.lower()

    # Missing timestamp completely
    write_status(tmp_path, {}, committed=True, updated_at=None)
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "timestamp" in capsys.readouterr().err.lower()


def test_health_history_tracks_consecutive_failures_and_resets_on_ok() -> None:
    src = [yt(), ig(date(2027, 1, 15))]
    t1 = datetime(2026, 11, 18, 7, 17, tzinfo=UTC)
    t2 = datetime(2026, 11, 19, 7, 17, tzinfo=UTC)
    t3 = datetime(2026, 11, 20, 7, 17, tzinfo=UTC)
    t4 = datetime(2026, 11, 21, 7, 17, tzinfo=UTC)

    err = {
        "youtube": {"status": "error", "at": "2026-11-18T07:17:00Z", "detail": CANARY},
        "instagram": {"status": "ok", "at": "2026-11-18T07:17:00Z"},
    }
    h1 = th.update_health_history({}, err, th.assess(src, err, t1.date()), t1)
    assert h1["youtube"].consecutive_failures == 1
    assert h1["youtube"].first_failure_at == "2026-11-18T07:17:00Z"
    assert h1["youtube"].last_word == "unknown_error"
    assert CANARY not in th.dump_health_history(h1, t1)

    # Skipped does not reset or increment a failure streak
    skip = {
        "youtube": {
            "status": "skipped",
            "at": "2026-11-19T07:17:00Z",
            "detail": "missing_env",
        }
    }
    h_skip = th.update_health_history(h1, skip, th.assess(src, skip, t2.date()), t2)
    assert h_skip["youtube"].consecutive_failures == 1

    # Second and third consecutive failures trigger repeated_failure alert
    err2 = {
        "youtube": {
            "status": "error",
            "at": "2026-11-19T07:17:00Z",
            "detail": "fetch_failed",
        }
    }
    h2 = th.update_health_history(h1, err2, th.assess(src, err2, t2.date()), t2)
    assert h2["youtube"].consecutive_failures == 2
    assert th.repeated_failures(h2, threshold=3) == []

    err3 = {
        "youtube": {
            "status": "error",
            "at": "2026-11-20T07:17:00Z",
            "detail": "fetch_failed",
        }
    }
    h3 = th.update_health_history(h2, err3, th.assess(src, err3, t3.date()), t3)
    assert h3["youtube"].consecutive_failures == 3
    rep = th.repeated_failures(h3, threshold=3)
    assert len(rep) == 1
    assert rep[0].source == "youtube"
    assert rep[0].consecutive_failures == 3
    lines = th.render_notifications(
        th.assess(src, err3, t3.date(), history=h3, repeat_threshold=3),
        rep,
    )
    assert lines == [
        "youtube source failed repeatedly (3 consecutive failures); check refresh logs"
    ]
    assert th.exit_code(th.assess(src, err3, t3.date()), 3, 4, repeated=rep) == 3

    # Recovery resets consecutive_failures to 0 and records last_ok_at
    ok4 = {"youtube": {"status": "ok", "at": "2026-11-21T07:17:00Z"}}
    h4 = th.update_health_history(h3, ok4, th.assess(src, ok4, t4.date()), t4)
    assert h4["youtube"].consecutive_failures == 0
    assert h4["youtube"].first_failure_at is None
    assert h4["youtube"].last_ok_at == "2026-11-21T07:17:00Z"
    assert th.repeated_failures(h4, threshold=3) == []


def test_refresh_records_health_history_and_triggers_repeated_failure_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    far = date.fromordinal(TODAY.toordinal() + 45).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.delenv("INSTAGRAM_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=503
        )
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    hist_path = tmp_path / "token-health.json"

    for day_offset in range(3):
        moment = datetime(2026, 11, 18 + day_offset, 7, 17, tzinfo=UTC)

        def _clock(value: datetime = moment) -> datetime:
            return value

        code = counts_cmd.run_refresh(
            tmp_path / "site.yaml",
            None,
            None,
            False,
            now=_clock,
            health_history=hist_path,
        )
        assert code == 3

    capsys.readouterr()
    rc = counts_cmd.run_tokens(
        tmp_path / "site.yaml",
        None,
        "json",
        today=TODAY,
        now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        health_history=hist_path,
        repeat_threshold=3,
    )
    out = capsys.readouterr().out
    assert rc == counts_cmd.EXIT_SOURCE_FAILED == 3
    assert CANARY not in out
    data = json.loads(out)
    assert data["repeated_failures"][0]["source"] == "youtube"
    assert data["repeated_failures"][0]["consecutive_failures"] == 3
    assert any("3 consecutive failures" in line for line in data["alerts"])


def test_tokens_command_usage_error(tmp_path: Path) -> None:
    assert counts_cmd.run_tokens(tmp_path / "missing.yaml", None, "text") == 2
    assert main(["counts", "tokens", "--config", str(tmp_path / "missing.yaml")]) == 2


def test_the_config_refuses_an_implausible_expiry_so_tokens_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2099-01-01")
    # an implausible far date is refused by the config (120-day rule)
    assert main(["counts", "tokens", "--config", str(tmp_path / "site.yaml")]) == 2


def test_refresh_prints_health_lines_and_expiring_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    today = datetime.now(UTC).date()
    soon = date.fromordinal(today.toordinal() + 3).isoformat()
    write_config(tmp_path, soon)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"items": [{"statistics": {"subscriberCount": "5"}}]}
        ),
        "https://graph.instagram.com/": reply({"followers_count": 7}),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    code = main(["counts", "refresh", "--config", str(tmp_path / "site.yaml")])
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "token-health: source=instagram state=expiring days_left=3" in text
    assert "token-health: source=youtube state=ok" in text
    assert CANARY not in text
    assert code == 0  # a warning alone never turns a run red


def test_refresh_reports_a_rejected_key_and_fails_that_source_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    far = date.fromordinal(datetime.now(UTC).date().toordinal() + 40).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.delenv("INSTAGRAM_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=400
        )
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    code = main(["counts", "refresh", "--config", str(tmp_path / "site.yaml")])
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "token-health: source=youtube state=rejected" in text
    assert CANARY not in text
    assert code == 3


# ---- every word a collector can end a source with ------------------------


def collector_words() -> set[str]:
    """The fixed words the collectors raise, read from their own source."""
    words: set[str] = set()
    for module in (meta_user, twitch_user, tiktok_user, providers):
        for node in ast.walk(ast.parse(inspect.getsource(module))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id.endswith("Error")
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                words.add(node.args[0].value)
    return words


def unmapped(words: set[str]) -> set[str]:
    return words - set(th.WORD_STATES) - th.NOT_TOKEN_WORDS


def test_every_collector_word_is_classified() -> None:
    words = collector_words()
    # the guard collected something real, and it would notice a new word
    assert {
        "token_expired",
        "refresh_store_failed",
        "refresh_response_invalid",
    } <= words
    assert len(words) > 20
    assert unmapped(words | {"brand_new_failure"}) == {"brand_new_failure"}
    assert unmapped(words) == set(), "classify the new word in token_health.py"
    assert not set(th.WORD_STATES) & th.NOT_TOKEN_WORDS


@pytest.mark.parametrize("word", sorted(th.WORD_STATES))
@pytest.mark.parametrize(
    "source",
    [ig(None), threads(None), tw(), tt(), yt()],
    ids=lambda s: s.platform,
)
def test_a_failed_source_with_a_token_word_is_never_ok(
    word: str, source: InstagramSource | ThreadsSource | TwitchSource
) -> None:
    status = {source.platform: {"status": "error", "detail": word}}
    assert state_of(source, status).state == th.WORD_STATES[word] != th.OK


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_load_status_strict_rejects_nan_and_infinity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], literal: str
) -> None:
    write_config(tmp_path, "2027-01-15")
    status_path = tmp_path / "numbers.status.json"
    status_path.write_text(
        '{"version": 1, "committed": true, "updated_at": "2026-11-20T07:17:00Z", '
        '"sources": {"youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z", '
        f'"extra": {literal}'
        "}}}",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="disallowed"):
        load_status_strict(status_path)
    assert run_tokens(tmp_path) == counts_cmd.EXIT_USAGE == 2
    assert "error:" in capsys.readouterr().err


def test_health_history_caps_recent_events_at_max_history_events(
    tmp_path: Path,
) -> None:
    src = [yt()]
    history: dict[str, th.SourceHealthHistory] = {}
    start = datetime(2026, 11, 1, 7, 17, tzinfo=UTC)
    total = th.MAX_HISTORY_EVENTS + 5
    for idx in range(total):
        moment = start + timedelta(hours=idx)
        stamp = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
        status = {
            "youtube": {
                "status": "error",
                "at": stamp,
                "detail": "fetch_failed",
            }
        }
        history = th.update_health_history(
            history, status, th.assess(src, status, moment.date()), moment
        )
    yt_hist = history["youtube"]
    assert yt_hist.consecutive_failures == total
    assert len(yt_hist.recent) == th.MAX_HISTORY_EVENTS
    expected_first = (start + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    expected_last = (start + timedelta(hours=total - 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert yt_hist.recent[0].at == expected_first
    assert yt_hist.recent[-1].at == expected_last

    dest = tmp_path / "token-health.json"
    dest.write_text(th.dump_health_history(history, start), encoding="utf-8")
    loaded = th.load_health_history(dest, missing_ok=False)
    assert loaded == history


@pytest.mark.parametrize(
    ("repeat_threshold", "max_status_age_hours"),
    [
        (1, 36),
        (0, 36),
        (3, 0),
        (3, -1),
    ],
)
def test_tokens_command_rejects_invalid_thresholds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    repeat_threshold: int,
    max_status_age_hours: int,
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(
        tmp_path,
        {"youtube": {"status": "ok", "at": "2026-11-20T07:17:00Z"}},
    )
    rc = counts_cmd.run_tokens(
        tmp_path / "site.yaml",
        None,
        "text",
        today=TODAY,
        repeat_threshold=repeat_threshold,
        max_status_age_hours=max_status_age_hours,
    )
    assert rc == counts_cmd.EXIT_USAGE == 2
    assert "error:" in capsys.readouterr().err


CONFIG_WITH_HISTORY = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: youtube, handle: "@example", url: "https://example.com/y"}
numbers:
  history_file: history/social.jsonl
  sources:
    - {platform: youtube, kind: youtube, channel_id: UCabcdefghijklmnopqrstuv}
"""


@pytest.mark.parametrize("mode", ["damaged", "fifo"])
def test_cycle_fails_before_network_or_writes_when_health_history_unreadable_or_fifo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    (tmp_path / "history").mkdir()
    cfg = tmp_path / "site.yaml"
    cfg.write_text(CONFIG_WITH_HISTORY, encoding="utf-8")
    hist_path = tmp_path / "bad-health-history.json"
    if mode == "damaged":
        hist_path.write_text("{not valid json", encoding="utf-8")
    else:
        os.mkfifo(hist_path)

    transport = FakeTransport(
        {
            "https://www.googleapis.com/youtube/v3/channels": reply(
                {"items": [{"statistics": {"subscriberCount": "42"}}]}
            )
        }
    )
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    rc = counts_cmd.run_refresh(
        cfg,
        None,
        None,
        False,
        transport=transport,
        health_history=hist_path,
    )
    captured = capsys.readouterr()
    assert rc == counts_cmd.EXIT_USAGE == 2
    assert "health history unreadable" in captured.err
    assert transport.calls == []
    assert not (tmp_path / "history" / "social.jsonl").exists()
    assert not (tmp_path / "numbers.json").exists()
    assert not (tmp_path / "numbers.status.json").exists()


@pytest.mark.parametrize(
    "rel_target",
    [
        "bad.yaml",
        "bad.YML",
        "history/social.jsonl",
        "numbers.fediverse.json",
    ],
)
def test_validate_health_history_path_rejects_yaml_and_collisions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rel_target: str,
) -> None:
    (tmp_path / "history").mkdir()
    cfg = tmp_path / "site.yaml"
    cfg.write_text(CONFIG_WITH_HISTORY, encoding="utf-8")
    target = tmp_path / rel_target
    rc = counts_cmd.run_refresh(
        cfg,
        None,
        None,
        True,
        health_history=target,
    )
    captured = capsys.readouterr()
    assert rc == counts_cmd.EXIT_USAGE == 2
    assert "error:" in captured.err


def test_update_health_history_preserves_unselected_source_streak() -> None:
    stamp = "2026-11-20T07:17:00Z"
    previous = {
        "instagram": th.SourceHealthHistory(
            consecutive_failures=2,
            first_failure_at="2026-11-18T07:17:00Z",
            last_ok_at="2026-11-17T07:17:00Z",
            last_status="error",
            last_state="ok",
            last_at="2026-11-19T07:17:00Z",
            last_word="fetch_failed",
            recent=(),
        )
    }
    updated = th.update_health_history(
        previous,
        {"youtube": {"status": "ok", "at": stamp}},
        [],
        datetime(2026, 11, 20, 7, 17, tzinfo=UTC),
    )
    assert updated["instagram"] == previous["instagram"]
    assert updated["instagram"].consecutive_failures == 2
    assert updated["youtube"].consecutive_failures == 0


def test_refresh_numbers_write_failure_preserves_prior_health_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    far = date.fromordinal(TODAY.toordinal() + 45).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=503
        ),
        "https://graph.instagram.com/": reply({"followers_count": 7}),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))

    day1 = datetime(2026, 11, 19, 7, 17, tzinfo=UTC)
    day2 = datetime(2026, 11, 20, 7, 17, tzinfo=UTC)
    assert (
        counts_cmd.run_refresh(
            tmp_path / "site.yaml", None, None, False, now=lambda: day1
        )
        == 3
    )

    real_write_atomic = write_atomic
    status_payloads: list[str] = []

    def fail_numbers(path: Path, text: str, **kwargs: Any) -> None:
        if path.name == "numbers.status.json":
            status_payloads.append(text)
        if path.name == "numbers.json":
            raise OSError(5, "disk error")
        real_write_atomic(path, text, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", fail_numbers)
        assert (
            counts_cmd.run_refresh(
                tmp_path / "site.yaml", None, None, False, now=lambda: day2
            )
            == 1
        )

    for payload in status_payloads:
        written = json.loads(payload)
        assert written["committed"] is not True
        assert (
            written["health_history"]["youtube"]["consecutive_failures"] != 2
            or written["committed"] is False
        )
    doc_after_fail = load_status_strict(tmp_path / "numbers.status.json")
    assert doc_after_fail.committed is False
    assert doc_after_fail.health_history["youtube"].consecutive_failures == 1

    assert (
        counts_cmd.run_refresh(
            tmp_path / "site.yaml", None, None, False, now=lambda: day2
        )
        == 3
    )
    doc_after_retry = load_status_strict(tmp_path / "numbers.status.json")
    assert doc_after_retry.committed is True
    assert doc_after_retry.health_history["youtube"].consecutive_failures == 2
    assert len(doc_after_retry.health_history["youtube"].recent) == 2


def test_recover_preserves_health_history_when_demoting_committed_status(
    tmp_path: Path,
) -> None:
    write_config(tmp_path, "2027-01-15")
    write_status(
        tmp_path,
        {"youtube": {"status": "error", "at": "2026-11-20T07:17:00Z"}},
        committed=True,
        updated_at="2026-11-20T07:17:00Z",
        health_history={
            "youtube": {
                "consecutive_failures": 2,
                "first_failure_at": "2026-11-19T07:17:00Z",
                "last_ok_at": None,
                "last_status": "error",
                "last_state": "ok",
                "last_at": "2026-11-20T07:17:00Z",
                "last_word": "unknown_error",
                "recent": [
                    {
                        "at": "2026-11-19T07:17:00Z",
                        "status": "error",
                        "state": "ok",
                        "word": "unknown_error",
                    },
                    {
                        "at": "2026-11-20T07:17:00Z",
                        "status": "error",
                        "state": "ok",
                        "word": "unknown_error",
                    },
                ],
            }
        },
    )
    (tmp_path / ".numbers.fediverse.json.0123456789abcdef.staged").write_text(
        "{}", encoding="utf-8"
    )
    paths = plan_paths(tmp_path / "site.yaml", None)
    snap = snapshot_path(paths.target)
    stamp = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    assert counts_cmd._recover(paths, None, snap, stamp, "r1") is None
    doc = load_status_strict(paths.status)
    assert doc.committed is False
    assert doc.health_history["youtube"].consecutive_failures == 2
    assert len(doc.health_history["youtube"].recent) == 2


def test_stale_standalone_health_history_does_not_rewind_newer_embedded_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    far = date.fromordinal(TODAY.toordinal() + 45).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=503
        ),
        "https://graph.instagram.com/": reply({"followers_count": 7}),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    health_history_file = tmp_path / "health-history.json"
    status_file = tmp_path / "numbers.status.json"

    def streak(path: Path) -> int:
        doc = json.loads(path.read_text(encoding="utf-8"))
        bucket = (
            doc["sources"] if path == health_history_file else doc["health_history"]
        )
        return int(bucket["youtube"]["consecutive_failures"])

    def refresh(day: datetime) -> int:
        return counts_cmd.run_refresh(
            tmp_path / "site.yaml",
            None,
            None,
            False,
            now=lambda: day,
            health_history=health_history_file,
        )

    day1 = datetime(2026, 11, 19, 7, 17, tzinfo=UTC)
    day2 = datetime(2026, 11, 20, 7, 17, tzinfo=UTC)

    assert refresh(day1) == 3
    assert streak(status_file) == 1
    assert streak(health_history_file) == 1

    real_write_atomic = write_atomic

    def fail_health(path: Path, text: str, **kwargs: Any) -> None:
        if path.name == "health-history.json":
            raise OSError(5, "disk error")
        real_write_atomic(path, text, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", fail_health)
        assert refresh(day2) == counts_cmd.EXIT_WRITE == 1

    assert load_status_strict(status_file).committed is False
    assert streak(status_file) == 1
    assert streak(health_history_file) == 1

    assert refresh(day2) == 3
    assert load_status_strict(status_file).committed is True
    assert streak(status_file) == 2
    assert streak(health_history_file) == 2


def test_refresh_merges_newer_embedded_history_over_stale_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    far = date.fromordinal(TODAY.toordinal() + 45).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=503
        ),
        "https://graph.instagram.com/": reply({"followers_count": 7}),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    health_history_file = tmp_path / "health-history.json"
    status_file = tmp_path / "numbers.status.json"

    def streak(path: Path) -> int:
        doc = json.loads(path.read_text(encoding="utf-8"))
        bucket = (
            doc["sources"] if path == health_history_file else doc["health_history"]
        )
        return int(bucket["youtube"]["consecutive_failures"])

    def refresh(day: datetime) -> int:
        return counts_cmd.run_refresh(
            tmp_path / "site.yaml",
            None,
            None,
            False,
            now=lambda: day,
            health_history=health_history_file,
        )

    day1 = datetime(2026, 11, 19, 7, 17, tzinfo=UTC)
    day2 = datetime(2026, 11, 20, 7, 17, tzinfo=UTC)
    day3 = datetime(2026, 11, 21, 7, 17, tzinfo=UTC)

    assert refresh(day1) == 3
    stale_text = health_history_file.read_text(encoding="utf-8")
    assert refresh(day2) == 3
    assert streak(status_file) == 2
    # Roll the standalone file back to the older streak 1 at day1.
    health_history_file.write_text(stale_text, encoding="utf-8")
    assert streak(health_history_file) == 1
    assert load_status_strict(status_file).committed is True

    assert refresh(day3) == 3
    assert streak(status_file) == 3
    assert streak(health_history_file) == 3


def test_update_health_history_skipped_expired_source_does_not_increment_streak() -> (
    None
):
    at = "2026-11-20T07:17:00Z"
    moment = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    report = th.assess([ig(date(2026, 11, 10))], {}, TODAY)
    assert report[0].state == "expired"
    skipped = {"instagram": {"status": "skipped", "at": at}}
    fresh = th.update_health_history({}, skipped, report, moment)
    assert fresh["instagram"].consecutive_failures == 0
    errored = {"instagram": {"status": "error", "at": at}}
    prior = th.update_health_history({}, errored, report, moment)
    assert prior["instagram"].consecutive_failures == 1
    after = th.update_health_history(prior, skipped, report, moment)
    assert after["instagram"].consecutive_failures == 1


def test_render_json_includes_kind_for_custom_youtube_slug() -> None:
    source = YoutubeSource(
        platform="mychannel", kind="youtube", channel_id="UCabcdefghijklmnopqrstuv"
    )
    status = {"mychannel": {"status": "error", "detail": "http_401"}}
    report = th.assess([source], status, TODAY)
    data = json.loads(th.render_json(report))
    assert data["tokens"] == [
        {
            "source": "mychannel",
            "kind": "youtube",
            "state": "rejected",
            "days_left": None,
        }
    ]


def _youtube_history(
    failures: int, at: str, *, status: str = "error"
) -> th.SourceHealthHistory:
    return th.SourceHealthHistory(
        consecutive_failures=failures,
        first_failure_at="2026-11-18T07:17:00Z" if failures else None,
        last_ok_at=None if failures else at,
        last_status=status,
        last_state="ok",
        last_at=at,
        last_word="http_503" if failures else None,
        recent=(),
    )


def test_run_tokens_merges_newer_embedded_history_when_standalone_stale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(tmp_path, "2027-01-15")
    t2 = "2026-11-19T07:17:00Z"
    t3 = "2026-11-20T07:17:00Z"
    write_status(
        tmp_path,
        {
            "instagram": {"status": "ok", "at": t3},
            "youtube": {"status": "error", "at": t3, "detail": "http_503"},
        },
        health_history={
            "youtube": {
                "consecutive_failures": 3,
                "first_failure_at": "2026-11-18T07:17:00Z",
                "last_ok_at": None,
                "last_status": "error",
                "last_state": "ok",
                "last_at": t3,
                "last_word": "http_503",
                "recent": [],
            }
        },
    )
    standalone = tmp_path / "health-history.json"
    standalone.write_text(
        th.dump_health_history(
            {"youtube": _youtube_history(2, t2)},
            datetime(2026, 11, 19, 7, 17, tzinfo=UTC),
        ),
        encoding="utf-8",
    )
    rc = counts_cmd.run_tokens(
        tmp_path / "site.yaml",
        None,
        "json",
        today=TODAY,
        now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
        health_history=standalone,
        repeat_threshold=3,
    )
    out = capsys.readouterr().out
    assert rc == counts_cmd.EXIT_SOURCE_FAILED == 3
    data = json.loads(out)
    assert data["repeated_failures"][0]["source"] == "youtube"
    assert data["repeated_failures"][0]["consecutive_failures"] == 3
    assert any("3 consecutive failures" in line for line in data["alerts"])


def test_same_second_recovery_embedded_beats_stale_standalone_failure() -> None:
    stamp = "2026-11-20T07:17:00Z"
    standalone = {"youtube": _youtube_history(3, stamp)}
    embedded = {"youtube": _youtube_history(0, stamp, status="ok")}
    merged = counts_cmd._merge_prior_health(standalone, embedded)
    assert merged["youtube"].consecutive_failures == 0


def test_status_commit_failure_after_standalone_write_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    far = date.fromordinal(TODAY.toordinal() + 45).isoformat()
    write_config(tmp_path, far)
    monkeypatch.setenv("YOUTUBE_API_KEY", CANARY)
    monkeypatch.setenv("INSTAGRAM_ACCESS_TOKEN", CANARY)
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda seconds: None)
    routes = {
        "https://www.googleapis.com/youtube/v3/channels": reply(
            {"error": {"message": CANARY}}, status=503
        ),
        "https://graph.instagram.com/": reply({"followers_count": 7}),
    }
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: FakeTransport(routes))
    health_history_file = tmp_path / "health-history.json"
    status_file = tmp_path / "numbers.status.json"

    def streak(path: Path) -> int:
        doc = json.loads(path.read_text(encoding="utf-8"))
        bucket = (
            doc["sources"] if path == health_history_file else doc["health_history"]
        )
        return int(bucket["youtube"]["consecutive_failures"])

    def refresh(day: datetime) -> int:
        return counts_cmd.run_refresh(
            tmp_path / "site.yaml",
            None,
            None,
            False,
            now=lambda: day,
            health_history=health_history_file,
        )

    day1 = datetime(2026, 11, 19, 7, 17, tzinfo=UTC)
    day2 = datetime(2026, 11, 20, 7, 17, tzinfo=UTC)

    assert refresh(day1) == 3
    assert streak(status_file) == 1
    assert streak(health_history_file) == 1

    real_write_atomic = write_atomic
    status_writes = 0

    def fail_final_status(path: Path, text: str, **kwargs: Any) -> None:
        nonlocal status_writes
        if path.name == "numbers.status.json":
            status_writes += 1
            if status_writes == 2:
                raise OSError(5, "disk error")
        real_write_atomic(path, text, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(counts_cmd, "write_atomic", fail_final_status)
        assert refresh(day2) == counts_cmd.EXIT_WRITE == 1

    assert load_status_strict(status_file).committed is False
    assert streak(status_file) == 1
    assert streak(health_history_file) == 2

    # Retry on day2 must advance from the uncommitted baseline (1 -> 2), NOT 2 -> 3.
    assert refresh(day2) == 3
    assert load_status_strict(status_file).committed is True
    assert streak(status_file) == 2
    assert streak(health_history_file) == 2
