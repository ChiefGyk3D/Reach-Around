# SPDX-License-Identifier: Apache-2.0
"""Fail-closed token health notifier tests (#662): status freshness/validity
guards, fixed-word notifications, Pushover/Discord/Matrix delivery, and zero
secret or body leakage."""

from __future__ import annotations

import email.message
import http.client
import http.server
import importlib.util
import io
import json
import socket
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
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
    status_updated_at: Any = FRESH_AT,
    omit_stamp: bool = False,
    omit_kind: bool = False,
) -> Path:
    normalized: list[dict[str, Any]] = []
    for item in tokens:
        copy = dict(item)
        if not omit_kind and "kind" not in copy and isinstance(copy.get("source"), str):
            copy["kind"] = copy["source"]
        normalized.append(copy)
    doc: dict[str, Any] = {
        "tokens": normalized,
        "repeated_failures": repeated or [],
    }
    if extra_alerts is not None:
        doc["alerts"] = extra_alerts
    if status_updated_at is not None and not omit_stamp:
        doc["status_updated_at"] = status_updated_at
    path = root / "token-health.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class _FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.code = status
        self.msg = "OK"

    def info(self) -> email.message.Message:
        return email.message.Message()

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

    monkeypatch.setattr(mod, "_build_https_opener", lambda: _FakeOpener())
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

    monkeypatch.setattr(mod, "_build_https_opener", lambda: _PartialFailOpener())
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


