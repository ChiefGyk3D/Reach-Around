# SPDX-License-Identifier: Apache-2.0
"""Tests for local monitoring and alerting (#1229)."""

from __future__ import annotations

import configparser
import hashlib
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import types
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "local-health.py"
UNIT_DIR = ROOT / "deploy" / "systemd"


def _load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("local_health_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


lh = _load_module()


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
    (bdir / "observations.sqlite3").write_bytes(b"payload")
    digest = hashlib.sha256(b"payload").hexdigest()
    if with_manifest:
        (bdir / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "store_included": True,
                    "export_included": False,
                    "files": {"observations.sqlite3": {"bytes": 7, "sha256": digest}},
                }
            )
            + "\n",
            encoding="utf-8",
        )
    if with_sums:
        _write_sums(
            bdir, "observations.sqlite3", *(["manifest.json"] if with_manifest else [])
        )
    return bdir


def _write_sums(bundle: Path, *names: str) -> None:
    (bundle / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()}  {name}\n"
            for name in names
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("state", "result", "status", "code"),
    [
        ("activating", "success", "0", "unit_transitioning"),
        ("inactive", "", "", "unit_indeterminate"),
        ("inactive", " ", "0", "unit_indeterminate"),
        ("inactive", "success", " ", "unit_indeterminate"),
        ("inactive", "exit-code", "", "unit_failed"),
        ("inactive", "success", "1", "unit_failed"),
        ("active", "success", "", "ok"),
        ("active", "success", "1", "unit_failed"),
    ],
)
def test_oneshot_completion(
    tmp_path: Path, state: str, result: str, status: str, code: str
) -> None:
    stub = _make_fake_systemctl(
        tmp_path, state, f"loaded\n{state}\nexited\n{result}\n{status}\n"
    )
    res = lh.check_systemd_unit(
        "reach-around.service", oneshot=True, systemctl_bin=stub
    )
    expected = {"ok": lh.CheckStatus.OK, "unit_failed": lh.CheckStatus.ALERT}
    assert res.status is expected.get(code, lh.CheckStatus.UNKNOWN)
    assert res.code == code


@pytest.mark.parametrize("change", ["payload", "manifest", "sha256", "bytes", "sums"])
def test_backup_integrity(tmp_path: Path, change: str) -> None:
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    bundle = _make_backup_bundle(tmp_path, "local-20261217T100000Z")
    name = "observations.sqlite3"
    manifest = bundle / "manifest.json"
    if change == "payload":
        (bundle / name).write_bytes(b"payloae")
    elif change == "manifest":
        manifest.write_bytes(manifest.read_bytes() + b" ")
    elif change == "sums":
        (bundle / "SHA256SUMS").write_text("0" * 64 + f"  {name}\n", encoding="utf-8")
    else:
        obj = json.loads(manifest.read_bytes())
        obj["files"][name][change] = 8 if change == "bytes" else "0" * 64
        manifest.write_text(json.dumps(obj), encoding="utf-8")
        _write_sums(bundle, name, "manifest.json")
    res = lh.check_backup_freshness(tmp_path, now=now)
    assert res.status is lh.CheckStatus.ALERT and res.code == "backup_invalid"


@pytest.mark.parametrize(
    ("included", "has_export"), [(True, False), (False, True), (True, True)]
)
def test_backup_export_flag(tmp_path: Path, included: bool, has_export: bool) -> None:
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    bundle = _make_backup_bundle(tmp_path, "local-20261217T100000Z")
    manifest = bundle / "manifest.json"
    obj = json.loads(manifest.read_bytes())
    obj["export_included"] = included
    if has_export:
        name = "exports/grafana.sqlite3"
        (bundle / "exports").mkdir()
        (bundle / name).write_bytes(b"export")
        obj["files"][name] = {
            "bytes": 6,
            "sha256": hashlib.sha256(b"export").hexdigest(),
        }
    manifest.write_text(json.dumps(obj), encoding="utf-8")
    _write_sums(bundle, *obj["files"], "manifest.json")
    res = lh.check_backup_freshness(tmp_path, now=now)
    if included and has_export:
        assert res.status is lh.CheckStatus.OK
    else:
        assert res.status is lh.CheckStatus.ALERT and res.code == "backup_invalid"


