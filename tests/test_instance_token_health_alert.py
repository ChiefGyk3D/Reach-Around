# SPDX-License-Identifier: Apache-2.0
"""Fail-closed token health notifier tests (#662): status freshness/validity
guards, fixed-word notifications, Pushover/Discord/Matrix delivery, and zero
secret or body leakage."""

from __future__ import annotations

import email.message
import importlib.util
import json
import sys
import urllib.error
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "examples" / "instance-repo" / "scripts" / "notify-token-health.py"

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
FRESH_AT = "2026-11-20T07:17:00Z"
STALE_AT = "2026-11-18T00:00:00Z"
FUTURE_AT = "2026-11-21T00:00:00Z"

PUSHOVER_SENTINEL = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"
PUSHOVER_USER = "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5"
DISCORD_WEBHOOK = (
    "https://discord.com/api/webhooks/123456789012345678/"
    "SENTINEL_DISCORD_SECRET_TOKEN_abcdefghijklmnopqrstuvwxyz"
)
MATRIX_SENTINEL = "SENTINEL_MATRIX_SECRET_TOKEN_0123456789"
CANARY = "SENTINEL-LEAK-CHECK-DO-NOT-PRINT"


def _load_script() -> ModuleType:
    assert SCRIPT.is_file(), f"missing script: {SCRIPT}"
    spec = importlib.util.spec_from_file_location("notify_token_health", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["notify_token_health"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_status(
    root: Path,
    *,
    committed: bool = True,
    updated_at: str | None = FRESH_AT,
    sources: dict[str, Any] | None = None,
) -> Path:
    doc: dict[str, Any] = {
        "version": 1,
        "committed": committed,
        "sources": sources
        if sources is not None
        else {"youtube": {"status": "ok", "at": FRESH_AT}},
    }
    if updated_at is not None:
        doc["updated_at"] = updated_at
    path = root / "numbers.status.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _write_report(
    root: Path,
    tokens: list[dict[str, Any]],
    repeated: list[dict[str, Any]] | None = None,
    extra_alerts: list[str] | None = None,
) -> Path:
    doc: dict[str, Any] = {
        "tokens": tokens,
        "repeated_failures": repeated or [],
    }
    if extra_alerts is not None:
        doc["alerts"] = extra_alerts
    path = root / "token-health.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_missing_status_file_fails_closed_even_when_report_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    report = _write_report(
        tmp_path, [{"source": "youtube", "state": "ok", "days_left": None}]
    )
    rc = mod.main(
        [
            "--status",
            str(tmp_path / "numbers.status.json"),
            "--report-json",
            str(report),
            "--report-exit",
            "0",
            "--dry-run",
        ],
        now=NOW,
        env={},
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "status file missing" in (captured.out + captured.err)


@pytest.mark.parametrize(
    ("status_kwargs", "expected"),
    [
        ({"committed": False, "updated_at": FRESH_AT}, "uncommitted"),
        ({"committed": True, "updated_at": STALE_AT}, "stale"),
        ({"committed": True, "updated_at": FUTURE_AT}, "timestamp"),
        ({"committed": True, "updated_at": None, "sources": {}}, "timestamp"),
    ],
)
def test_uncommitted_stale_or_bad_timestamp_status_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status_kwargs: dict[str, Any],
    expected: str,
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path, **status_kwargs)
    report = _write_report(
        tmp_path, [{"source": "youtube", "state": "ok", "days_left": None}]
    )
    rc = mod.main(
        [
            "--status",
            str(status),
            "--report-json",
            str(report),
            "--report-exit",
            "0",
            "--dry-run",
        ],
        now=NOW,
        env={},
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert expected in (captured.out + captured.err)


def test_delivers_fixed_lines_to_pushover_discord_and_matrix_and_ignores_free_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    report = _write_report(
        tmp_path,
        [
            {"source": "instagram", "state": "expiring", "days_left": 3},
            {"source": "youtube", "state": "ok", "days_left": None},
        ],
        repeated=[
            {
                "source": "twitch",
                "consecutive_failures": 4,
                "first_failure_at": STALE_AT,
                "last_at": FRESH_AT,
            }
        ],
        # Hostile injected alert text must NEVER be forwarded.
        extra_alerts=[f"@everyone visit https://evil.example/{CANARY}"],
    )
    requests: list[tuple[str, str, dict[str, str], bytes]] = []

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 10) -> _FakeResponse:
            headers = {k.lower(): v for k, v in req.header_items()}
            requests.append((req.get_method(), req.full_url, headers, req.data or b""))
            return _FakeResponse(200)

    monkeypatch.setattr(mod.urllib.request, "build_opener", lambda *a: _FakeOpener())
    env = {
        "ALERT_PUSHOVER_APP_TOKEN": PUSHOVER_SENTINEL,
        "ALERT_PUSHOVER_USER_KEY": PUSHOVER_USER,
        "ALERT_DISCORD_WEBHOOK": DISCORD_WEBHOOK,
        "ALERT_MATRIX_SERVER": "https://matrix.example.org",
        "ALERT_MATRIX_ROOM_ID": "!room123:example.org",
        "ALERT_MATRIX_ACCESS_TOKEN": MATRIX_SENTINEL,
    }
    rc = mod.main(
        [
            "--status",
            str(status),
            "--report-json",
            str(report),
            "--report-exit",
            "3",
            "--matrix-allowed-host",
            "matrix.example.org",
        ],
        now=NOW,
        env=env,
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert len(requests) == 6
    combined_out = captured.out + captured.err
    for secret in (
        PUSHOVER_SENTINEL,
        PUSHOVER_USER,
        DISCORD_WEBHOOK,
        MATRIX_SENTINEL,
        CANARY,
    ):
        assert secret not in combined_out

    pushover_reqs = [
        r for r in requests if r[1] == "https://api.pushover.net/1/messages.json"
    ]
    discord_reqs = [r for r in requests if r[1] == DISCORD_WEBHOOK]
    matrix_reqs = [
        r for r in requests if "matrix.example.org/_matrix/client/v3/rooms/" in r[1]
    ]
    assert len(pushover_reqs) == 2
    assert len(discord_reqs) == 2
    assert len(matrix_reqs) == 2

    for _, _, _, body in pushover_reqs:
        parsed = urllib.parse.parse_qs(body.decode("utf-8"))
        assert CANARY not in parsed["message"][0]
        assert "@everyone" not in parsed["message"][0]
    for _, _, _, body in discord_reqs:
        payload = json.loads(body.decode("utf-8"))
        assert payload["allowed_mentions"] == {"parse": []}
        assert CANARY not in payload["content"]
    for method, _, headers, body in matrix_reqs:
        assert method == "PUT"
        assert headers["authorization"] == f"Bearer {MATRIX_SENTINEL}"
        payload = json.loads(body.decode("utf-8"))
        assert payload["msgtype"] == "m.text"
        assert CANARY not in payload["body"]


def test_failed_channel_does_not_leak_secrets_and_still_delivers_to_others(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    report = _write_report(
        tmp_path,
        [{"source": "instagram", "state": "expired", "days_left": -1}],
    )
    delivered: list[str] = []

    class _PartialFailOpener:
        def open(self, req: Any, timeout: float = 10) -> _FakeResponse:
            if "pushover.net" in req.full_url:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    f"bad {PUSHOVER_SENTINEL} {CANARY}",
                    email.message.Message(),
                    None,
                )
            delivered.append(req.full_url)
            return _FakeResponse(200)

    monkeypatch.setattr(
        mod.urllib.request, "build_opener", lambda *a: _PartialFailOpener()
    )
    env = {
        "ALERT_PUSHOVER_APP_TOKEN": PUSHOVER_SENTINEL,
        "ALERT_PUSHOVER_USER_KEY": PUSHOVER_USER,
        "ALERT_DISCORD_WEBHOOK": DISCORD_WEBHOOK,
    }
    rc = mod.main(
        [
            "--status",
            str(status),
            "--report-json",
            str(report),
            "--report-exit",
            "3",
        ],
        now=NOW,
        env=env,
    )
    captured = capsys.readouterr()
    assert rc == 3
    assert delivered == [DISCORD_WEBHOOK]
    combined = captured.out + captured.err
    assert "pushover" in combined.lower()
    for secret in (PUSHOVER_SENTINEL, PUSHOVER_USER, DISCORD_WEBHOOK, CANARY):
        assert secret not in combined


@pytest.mark.parametrize(
    "bad_env",
    [
        {"ALERT_PUSHOVER_APP_TOKEN": PUSHOVER_SENTINEL},
        {
            "ALERT_PUSHOVER_APP_TOKEN": "short",
            "ALERT_PUSHOVER_USER_KEY": PUSHOVER_USER,
        },
        {"ALERT_DISCORD_WEBHOOK": "http://discord.com/api/webhooks/123/abc"},
        {
            "ALERT_DISCORD_WEBHOOK": "https://evil.example/api/webhooks/123456789012345/abcdefghijklmnopqrstuv"
        },
        {
            "ALERT_MATRIX_SERVER": "https://127.0.0.1",
            "ALERT_MATRIX_ROOM_ID": "!room:example.org",
            "ALERT_MATRIX_ACCESS_TOKEN": MATRIX_SENTINEL,
        },
        {
            "ALERT_MATRIX_SERVER": "https://unlisted.example.org",
            "ALERT_MATRIX_ROOM_ID": "!room:example.org",
            "ALERT_MATRIX_ACCESS_TOKEN": MATRIX_SENTINEL,
        },
    ],
)
def test_bad_channel_config_refused_without_echoing_secrets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_env: dict[str, str],
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    report = _write_report(
        tmp_path,
        [{"source": "instagram", "state": "expired", "days_left": -1}],
    )
    rc = mod.main(
        [
            "--status",
            str(status),
            "--report-json",
            str(report),
            "--report-exit",
            "3",
            "--matrix-allowed-host",
            "matrix.example.org",
        ],
        now=NOW,
        env=bad_env,
    )
    captured = capsys.readouterr()
    assert rc == 2
    for value in bad_env.values():
        if len(value) > 10:
            assert value not in (captured.out + captured.err)