@pytest.mark.parametrize("report_exit", ["3", "4"])
def test_report_exit_3_or_4_with_empty_alerts_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    report_exit: str,
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    report = _write_report(
        tmp_path,
        [{"source": "youtube", "state": "ok", "days_left": None}],
        repeated=[],
        status_updated_at=FRESH_AT,
    )
    sent: list[str] = []

    class _RecordingOpener:
        def open(self, req: Any, timeout: float = 10) -> _FakeResponse:
            payload = json.loads((req.data or b"{}").decode("utf-8"))
            sent.append(payload["content"])
            return _FakeResponse(200)

    monkeypatch.setattr(mod, "_build_https_opener", lambda: _RecordingOpener())
    rc = mod.main(
        [
            "--status",
            str(status),
            "--report-json",
            str(report),
            "--report-exit",
            report_exit,
        ],
        now=NOW,
        env={"ALERT_DISCORD_WEBHOOK": DISCORD_WEBHOOK},
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert sent == ["token health check failed: token report failed"]
    assert "token health check failed: token report failed" in captured.err


def test_opener_is_strictly_https_only_and_ignores_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_script()
    assert hasattr(mod, "_build_https_opener")

    proxy_hits: list[tuple[str, int]] = []
    trap = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    trap.bind(("127.0.0.1", 0))
    trap.listen(5)
    trap_port = trap.getsockname()[1]
    stop_event = threading.Event()

    def _accept_loop() -> None:
        trap.settimeout(0.1)
        while not stop_event.is_set():
            try:
                conn, addr = trap.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            proxy_hits.append(addr)
            conn.close()

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        proxy_url = f"http://127.0.0.1:{trap_port}"
        for var in (
            "HTTPS_PROXY",
            "HTTP_PROXY",
            "ALL_PROXY",
            "https_proxy",
            "http_proxy",
            "all_proxy",
        ):
            monkeypatch.setenv(var, proxy_url)

        opener = mod._build_https_opener()
        assert isinstance(opener, urllib.request.OpenerDirector)
        forbidden = (
            urllib.request.ProxyHandler,
            urllib.request.HTTPHandler,
            urllib.request.FTPHandler,
            urllib.request.FileHandler,
            urllib.request.DataHandler,
        )
        handlers: list[object] = list(getattr(opener, "handlers", ()))
        for handler in handlers:
            assert not isinstance(handler, forbidden), type(handler).__name__
        assert any(isinstance(h, urllib.request.HTTPSHandler) for h in handlers)
        assert any(isinstance(h, mod._NoRedirectHandler) for h in handlers)

        for bad_url in (
            f"http://127.0.0.1:{trap_port}/plain",
            "file:///etc/hosts",
            "ftp://example.com/file",
            "data:text/plain,hello",
        ):
            with pytest.raises(urllib.error.URLError):
                # Intentional negative test proving disallowed schemes fail.
                req = urllib.request.Request(bad_url)  # noqa: S310 - negative scheme test
                opener.open(req, timeout=2)

        seen_requests: list[tuple[str, bool]] = []

        def _fake_https_open(self: Any, req: urllib.request.Request) -> _FakeResponse:
            seen_requests.append((req.full_url, req.has_proxy()))
            return _FakeResponse(200)

        monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", _fake_https_open)
        mod.send_discord(DISCORD_WEBHOOK, "instagram token expiring")
        assert seen_requests == [(DISCORD_WEBHOOK, False)]
        assert proxy_hits == []
    finally:
        stop_event.set()
        trap.close()
        thread.join(timeout=2)


def test_no_redirect_handler_refuses_all_redirect_codes_and_malformed_location(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_script()
    second_hits: list[tuple[str, dict[str, str]]] = []

    class _SecondHandler(http.server.BaseHTTPRequestHandler):
        def do_PUT(self) -> None:  # noqa: N802
            second_hits.append((self.path, dict(self.headers.items())))
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            self.do_PUT()

        def log_message(self, format: str, *args: object) -> None:
            return None

    second_server = http.server.HTTPServer(("127.0.0.1", 0), _SecondHandler)
    second_port = second_server.server_port

    class _RedirectServerHandler(http.server.BaseHTTPRequestHandler):
        def _reply_redirect(self) -> None:
            if self.path == "/malformed":
                code = 302
                location = "http://[::1"
            else:
                code = int(self.path.lstrip("/"))
                location = f"http://127.0.0.1:{second_port}/steal"
            self.send_response(code)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_PUT(self) -> None:  # noqa: N802
            self._reply_redirect()

        def do_POST(self) -> None:  # noqa: N802
            self._reply_redirect()

        def log_message(self, format: str, *args: object) -> None:
            return None

    first_server = http.server.HTTPServer(("127.0.0.1", 0), _RedirectServerHandler)
    first_port = first_server.server_port

    t1 = threading.Thread(target=first_server.serve_forever, daemon=True)
    t2 = threading.Thread(target=second_server.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:

        def _loopback_opener() -> urllib.request.OpenerDirector:
            opener = urllib.request.OpenerDirector()
            opener.add_handler(urllib.request.HTTPHandler())
            opener.add_handler(mod._NoRedirectHandler())
            opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
            opener.add_handler(urllib.request.HTTPErrorProcessor())
            opener.add_handler(urllib.request.UnknownHandler())
            return opener

        for code in (301, 302, 303, 307, 308):
            req = urllib.request.Request(
                f"http://127.0.0.1:{first_port}/{code}",
                data=b"{}",
                headers={"Authorization": f"Bearer {MATRIX_SENTINEL}"},
                method="PUT",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                _loopback_opener().open(req, timeout=5)
            assert exc_info.value.code == code
            assert exc_info.value.filename == ""
            exc_info.value.close()

        # Malformed Location header must refuse with HTTPError, never ValueError.
        malformed_req = urllib.request.Request(
            f"http://127.0.0.1:{first_port}/malformed",
            data=b"{}",
            headers={"Authorization": f"Bearer {MATRIX_SENTINEL}"},
            method="PUT",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _loopback_opener().open(malformed_req, timeout=5)
        assert exc_info.value.code == 302
        assert exc_info.value.filename == ""
        exc_info.value.close()

        # Also prove _send_request converts malformed redirect into DeliveryError.
        monkeypatch.setattr(mod, "_build_https_opener", _loopback_opener)
        with pytest.raises(mod.DeliveryError) as derr:
            mod._send_request(
                "matrix",
                "PUT",
                f"http://127.0.0.1:{first_port}/malformed",
                b"{}",
                {"Authorization": f"Bearer {MATRIX_SENTINEL}"},
            )
        assert str(derr.value) == "matrix: delivery failed (http_302)"
        assert MATRIX_SENTINEL not in str(derr.value)
        assert second_hits == []
    finally:
        first_server.shutdown()
        second_server.shutdown()
        first_server.server_close()
        second_server.server_close()
        t1.join(timeout=2)
        t2.join(timeout=2)


def test_http_exception_bad_status_line_isolated_and_does_not_leak_response(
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

    class _BadStatusOpener:
        def open(self, req: Any, timeout: float = 10) -> _FakeResponse:
            if "pushover.net" in req.full_url:
                raise http.client.BadStatusLine(
                    f"RAW_LEAK {CANARY} {PUSHOVER_SENTINEL}"
                )
            delivered.append(req.full_url)
            return _FakeResponse(200)

    monkeypatch.setattr(mod, "_build_https_opener", lambda: _BadStatusOpener())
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
    assert "BadStatusLine" in combined
    for secret in (CANARY, PUSHOVER_SENTINEL, PUSHOVER_USER, DISCORD_WEBHOOK):
        assert secret not in combined


def test_http_error_fp_is_closed_on_delivery_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_script()
    buf = io.BytesIO(b"secret body")
    held: list[urllib.error.HTTPError] = []

    class _ErrOpener:
        def open(self, req: Any, timeout: float = 10) -> _FakeResponse:
            err = urllib.error.HTTPError(
                req.full_url, 502, "bad gateway", email.message.Message(), buf
            )
            held.append(err)
            raise err

    monkeypatch.setattr(mod, "_build_https_opener", lambda: _ErrOpener())
    with pytest.raises(mod.DeliveryError, match="http_502"):
        mod.send_discord(DISCORD_WEBHOOK, "instagram token expired")
    assert buf.closed
    assert len(held) == 1


@pytest.mark.parametrize(
    "bad_token",
    [
        "",
        "   ",
        "töken_non_ascii_value",
        "token with space",
        "token\twith\ttab",
        "token\x7fdel",
        "token\x1fctrl",
        "token\r\nX-Inject: 1",
        "token\x00null",
    ],
)
def test_matrix_access_token_rejects_non_ascii_whitespace_and_control_chars(
    bad_token: str,
) -> None:
    mod = _load_script()
    with pytest.raises(mod.ConfigError):
        mod.validate_matrix_config(
            "https://matrix.example.org",
            "!room123:example.org",
            bad_token,
            ("matrix.example.org",),
        )


@pytest.mark.parametrize("bad_status", [["ok"], {"a": 1}, 123, True, None])
def test_unhashable_status_field_in_status_json_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_status: Any,
) -> None:
    mod = _load_script()
    status = _write_status(
        tmp_path,
        sources={"youtube": {"status": bad_status, "at": FRESH_AT}},
    )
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
    assert "status file damaged" in (captured.out + captured.err)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_constants_fail_closed_in_notifier(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    literal: str,
) -> None:
    mod = _load_script()
    status_path = tmp_path / "numbers.status.json"
    status_path.write_text(
        '{"version": 1, "committed": true, "updated_at": "'
        + FRESH_AT
        + '", "sources": {"youtube": {"status": "ok", "at": "'
        + FRESH_AT
        + '", "n": '
        + literal
        + "}}}",
        encoding="utf-8",
    )
    report = _write_report(
        tmp_path, [{"source": "youtube", "state": "ok", "days_left": None}]
    )
    rc = mod.main(
        [
            "--status",
            str(status_path),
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
    assert "status file damaged" in (captured.out + captured.err)

    # Also test non-finite literal in report JSON with a valid status file.
    good_status = _write_status(tmp_path)
    bad_report = tmp_path / "bad-report.json"
    bad_report.write_text(
        '{"tokens": [{"source": "youtube", "state": "ok", "days_left": '
        + literal
        + "}]}",
        encoding="utf-8",
    )
    rc2 = mod.main(
        [
            "--status",
            str(good_status),
            "--report-json",
            str(bad_report),
            "--report-exit",
            "0",
            "--dry-run",
        ],
        now=NOW,
        env={},
    )
    captured2 = capsys.readouterr()
    assert rc2 == 2
    assert "report output damaged" in (captured2.out + captured2.err)


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--repeat-threshold", "1"],
        ["--repeat-threshold", "0"],
        ["--repeat-threshold", "-2"],
        ["--max-status-age-hours", "0"],
        ["--max-status-age-hours", "-5"],
    ],
)
def test_invalid_cli_thresholds_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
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
            *extra_args,
        ],
        now=NOW,
        env={},
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "error:" in captured.err


@pytest.mark.parametrize("bad_stamp", ["2026-11-20T06:00:00Z", "not-a-timestamp", 123])
def test_report_status_updated_at_mismatch_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_stamp: Any,
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path, updated_at=FRESH_AT)
    report = _write_report(
        tmp_path,
        [{"source": "youtube", "state": "ok", "days_left": None}],
        status_updated_at=bad_stamp,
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
    assert "token health check failed: report output" in (captured.out + captured.err)


def test_report_matching_status_updated_at_and_ok_report_exits_0(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path, updated_at=FRESH_AT)
    report = _write_report(
        tmp_path,
        [{"source": "youtube", "state": "ok", "days_left": None}],
        status_updated_at=FRESH_AT,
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
    assert rc == 0
    assert captured.out == ""
    assert captured.err == ""


def _run_dry(mod: ModuleType, status: Path, report: Path, report_exit: str) -> int:
    return int(
        mod.main(
            [
                "--status",
                str(status),
                "--report-json",
                str(report),
                "--report-exit",
                report_exit,
                "--dry-run",
            ],
            now=NOW,
            env={},
        )
    )


def test_report_missing_status_updated_at_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path, updated_at=FRESH_AT)
    report = _write_report(
        tmp_path,
        [{"source": "youtube", "state": "ok", "days_left": None}],
        omit_stamp=True,
    )
    assert _run_dry(mod, status, report, "0") == 2
    captured = capsys.readouterr()
    assert "report output stale" in (captured.out + captured.err)


def test_status_source_with_invalid_at_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(
        tmp_path,
        updated_at=FRESH_AT,
        sources={"youtube": {"status": "ok", "at": "bad"}},
    )
    report = _write_report(
        tmp_path, [{"source": "youtube", "state": "ok", "days_left": None}]
    )
    assert _run_dry(mod, status, report, "0") == 2
    captured = capsys.readouterr()
    assert "status file timestamp invalid" in (captured.out + captured.err)


def test_custom_source_slug_is_never_forwarded_in_alert_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    report = _write_report(
        tmp_path,
        [
            {
                "source": "privatehandle",
                "kind": "youtube",
                "state": "expired",
                "days_left": -1,
            },
            {
                "source": "otherhandle",
                "kind": "twitch",
                "state": "rejected",
                "days_left": None,
            },
        ],
        repeated=[
            {"source": "thirdhandle", "consecutive_failures": 5},
        ],
    )
    assert _run_dry(mod, status, report, "3") == 0
    out = capsys.readouterr().out
    assert "youtube token expired" in out
    assert "twitch token rejected" in out
    assert "configured-source source failed repeatedly" in out
    for handle in ("privatehandle", "otherhandle", "thirdhandle"):
        assert handle not in out


def test_alert_lines_are_capped_at_max_alerts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    repeated = [
        {"source": f"src{idx}", "consecutive_failures": 5} for idx in range(100)
    ]
    report = _write_report(tmp_path, [], repeated=repeated)
    assert _run_dry(mod, status, report, "3") == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln]
    assert len(lines) == mod.MAX_ALERTS == 20
    assert "81 additional token health alerts omitted" in lines[-1]


def test_report_ok_contradicting_verified_token_error_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(
        tmp_path,
        sources={"youtube": {"status": "error", "detail": "http_401", "at": FRESH_AT}},
    )
    report = _write_report(
        tmp_path, [{"source": "youtube", "state": "ok", "days_left": None}]
    )
    rc = _run_dry(mod, status, report, "0")
    captured = capsys.readouterr()
    assert rc == 2
    assert rc != 0
    assert "report output contradicts verified status" in (captured.out + captured.err)


def test_report_state_mismatch_and_duplicate_tokens_fail_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(
        tmp_path,
        sources={
            "twitch": {
                "status": "error",
                "detail": "token_rejected",
                "at": FRESH_AT,
            }
        },
    )
    mismatch = _write_report(
        tmp_path, [{"source": "twitch", "state": "expiring", "days_left": 3}]
    )
    assert _run_dry(mod, status, mismatch, "0") == 2
    captured = capsys.readouterr()
    assert "report output contradicts verified status" in (captured.out + captured.err)
    duplicate = _write_report(
        tmp_path,
        [
            {"source": "twitch", "state": "rejected", "days_left": None},
            {"source": "twitch", "state": "rejected", "days_left": None},
        ],
    )
    assert _run_dry(mod, status, duplicate, "0") == 2


def test_deliver_enforces_remaining_budget_timeout_and_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import types

    mod = _load_script()
    timeouts: list[float] = []

    def _fake_send(url: str, message: str, timeout: float = 10) -> None:
        timeouts.append(timeout)

    monkeypatch.setattr(mod, "send_discord", _fake_send)
    channels = [("discord", DISCORD_WEBHOOK)]

    # remaining budget is 5s, so the request timeout is clamped to 5s.
    ticks = iter([0.0, 25.0, 26.0])
    monkeypatch.setattr(
        mod, "time", types.SimpleNamespace(monotonic=lambda: next(ticks))
    )
    assert mod._deliver(channels, ["line"], False) == 0
    assert timeouts == [5.0]

    # the send returns after the deadline: delivery is reported as failed.
    ticks2 = iter([0.0, 1.0, 31.0])
    monkeypatch.setattr(
        mod, "time", types.SimpleNamespace(monotonic=lambda: next(ticks2))
    )
    assert mod._deliver(channels, ["line"], False) == 3
    assert timeouts[-1] == 10
    assert "alert delivery budget exceeded" in capsys.readouterr().err


def test_non_token_source_http_401_does_not_false_alarm(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    healthy = _write_report(tmp_path, [])
    masto = _write_status(
        tmp_path,
        sources={
            "mastodon": {
                "status": "error",
                "detail": "http_401",
                "at": FRESH_AT,
            }
        },
    )
    assert _run_dry(mod, masto, healthy, "0") == 0
    assert "contradicts" not in (capsys.readouterr().out)
    yt = _write_status(
        tmp_path,
        sources={
            "youtube": {
                "status": "error",
                "detail": "http_401",
                "at": FRESH_AT,
            }
        },
    )
    assert _run_dry(mod, yt, healthy, "0") == 2


def test_custom_youtube_slug_http_401_contradicting_ok_report_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(
        tmp_path,
        sources={
            "mychannel": {"status": "error", "detail": "http_401", "at": FRESH_AT}
        },
    )
    report = _write_report(
        tmp_path,
        [{"source": "mychannel", "kind": "youtube", "state": "ok", "days_left": None}],
    )
    assert _run_dry(mod, status, report, "0") == 2
    captured = capsys.readouterr()
    assert "report output contradicts verified status" in (captured.out + captured.err)


def test_report_rejects_malformed_or_non_closed_kind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status = _write_status(tmp_path)
    for bad_kind in (123, "evil-custom"):
        report = _write_report(
            tmp_path,
            [
                {
                    "source": "mychannel",
                    "kind": bad_kind,
                    "state": "ok",
                    "days_left": None,
                }
            ],
        )
        assert _run_dry(mod, status, report, "0") == 2
        captured = capsys.readouterr()
        assert "report output damaged" in (captured.out + captured.err)


def test_status_rejects_malformed_or_oversized_detail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    report = _write_report(tmp_path, [])
    for bad_detail in (123, ["http_401"], "x" * 61):
        status = _write_status(
            tmp_path,
            sources={
                "youtube": {"status": "error", "detail": bad_detail, "at": FRESH_AT}
            },
        )
        assert _run_dry(mod, status, report, "0") == 2
        captured = capsys.readouterr()
        assert "status file damaged" in (captured.out + captured.err)


def test_custom_youtube_slug_omitted_or_spoofed_kind_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load_script()
    status_typed = _write_status(
        tmp_path,
        sources={
            "mychannel": {
                "status": "error",
                "detail": "http_401",
                "kind": "youtube",
                "at": FRESH_AT,
            }
        },
    )
    omitted_kind = _write_report(
        tmp_path,
        [{"source": "mychannel", "state": "ok", "days_left": None}],
        omit_kind=True,
    )
    assert _run_dry(mod, status_typed, omitted_kind, "0") == 2
    captured = capsys.readouterr()
    assert "report output damaged" in (captured.out + captured.err)

    spoofed_kind = _write_report(
        tmp_path,
        [{"source": "mychannel", "kind": "twitch", "state": "ok", "days_left": None}],
    )
    assert _run_dry(mod, status_typed, spoofed_kind, "0") == 2
    captured2 = capsys.readouterr()
    assert "report output contradicts verified status" in (
        captured2.out + captured2.err
    )

    # Legacy status without kind must also fail closed on custom slug + http_401.
    status_untyped = _write_status(
        tmp_path,
        sources={
            "mychannel": {"status": "error", "detail": "http_401", "at": FRESH_AT}
        },
    )
    assert _run_dry(mod, status_untyped, spoofed_kind, "0") == 2
    captured3 = capsys.readouterr()
    assert "report output contradicts verified status" in (
        captured3.out + captured3.err
    )

    # Non-YouTube custom slug with trusted kind does not false-alarm on http_401.
    status_non_yt = _write_status(
        tmp_path,
        sources={
            "myfedi": {
                "status": "error",
                "detail": "http_401",
                "kind": "mastodon",
                "at": FRESH_AT,
            }
        },
    )
    healthy = _write_report(tmp_path, [])
    assert _run_dry(mod, status_non_yt, healthy, "0") == 0
    assert capsys.readouterr().out == ""