def test_backup_intermediate_symlink(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    bundle = tmp_path / "db-20261217T100000Z"
    data = bundle / "data"
    data.mkdir(parents=True)
    (data / "file").write_bytes(b"x" * 65537)
    _write_sums(bundle, "data/file")
    assert (
        lh.check_backup_freshness(tmp_path, prefix="db-", now=now).status
        is lh.CheckStatus.OK
    )
    external = data.rename(tmp_path / "external")
    data.symlink_to(external, target_is_directory=True)
    res = lh.check_backup_freshness(tmp_path, prefix="db-", now=now)
    assert res.status is lh.CheckStatus.ALERT and res.code == "backup_invalid"


def test_persistent_unit_transitioning_is_unknown(tmp_path: Path) -> None:
    for state in ("activating", "reloading"):
        stub = _make_fake_systemctl(
            tmp_path, state, f"loaded\n{state}\nstart\nsuccess\n0\n"
        )
        res = lh.check_systemd_unit("reach-around-grafana.service", systemctl_bin=stub)
        assert res.status is lh.CheckStatus.UNKNOWN
        assert res.code == "unit_transitioning"


def test_backup_dummy_bundle_and_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    dummy = tmp_path / "dummy"
    bdir = dummy / "local-20261217T100000Z"
    bdir.mkdir(parents=True)
    (bdir / "SHA256SUMS").write_text("0" * 64 + "  manifest.json\n", encoding="utf-8")
    (bdir / "manifest.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    res = lh.check_backup_freshness(dummy, now=now)
    assert res.status is lh.CheckStatus.ALERT and res.code == "backup_invalid"

    good = tmp_path / "good"
    good.mkdir(mode=0o700)
    _make_backup_bundle(good, "local-20261217T100000Z")
    real_open = os.open

    def fake_open(path: Any, flags: int, *a: Any, **kw: Any) -> int:
        if str(path).endswith("SHA256SUMS"):
            raise PermissionError(13, "denied")
        return real_open(path, flags, *a, **kw)

    monkeypatch.setattr(lh.os, "open", fake_open)
    res2 = lh.check_backup_freshness(good, now=now)
    assert res2.status is lh.CheckStatus.UNKNOWN and res2.code == "backup_unreadable"


def test_state_unsafe_perms_and_timestamps(tmp_path: Path) -> None:
    sdir = tmp_path / "st"
    sdir.mkdir(mode=0o700)
    sfile = sdir / "state.json"
    sfile.write_text("{}", encoding="utf-8")
    os.chmod(sfile, 0o644)
    with pytest.raises(lh.DeliveryError):
        lh.load_state(sfile)
    os.chmod(sfile, 0o600)
    assert lh.load_state(sfile) == {}
    os.chmod(sdir, 0o770)  # noqa: S103 - deliberately unsafe fixture
    with pytest.raises(lh.DeliveryError):
        lh.load_state(sfile)
    with pytest.raises(lh.DeliveryError):
        lh.save_state_atomic(sfile, {})
    os.chmod(sdir, 0o700)

    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    res = lh.CheckResult("x", "export", lh.CheckStatus.ALERT, "export_stale", 30)

    def prev(ts: str) -> dict[str, str]:
        return {"status": "ALERT", "code": "export_stale", "notified_utc": ts}

    assert lh.should_notify(prev("2026-12-19T00:00:00"), res, now) is True
    future = (now + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert lh.should_notify(prev(future), res, now) is True
    recent = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert lh.should_notify(prev(recent), res, now) is False


def test_systemd_unit_tri_state_and_trusted_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_stub = _make_fake_systemctl(
        tmp_path, "ok", "loaded\nactive\nrunning\nsuccess\n0\n"
    )
    r_ok = lh.check_systemd_unit("reach-around-grafana.service", systemctl_bin=ok_stub)
    assert r_ok.status is lh.CheckStatus.OK and r_ok.code == "ok"

    fail_stub = _make_fake_systemctl(
        tmp_path, "fail", "loaded\nfailed\nfailed\nexit-code\n1\n"
    )
    r_fail = lh.check_systemd_unit(
        "reach-around-grafana.service", systemctl_bin=fail_stub
    )
    assert r_fail.status is lh.CheckStatus.ALERT and r_fail.code == "unit_failed"

    inactive_stub = _make_fake_systemctl(
        tmp_path, "inactive", "loaded\ninactive\ndead\nsuccess\n0\n"
    )
    r_inact = lh.check_systemd_unit(
        "reach-around-grafana.service", systemctl_bin=inactive_stub
    )
    assert r_inact.status is lh.CheckStatus.ALERT and r_inact.code == "unit_inactive"

    r_one_ok = lh.check_systemd_unit(
        "reach-around.service", oneshot=True, systemctl_bin=inactive_stub
    )
    assert r_one_ok.status is lh.CheckStatus.OK and r_one_ok.code == "ok"

    r_one_fail = lh.check_systemd_unit(
        "reach-around.service", oneshot=True, systemctl_bin=fail_stub
    )
    assert (
        r_one_fail.status is lh.CheckStatus.ALERT and r_one_fail.code == "unit_failed"
    )

    err_stub = _make_fake_systemctl(tmp_path, "err", "", exit_code=1)
    r_unk = lh.check_systemd_unit(
        "reach-around-grafana.service", systemctl_bin=err_stub
    )
    assert (
        r_unk.status is lh.CheckStatus.UNKNOWN and r_unk.code == "systemd_unreachable"
    )

    bad_stub = _make_fake_systemctl(tmp_path, "bad", "loaded\nactive\n")
    r_parse = lh.check_systemd_unit(
        "reach-around-grafana.service", systemctl_bin=bad_stub
    )
    assert (
        r_parse.status is lh.CheckStatus.UNKNOWN
        and r_parse.code == "systemd_parse_error"
    )

    with pytest.raises(lh.ConfigValidationError):
        lh.check_systemd_unit("--evil.service", systemctl_bin=ok_stub)

    # Caller PATH must NOT hijack systemctl resolution or subprocess PATH.
    evil_dir = tmp_path / "evil-bin"
    evil_dir.mkdir()
    evil_sc = evil_dir / "systemctl"
    evil_sc.write_text(
        "#!/bin/sh\nprintf 'loaded\\nactive\\nrunning\\nsuccess\\n0\\n'\n"
    )
    os.chmod(evil_sc, 0o700)
    monkeypatch.setenv("PATH", str(evil_dir))
    monkeypatch.setattr(lh, "TRUSTED_PATH", str(tmp_path / "empty-trusted"))
    r_hijack = lh.check_systemd_unit("reach-around-grafana.service")
    assert r_hijack.status is lh.CheckStatus.UNKNOWN
    assert lh._scrubbed_systemd_env()["PATH"] == str(tmp_path / "empty-trusted")


def test_export_freshness_ok_stale_missing_invalid_symlink_fifo_and_skew(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    export = _make_grafana_sqlite(tmp_path / "grafana#1.sqlite3")
    fresh_ts = (now - timedelta(hours=2)).timestamp()
    os.utime(export, (fresh_ts, fresh_ts))

    r_ok = lh.check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_ok.status is lh.CheckStatus.OK and r_ok.age_hours == 2

    stale_ts = (now - timedelta(hours=30)).timestamp()
    os.utime(export, (stale_ts, stale_ts))
    r_stale = lh.check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_stale.status is lh.CheckStatus.ALERT and r_stale.code == "export_stale"
    assert r_stale.age_hours == 30

    future_ts = (now + timedelta(hours=2)).timestamp()
    os.utime(export, (future_ts, future_ts))
    r_skew = lh.check_export_freshness(export, max_age_hours=26.0, now=now)
    assert r_skew.status is lh.CheckStatus.UNKNOWN and r_skew.code == "clock_skew"

    link = tmp_path / "link.sqlite3"
    link.symlink_to(export)
    r_link = lh.check_export_freshness(link, now=now)
    assert (
        r_link.status is lh.CheckStatus.UNKNOWN and r_link.code == "export_unreadable"
    )

    fifo = tmp_path / "export.fifo"
    os.mkfifo(fifo)
    r_fifo = lh.check_export_freshness(fifo, now=now)
    assert (
        r_fifo.status is lh.CheckStatus.UNKNOWN and r_fifo.code == "export_unreadable"
    )

    r_miss = lh.check_export_freshness(tmp_path / "missing.sqlite3", now=now)
    assert r_miss.status is lh.CheckStatus.ALERT and r_miss.code == "export_missing"

    no_meta = _make_grafana_sqlite(tmp_path / "nometa.sqlite3", with_meta=False)
    r_nometa = lh.check_export_freshness(no_meta, now=now)
    assert r_nometa.status is lh.CheckStatus.ALERT and r_nometa.code == "export_invalid"

    garbage = tmp_path / "garbage.sqlite3"
    garbage.write_text("not sqlite", encoding="utf-8")
    r_bad = lh.check_export_freshness(garbage, now=now)
    assert r_bad.status is lh.CheckStatus.ALERT and r_bad.code == "export_invalid"


def test_input_freshness_ok_stale_missing_invalid_symlink_fifo_and_skew(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    inp = tmp_path / "export.json"
    inp.write_text('{"version":1,"tables":{"view_daily":[]}}\n', encoding="utf-8")
    fresh_ts = (now - timedelta(hours=2)).timestamp()
    os.utime(inp, (fresh_ts, fresh_ts))

    r_ok = lh.check_input_freshness(inp, max_age_hours=26.0, now=now)
    assert r_ok.status is lh.CheckStatus.OK and r_ok.age_hours == 2
    assert r_ok.name == "pull_input" and r_ok.kind == "input"

    stale_ts = (now - timedelta(hours=30)).timestamp()
    os.utime(inp, (stale_ts, stale_ts))
    r_stale = lh.check_input_freshness(inp, max_age_hours=26.0, now=now)
    assert r_stale.status is lh.CheckStatus.ALERT and r_stale.code == "input_stale"
    assert r_stale.age_hours == 30

    alert_msg = lh.format_content_free_alert(r_stale, now)
    assert "pull_input" in alert_msg and str(tmp_path) not in alert_msg

    future_ts = (now + timedelta(hours=2)).timestamp()
    os.utime(inp, (future_ts, future_ts))
    r_skew = lh.check_input_freshness(inp, max_age_hours=26.0, now=now)
    assert r_skew.status is lh.CheckStatus.UNKNOWN and r_skew.code == "clock_skew"

    link = tmp_path / "link.json"
    link.symlink_to(inp)
    r_link = lh.check_input_freshness(link, now=now)
    assert r_link.status is lh.CheckStatus.UNKNOWN and r_link.code == "input_unreadable"

    fifo = tmp_path / "export.fifo"
    os.mkfifo(fifo)
    r_fifo = lh.check_input_freshness(fifo, now=now)
    assert r_fifo.status is lh.CheckStatus.UNKNOWN and r_fifo.code == "input_unreadable"

    r_miss = lh.check_input_freshness(tmp_path / "missing.json", now=now)
    assert r_miss.status is lh.CheckStatus.ALERT and r_miss.code == "input_missing"

    for idx, bad_payload in enumerate(
        (
            "",
            "not json",
            '{"version":2,"tables":{"view_daily":[]}}',
            '{"version":true,"tables":{"view_daily":[]}}',
            '{"version":1,"version":1,"tables":{"view_daily":[]}}',
            '{"version":1,"tables":{}}',
            '{"version":1,"tables":{"view_daily":"not-a-list"}}',
            '{"version":1,"tables":{"view_daily":[NaN]}}',
        )
    ):
        bad_file = tmp_path / f"bad-{idx}.json"
        bad_file.write_text(bad_payload, encoding="utf-8")
        res = lh.check_input_freshness(bad_file, now=now)
        assert res.status is lh.CheckStatus.ALERT and res.code == "input_invalid"

    monkeypatch.setattr(lh, "MAX_INPUT_BYTES", 16)
    r_big = lh.check_input_freshness(inp, now=now)
    assert r_big.status is lh.CheckStatus.ALERT and r_big.code == "input_invalid"


@pytest.mark.parametrize(
    "bad_payload",
    [
        pytest.param(
            '{"version":1,"tables":{"view_daily":[{"count":1e400}]}}',
            id="non-finite-float-overflow",
        ),
        pytest.param(
            '{"version":1,"tables":{"view_daily":[1,2,3]}}',
            id="scalar-table-rows",
        ),
        pytest.param(
            '{"version":1,"tables":{"view_daily":[]},"extra":true}',
            id="extra-top-level-key",
        ),
    ],
)
def test_input_freshness_rejects_non_finite_float_scalar_rows_and_extra_keys(
    tmp_path: Path, bad_payload: str
) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(bad_payload, encoding="utf-8")
    fresh_ts = (now - timedelta(hours=1)).timestamp()
    os.utime(bad_file, (fresh_ts, fresh_ts))
    res = lh.check_input_freshness(bad_file, now=now)
    assert res.status is lh.CheckStatus.ALERT and res.code == "input_invalid"


def test_input_freshness_accepts_dict_rows_with_finite_floats(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    good_file = tmp_path / "good.json"
    good_file.write_text(
        '{"version":1,"tables":{"view_daily":[{"day":"2026-12-17","rate":0.5}]}}\n',
        encoding="utf-8",
    )
    fresh_ts = (now - timedelta(hours=1)).timestamp()
    os.utime(good_file, (fresh_ts, fresh_ts))
    res = lh.check_input_freshness(good_file, now=now)
    assert res.status is lh.CheckStatus.OK and res.age_hours == 1


def test_backup_freshness_strict_newest_and_unreadable(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    bdir = tmp_path / "backups"
    bdir.mkdir(mode=0o700)

    assert lh.check_backup_freshness(bdir, now=now).code == "backup_missing"

    _make_backup_bundle(bdir, "local-20261217T030000Z")
    r_ok = lh.check_backup_freshness(bdir, max_age_hours=36.0, now=now)
    assert r_ok.status is lh.CheckStatus.OK and r_ok.age_hours == 9

    _make_backup_bundle(bdir, "local-20261217T100000Z", with_sums=False)
    r_broken = lh.check_backup_freshness(bdir, max_age_hours=36.0, now=now)
    assert r_broken.status is lh.CheckStatus.ALERT and r_broken.code == "backup_invalid"

    stale_dir = tmp_path / "stale-backups"
    stale_dir.mkdir(mode=0o700)
    _make_backup_bundle(stale_dir, "local-20261210T030000Z")
    r_stale = lh.check_backup_freshness(stale_dir, max_age_hours=36.0, now=now)
    assert r_stale.status is lh.CheckStatus.ALERT and r_stale.code == "backup_stale"

    r_unk = lh.check_backup_freshness(tmp_path / "does-not-exist", now=now)
    assert (
        r_unk.status is lh.CheckStatus.UNKNOWN and r_unk.code == "backup_dir_unreadable"
    )


def test_state_transitions_zero_channel_and_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    should_fail = [False]

    def fake_send(_url: str, msg: str) -> None:
        if should_fail[0]:
            raise lh.DeliveryError("simulated network outage")
        sent.append(msg)

    monkeypatch.setattr(lh, "send_discord_alert", fake_send)
    state_file = tmp_path / "state.json"
    webhook = (
        "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx"
    )
    t0 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)
    alert_res = [
        lh.CheckResult(
            "grafana_export", "export", lh.CheckStatus.ALERT, "export_stale", 30
        )
    ]

    # Zero-channel (stdout-only) mode must NOT advance notified_utc dedup state.
    msgs, failed = lh.evaluate_and_notify(alert_res, state_path=state_file, now=t0)
    assert failed is False and len(msgs) == 1
    assert json.loads(state_file.read_text(encoding="utf-8")) == {}

    # First ALERT with failing Discord delivery: must NOT mark delivered in state!
    should_fail[0] = True
    msgs, failed = lh.evaluate_and_notify(
        alert_res, state_path=state_file, discord_webhook=webhook, now=t0
    )
    assert failed is True and msgs == [] and sent == []
    assert json.loads(state_file.read_text(encoding="utf-8")) == {}
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    # Retry succeeds -> sends once, records state.
    should_fail[0] = False
    msgs, failed = lh.evaluate_and_notify(
        alert_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(minutes=30),
    )
    assert failed is False and len(msgs) == 1 and "ALERT" in msgs[0]
    assert len(sent) == 1

    # Same ALERT 1 hour later -> deduplicated.
    msgs, failed = lh.evaluate_and_notify(
        alert_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(hours=1),
    )
    assert failed is False and msgs == []

    # Recovery to OK -> notifies recovery once.
    ok_res = [lh.CheckResult("grafana_export", "export", lh.CheckStatus.OK, "ok", 0)]
    msgs, failed = lh.evaluate_and_notify(
        ok_res,
        state_path=state_file,
        discord_webhook=webhook,
        now=t0 + timedelta(hours=2),
    )
    assert failed is False and len(msgs) == 1 and "recovered" in msgs[0]

    # State write OSError converts to DeliveryError (exit 3 in main).
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(lh.DeliveryError, match="cannot write alert state"):
        lh.save_state_atomic(blocker / "state.json", {})


def test_webhook_matrix_validation_embedded_ip_and_bad_secret_encoding(
    tmp_path: Path,
) -> None:
    good_discord = (
        "https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx"
    )
    assert lh.validate_discord_webhook(good_discord) == good_discord
    for bad in (
        "http://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx",
        "https://evil.example/api/webhooks/123456789012345678/abcdefghijklmnopqrstuvwx",
        good_discord + "?wait=true",
    ):
        with pytest.raises(lh.ConfigValidationError):
            lh.validate_discord_webhook(bad)

    base, room, tok = lh.validate_matrix_config(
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
        "https://127-0-0-1.example.org",
        "https://127.0.0.1.example.org",
        "https://7f000001.example.org",
        "https://0x7f.example.org",
        "https://matrix.example.org:notaport",
    ):
        with pytest.raises(lh.ConfigValidationError):
            lh.validate_matrix_config(
                bad_srv,
                "!room1:example.org",
                "tok_123",
                (
                    "matrix.example.org",
                    "127-0-0-1.example.org",
                    "127.0.0.1.example.org",
                    "7f000001.example.org",
                    "0x7f.example.org",
                ),
            )

    bad_utf8 = tmp_path / "bad-secret"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    os.chmod(bad_utf8, 0o600)
    with pytest.raises(lh.ConfigValidationError, match="UTF-8"):
        lh._read_secret_file(bad_utf8)

    msg = lh.format_content_free_alert(
        lh.CheckResult(
            "/secret/path/leak", "export", lh.CheckStatus.UNKNOWN, "export_unreadable"
        ),
        datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC),
    )
    assert "/secret/path/leak" not in msg
    assert "local_check" in msg
    assert "UNKNOWN" in msg


def test_alert_unit_names() -> None:
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)

    def alert(name: str) -> str:
        result = lh.CheckResult(name, "unit", lh.CheckStatus.ALERT, "unit_failed")
        message: str = lh.format_content_free_alert(result, now)
        return message

    msg = alert("prod-db.example.com.service")
    assert "prod-db.example.com" not in msg
    assert "local_unit" in msg
    assert "reach-around-grafana.service" in alert("reach-around-grafana.service")


def test_cli_exit_codes_and_systemd_units_and_docs(tmp_path: Path) -> None:
    export = _make_grafana_sqlite(tmp_path / "grafana.sqlite3")
    pull_input = tmp_path / "export.json"
    pull_input.write_text(
        '{"version":1,"tables":{"view_daily":[]}}\n', encoding="utf-8"
    )
    bdir = tmp_path / "backups"
    bdir.mkdir(mode=0o700)
    now = datetime.now(UTC)
    _make_backup_bundle(bdir, f"local-{now.strftime('%Y%m%dT%H%M%SZ')}")

    run_ok = subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--input-file",
            str(pull_input),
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
    assert {r["name"] for r in payload["results"]} == {
        "pull_input",
        "grafana_export",
        "backup_local",
    }
    assert all(r["status"] == "OK" for r in payload["results"])
    assert str(tmp_path) not in run_ok.stdout

    assert lh.main(["--input-file", str(tmp_path / "missing.json")]) == 1
    assert lh.main(["--export-file", str(tmp_path / "missing.sqlite3")]) == 1
    assert lh.main(["--backup-dir", str(tmp_path / "missing-dir")]) == 3

    svc = configparser.ConfigParser(interpolation=None)
    svc.read(UNIT_DIR / "reach-around-local-health.service", encoding="utf-8")
    assert svc["Service"]["Type"] == "oneshot"
    assert svc["Service"]["UMask"] == "0077"
    assert svc["Service"]["NoNewPrivileges"] == "yes"
    assert "local-health.py" in svc["Service"]["ExecStart"]
    assert "--oneshot-unit reach-around-pull.service" in svc["Service"]["ExecStart"]
    assert (
        "--input-file %h/reach-around-grafana/input/export.json"
        in svc["Service"]["ExecStart"]
    )

    tmr = configparser.ConfigParser(interpolation=None)
    tmr.read(UNIT_DIR / "reach-around-local-health.timer", encoding="utf-8")
    assert tmr["Timer"]["Persistent"] == "true"
    assert tmr["Timer"]["Unit"] == "reach-around-local-health.service"
    assert tmr["Install"]["WantedBy"] == "timers.target"

    alerts_doc = (ROOT / "docs" / "alerts.md").read_text(encoding="utf-8")
    assert "Local host health alerts (#1229)" in alerts_doc
    assert "UNKNOWN" in alerts_doc
    assert "examples/grafana/" in alerts_doc
    assert "\u2014" not in alerts_doc
