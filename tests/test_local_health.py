# SPDX-License-Identifier: Apache-2.0
"""Tests for local monitoring and alerting (#1229)."""

from __future__ import annotations

import configparser
import json
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reach_around.ops.local_health import (
    CheckResult,
    CheckStatus,
    ConfigValidationError,
    DeliveryError,
    check_backup_freshness,
    check_export_freshness,
    check_systemd_unit,
    evaluate_and_notify,
    format_content_free_alert,
    main,
    validate_discord_webhook,
    validate_matrix_config,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "local-health.py"
UNIT_DIR = ROOT / "deploy" / "systemd"


def _make_fake_systemctl(
    tmp_path: Path, name: str, output: str, exit_code: int = 0
) -> str:
    stub = tmp_path / f"fake-systemctl-{name}"
    stub.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.stdout.write({output!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    os.chmod(stub, 0o700)
    return str(stub)


def _make_grafana_sqlite(path: Path, *, with_meta: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        if with_meta:
            conn.execute(
                "CREATE TABLE grafana_meta "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT"
            )
            conn.execute(
                "INSERT INTO grafana_meta (key, value) VALUES ('schema_version', '5')"
            )
        else:
            conn.execute("CREATE TABLE other (x INTEGER) STRICT")
        conn.commit()
    return path


def _make_backup_bundle(
    backup_dir: Path,
    name: str,
    *,
    with_sums: bool = True,
    with_manifest: bool = True,
) -> Path:
    bdir = backup_dir / name
    bdir.mkdir(parents=True, exist_ok=True)
    if with_sums:
        (bdir / "SHA256SUMS").write_text(
            "0" * 64 + "  manifest.json\n", encoding="utf-8"
        )
    if with_manifest:
        (bdir / "manifest.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    return bdir


def test_systemd_unit_tri_state_persistent_and_oneshot(tmp_path: Path) -> None:
    # Active persistent service -> OK
    ok_stub = _make_fake_systemctl(
        tmp_path, "ok", "loaded\nactive\nrunning\nsuccess\n0\n"
    )
    r_ok = check_systemd_unit("reach-around-grafana.service", systemctl_bin=ok_stub)
    assert r_ok.status is CheckStatus.OK and r_ok.code == "ok"

    # Failed persistent service -> ALERT
    fail_stub = _make_fake_systemctl(
        tmp_path, "fail", "loaded\nfailed\nfailed\nexit-code\n1\n"
    )
    r_fail = check_systemd_unit("reach-around-grafana.service", systemctl_bin=fail_stub)
    assert r_fail.status is CheckStatus.ALERT and r_fail.code == "unit_failed"

    # Inactive persistent service -> ALERT
    inactive_stub = _make_fake_systemctl(
        tmp_path, "inactive", "loaded\ninactive\ndead\nsuccess\n0\n"
    )
    r_inact = check_systemd_unit(
        "reach-around-grafana.service", systemctl_bin=inactive_stub
    )
    assert r_inact.status is CheckStatus.ALERT and r_inact.code == "unit_inactive"

    # Inactive oneshot with Result=success and ExecMainStatus=0 -> OK
    r_one_ok = check_systemd_unit(
        "reach-around.service", oneshot=True, systemctl_bin=inactive_stub
    )
    assert r_one_ok.status is CheckStatus.OK and r_one_ok.code == "ok"

    # Failed oneshot -> ALERT
    r_one_fail = check_systemd_unit(
        "reach-around.service", oneshot=True, systemctl_bin=fail_stub
    )
    assert r_one_fail.status is CheckStatus.ALERT and r_one_fail.code == "unit_failed"

    # Unreachable systemctl (non-zero exit) -> UNKNOWN, never false OK or false ALERT
    err_stub = _make_fake_systemctl(tmp_path, "err", "", exit_code=1)
    r_unk = check_systemd_unit("reach-around-grafana.service", systemctl_bin=err_stub)
    assert r_unk.status is CheckStatus.UNKNOWN and r_unk.code == "systemd_unreachable"

    # Truncated output -> UNKNOWN parse error
    bad_stub = _make_fake_systemctl(tmp_path, "bad", "loaded\nactive\n")
    r_parse = check_systemd_unit("reach-around-grafana.service", systemctl_bin=bad_stub)
    assert (
        r_parse.status is CheckStatus.UNKNOWN and r_parse.code == "systemd_parse_error"
    )

    # Invalid unit name refused
    with pytest.raises(ConfigValidationError):
        check_systemd_unit("--evil.service", systemctl_bin=ok_stub)


def test_export_freshness_ok_stale_missing_invalid_symlink_and_skew(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    export = _make_grafana_sqlite(tmp_path / "grafana.sqlite3")
    fresh_ts = (now - timedelta(hours=2)).timestamp()
    os.utime(export, (fresh_ts, fresh_ts))

    r_ok = check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_ok.status is CheckStatus.OK and r_ok.age_hours == 2

    stale_ts = (now - timedelta(hours=30)).timestamp()
    os.utime(export, (stale_ts, stale_ts))
    r_stale = check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_stale.status is CheckStatus.ALERT and r_stale.code == "export_stale"
    assert r_stale.age_hours == 30

    future_ts = (now + timedelta(hours=2)).timestamp()
    os.utime(export, (future_ts, future_ts))
    r_skew = check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_skew.status is CheckStatus.UNKNOWN and r_skew.code == "clock_skew"

    link = tmp_path / "link.sqlite3"
    link.symlink_to(export)
    r_link = check_export_freshness(link, now=now)
    assert r_link.status is CheckStatus.UNKNOWN and r_link.code == "export_unreadable"

    r_miss = check_export_freshness(tmp_path / "missing.sqlite3", now=now)
    assert r_miss.status is CheckStatus.ALERT and r_miss.code == "export_missing"

    no_meta = _make_grafana_sqlite(tmp_path / "nometa.sqlite3", with_meta=False)
    r_nometa = check_export_freshness(no_meta, now=now)
    assert r_nometa.status is CheckStatus.ALERT and r_nometa.code == "export_invalid"

    garbage = tmp_path / "garbage.sqlite3"
    garbage.write_text("not sqlite", encoding="utf-8")
    r_bad = check_export_freshness(garbage, now=now)
    assert r_bad.status is CheckStatus.ALERT and r_bad.code == "export_invalid"


def test_backup_freshness_strict_newest_and_unreadable(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bdir = tmp_path / "backups"
    bdir.mkdir(mode=0o700)

    # Empty dir -> ALERT backup_missing
    assert check_backup_freshness(bdir, now=now).code == "backup_missing"

    # Healthy recent backup -> OK
    _make_backup_bundle(bdir, "local-20261217T030000Z")
    r_ok = check_backup_freshness(bdir, max_age_hours=36.0, now=now)
    assert r_ok.status is CheckStatus.OK and r_ok.age_hours == 9

    # Newer broken backup (missing SHA256SUMS) must ALERT, never hide behind OK.
    _make_backup_bundle(bdir, "local-20261217T100000Z", with_sums=False)
    r_broken = check_backup_freshness(bdir, max_age_hours=36.0, now=now)
    assert r_broken.status is CheckStatus.ALERT and r_broken.code == "backup_invalid"

    # Stale backup -> ALERT backup_stale
    stale_dir = tmp_path / "stale-backups"
    stale_dir.mkdir(mode=0o700)
    _make_backup_bundle(stale_dir, "local-20261210T030000Z")
    r_stale = check_backup_freshness(stale_dir, max_age_hours=36.0, now=now)
    assert r_stale.status is CheckStatus.ALERT and r_stale.code == "backup_stale"

    # Missing/symlink backup dir -> UNKNOWN
    r_unk = check_backup_freshness(tmp_path / "does-not-exist", now=now)
    assert r_unk.status is CheckStatus.UNKNOWN and r_unk.code == "backup_dir_unreadable"


def test_state_transitions_and_failed_delivery_preserves_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reach_around.ops.local_health as lh

    sent: list[str] = []
    should_fail = [False]

    def fake_send(_url: str, msg: str) -> None:
        if should_fail[0]:
            raise DeliveryError("simulated network outage")
        sent.append(msg)

    monkeypatch.setattr(lh, "send_discord_alert", fake_send)
    state_file = tmp_path / "state.json"
    webhook = (
        "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx"
    )
    t0 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)

    # First ALERT with failing delivery: must NOT mark delivered in state!
    should_fail[0] = True
    alert_res = [
        CheckResult("grafana_export", "export", CheckStatus.ALERT, "export_stale", 30)
    ]
    msgs, failed = evaluate_and_notify(
        alert_res, state_path=state_file, discord_webhook=webhook, now=t0
    )
    assert failed is True
    assert msgs == []
    assert sent == []
    assert json.loads(state_file.read_text(encoding="utf-8")) == {}
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # Retry succeeds -> sends once, records state.
    should_fail[0] = False
    msgs, failed = evaluate_and_notify(
        alert_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(minutes=30),
    )
    assert failed is False
    assert len(msgs) == 1 and "ALERT" in msgs[0]
    assert len(sent) == 1

    # Same ALERT 1 hour later -> deduplicated (no spam).
    msgs, failed = evaluate_and_notify(
        alert_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(hours=1),
    )
    assert failed is False and msgs == []

    # Recovery to OK -> notifies recovery once.
    ok_res = [CheckResult("grafana_export", "export", CheckStatus.OK, "ok", 0)]
    msgs, failed = evaluate_and_notify(
        ok_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(hours=2),
    )
    assert failed is False and len(msgs) == 1 and "recovered" in msgs[0]


def test_webhook_and_matrix_validation_and_content_free_messages() -> None:
    good_discord = (
        "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx"
    )
    assert validate_discord_webhook(good_discord) == good_discord
    for bad in (
        "http://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx",
        "https://evil.example/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx",
        good_discord + "?wait=true",
    ):
        with pytest.raises(ConfigValidationError):
            validate_discord_webhook(bad)

    base, room, tok = validate_matrix_config(
        "https://matrix.example.org",
        "!room1:example.org",
        "tok_123",
        ("matrix.example.org",),
    )
    assert (base, room, tok) == (
        "https://matrix.example.org",
        "!room1:example.org",
        "tok_123",
    )
    for bad_srv in (
        "http://matrix.example.org",
        "https://127.0.0.1",
        "https://matrix.local",
        "https://other.example.org",
    ):
        with pytest.raises(ConfigValidationError):
            validate_matrix_config(
                bad_srv, "!room1:example.org", "tok_123", ("matrix.example.org",)
            )

    msg = format_content_free_alert(
        CheckResult(
            "/secret/path/leak", "export", CheckStatus.UNKNOWN, "export_unreadable"
        ),
        datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC),
    )
    assert "/secret/path/leak" not in msg
    assert "local_check" in msg
    assert "UNKNOWN" in msg


def test_cli_exit_codes_and_systemd_units_and_docs(tmp_path: Path) -> None:
    export = _make_grafana_sqlite(tmp_path / "grafana.sqlite3")
    bdir = tmp_path / "backups"
    bdir.mkdir(mode=0o700)
    now = datetime.now(UTC)
    _make_backup_bundle(bdir, f"local-{now.strftime('%Y%m%dT%H%M%SZ')}")

    run_ok = subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--export-file",
            str(export),
            "--backup-dir",
            str(bdir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run_ok.returncode == 0, run_ok.stderr
    payload: dict[str, Any] = json.loads(run_ok.stdout)
    assert payload["delivery_failed"] is False
    assert all(r["status"] == "OK" for r in payload["results"])
    assert str(tmp_path) not in run_ok.stdout

    # Missing export -> exit 1 (ALERT)
    assert main(["--export-file", str(tmp_path / "missing.sqlite3")]) == 1
    # Unreadable backup dir -> exit 3 (UNKNOWN)
    assert main(["--backup-dir", str(tmp_path / "missing-dir")]) == 3

    svc = configparser.ConfigParser(interpolation=None)
    svc.read(UNIT_DIR / "reach-around-local-health.service", encoding="utf-8")
    assert svc["Service"]["Type"] == "oneshot"
    assert svc["Service"]["UMask"] == "0077"
    assert svc["Service"]["NoNewPrivileges"] == "yes"
    assert "local-health.py" in svc["Service"]["ExecStart"]

    tmr = configparser.ConfigParser(interpolation=None)
    tmr.read(UNIT_DIR / "reach-around-local-health.timer", encoding="utf-8")
    assert tmr["Timer"]["Persistent"] == "true"
    assert tmr["Timer"]["Unit"] == "reach-around-local-health.service"
    assert tmr["Install"]["WantedBy"] == "timers.target"

    alerts_doc = (ROOT / "docs" / "alerts.md").read_text(encoding="utf-8")
    assert "Local host health alerts (#1229)" in alerts_doc
    assert "UNKNOWN" in alerts_doc
    assert "\u2014" not in alerts_doc
