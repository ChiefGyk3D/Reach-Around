# SPDX-License-Identifier: Apache-2.0
"""Tests for local observations and export folder backups (#1230)."""

from __future__ import annotations

import configparser
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reach_around.ops.local_backup import (
    BackupError,
    RefusedError,
    create_local_backup,
    main,
    run_restore_drill,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup-local.py"
UNIT_DIR = ROOT / "deploy" / "systemd"


def _make_store(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY) STRICT"
        )
        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")
        conn.execute(
            "CREATE TABLE observations (id INTEGER PRIMARY KEY, metric TEXT NOT NULL, "
            "n INTEGER NOT NULL) STRICT"
        )
        conn.execute(
            "INSERT INTO observations (id, metric, n) VALUES (1, 'followers', 120)"
        )
        conn.execute(
            "INSERT INTO observations (id, metric, n) VALUES (2, 'views', 450)"
        )
        conn.commit()
    os.chmod(path, 0o600)
    return path


def _make_exports(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    (path / "export.json").write_text('{"views": 10}\n', encoding="utf-8")
    sub = path / "d1-20261217T000000Z"
    sub.mkdir(mode=0o700)
    (sub / "view_daily.sql").write_text(
        "CREATE TABLE view_daily (n INTEGER);\n", encoding="utf-8"
    )
    os.chmod(path / "export.json", 0o600)
    os.chmod(sub / "view_daily.sql", 0o600)
    return path


def _make_dest(tmp_path: Path, name: str = "backups") -> Path:
    dest = tmp_path / name
    dest.mkdir(mode=0o700)
    os.chmod(dest, 0o700)
    return dest


def test_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")

    rc = main(
        ["--dest", str(dest), "--store", str(store), "--export-dir", str(exports)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry run: nothing is written" in out
    assert list(dest.iterdir()) == []


def test_backup_and_restore_drill_end_to_end(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=UTC)

    res = create_local_backup(dest, store_path=store, export_dir=exports, now=ts)
    assert res.bundle_dir == dest / "local-20261217T060000Z"
    assert res.store_tables == {"observations": 2, "schema_migrations": 1}
    assert res.export_files == 2
    assert res.encrypted_archive is None
    assert stat.S_IMODE(res.bundle_dir.stat().st_mode) == 0o700
    for f in (
        res.bundle_dir / "observations.sqlite3",
        res.bundle_dir / "manifest.json",
        res.bundle_dir / "SHA256SUMS",
        res.bundle_dir / "exports" / "export.json",
    ):
        assert stat.S_IMODE(f.stat().st_mode) == 0o600

    drill = run_restore_drill(res.bundle_dir, now=ts)
    assert drill.store_integrity == "ok"
    assert drill.store_tables == {"observations": 2, "schema_migrations": 1}
    assert drill.export_files == 2


def test_refuses_loose_dest_symlink_dest_and_git_repo(tmp_path: Path) -> None:
    store = _make_store(tmp_path / "store" / "observations.sqlite3")

    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)  # noqa: S103 - intentional loose-mode negative test
    with pytest.raises(RefusedError, match="group or others"):
        create_local_backup(loose, store_path=store, export_dir=None)

    real_dest = _make_dest(tmp_path, "real")
    link_dest = tmp_path / "link-dest"
    link_dest.symlink_to(real_dest)
    with pytest.raises(RefusedError, match="symbolic link"):
        create_local_backup(link_dest, store_path=store, export_dir=None)

    repo = _make_dest(tmp_path, "repo")
    git_bin = shutil.which("git") or "/usr/bin/git"
    subprocess.run(  # noqa: S603 - fixed argv in temp dir
        [git_bin, "init", "-q", str(repo)],
        check=True,
        capture_output=True,
    )
    os.chmod(repo, 0o700)
    with pytest.raises(RefusedError, match="git repository"):
        create_local_backup(repo, store_path=store, export_dir=None)


def test_refuses_symlink_and_fifo_in_export_dir(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    exports = _make_exports(tmp_path / "exports")
    (exports / "evil-link").symlink_to(tmp_path)
    with pytest.raises(RefusedError, match="symbolic link"):
        create_local_backup(dest, store_path=None, export_dir=exports)
    assert [p for p in dest.iterdir() if not p.name.startswith(".")] == []

    exports2 = _make_exports(tmp_path / "exports2")
    os.mkfifo(exports2 / "pipe")
    with pytest.raises(RefusedError, match="special file"):
        create_local_backup(dest, store_path=None, export_dir=exports2)


def test_restore_drill_fails_on_tamper_extra_or_missing_file(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    res = create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        now=datetime(2026, 12, 17, 6, 5, 0, tzinfo=UTC),
    )

    # Extra unlisted file fails closed.
    extra = res.bundle_dir / "stray.txt"
    extra.write_text("stray", encoding="utf-8")
    with pytest.raises(BackupError, match="inventory mismatch"):
        run_restore_drill(res.bundle_dir)
    extra.unlink()

    # Tampered export byte fails checksum check.
    target = res.bundle_dir / "exports" / "export.json"
    orig = target.read_bytes()
    target.write_bytes(orig + b" ")
    with pytest.raises(BackupError, match="checksum mismatch"):
        run_restore_drill(res.bundle_dir)
    target.write_bytes(orig)

    # Corrupted manifest row count fails table count check.
    manifest_p = res.bundle_dir / "manifest.json"
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    manifest["store_tables"]["observations"] = 999
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    manifest_p.write_bytes(manifest_bytes)

    sums_p = res.bundle_dir / "SHA256SUMS"
    new_lines = []
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    for line in sums_p.read_text(encoding="utf-8").splitlines():
        if line.endswith("  manifest.json"):
            new_lines.append(f"{manifest_digest}  manifest.json")
        else:
            new_lines.append(line)
    sums_p.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    with pytest.raises(BackupError, match="table counts do not match"):
        run_restore_drill(res.bundle_dir)


def test_encrypted_off_machine_archive_and_secret_key_refusal(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")

    # Refuse private key material in recipient file.
    bad_recip = tmp_path / "bad-recipients.txt"
    bad_recip.write_text("AGE-SECRET-KEY-1EXAMPLE\n", encoding="utf-8")
    os.chmod(bad_recip, 0o600)
    with pytest.raises(RefusedError, match="secret key"):
        create_local_backup(
            dest,
            store_path=store,
            export_dir=exports,
            encrypt_recipient_file=bad_recip,
            age_bin="/bin/true",
        )

    good_recip = tmp_path / "recipients.txt"
    good_recip.write_text(
        "# public key\n"
        "age1examplepublicrecipientkey0000000000000000000000000000000000\n",
        encoding="utf-8",
    )
    os.chmod(good_recip, 0o600)

    # Stub age copies input tar to output path with a synthetic header so we verify
    # the tar contents and normalized metadata without external age installed.
    fake_age = tmp_path / "fake-age"
    fake_age.write_text(
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "args = sys.argv[1:]\n"
        "out = args[args.index('-o') + 1]\n"
        "src = args[-1]\n"
        "shutil.copyfile(src, out)\n",
        encoding="utf-8",
    )
    os.chmod(fake_age, 0o700)

    res = create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        encrypt_recipient_file=good_recip,
        now=datetime(2026, 12, 17, 6, 10, 0, tzinfo=UTC),
        age_bin=str(fake_age),
    )
    assert res.encrypted_archive == dest / "local-20261217T061000Z.tar.age"
    assert res.encrypted_archive.is_file()
    assert stat.S_IMODE(res.encrypted_archive.stat().st_mode) == 0o600
    sha_file = dest / "local-20261217T061000Z.tar.age.sha256"
    assert sha_file.is_file()
    assert stat.S_IMODE(sha_file.stat().st_mode) == 0o600
    assert res.encrypted_archive.name in sha_file.read_text(encoding="utf-8")

    with tarfile.open(res.encrypted_archive, "r:gz") as tf:
        names = tf.getnames()
        assert "local-20261217T061000Z/observations.sqlite3" in names
        assert "local-20261217T061000Z/manifest.json" in names
        assert "local-20261217T061000Z/SHA256SUMS" in names
        for member in tf.getmembers():
            assert member.uid == 0 and member.gid == 0
            assert member.uname == "" and member.gname == ""


def test_retention_prunes_only_matching_bundles(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    unrelated = dest / "keep-me-forever"
    unrelated.mkdir(mode=0o700)

    for minute in (1, 2, 3):
        res = create_local_backup(
            dest,
            store_path=store,
            export_dir=None,
            keep=2,
            now=datetime(2026, 12, 17, 6, minute, 0, tzinfo=UTC),
        )
    assert res.pruned == ("local-20261217T060100Z",)
    assert not (dest / "local-20261217T060100Z").exists()
    assert (dest / "local-20261217T060200Z").is_dir()
    assert (dest / "local-20261217T060300Z").is_dir()
    assert unrelated.is_dir()


def test_lock_contention_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reach_around.ops.local_backup as lb

    monkeypatch.setattr(lb, "LOCK_WAIT_SECONDS", 0.2)
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    lock_path = dest / ".local-backup.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BackupError, match="holds the lock"):
            create_local_backup(dest, store_path=store, export_dir=None)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_cli_script_runs_isolated_and_verify_backup_passes(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")

    run_b = subprocess.run(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-I",
            str(SCRIPT),
            "--dest",
            str(dest),
            "--store",
            str(store),
            "--export-dir",
            str(exports),
            "--apply",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run_b.returncode == 0, run_b.stderr
    assert "done: bundle=local-" in run_b.stdout

    bundles = [p for p in dest.iterdir() if p.name.startswith("local-")]
    assert len(bundles) == 1

    run_d = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-I", str(SCRIPT), "--verify-backup", str(bundles[0])],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert run_d.returncode == 0, run_d.stderr
    assert "restore-drill: PASS" in run_d.stdout
    assert "sqlite=ok" in run_d.stdout
    assert str(tmp_path) not in run_d.stdout


def test_systemd_units_and_docs_present() -> None:
    svc = configparser.ConfigParser(interpolation=None)
    svc.read(UNIT_DIR / "reach-around-local-backup.service", encoding="utf-8")
    assert svc["Service"]["Type"] == "oneshot"
    assert svc["Service"]["UMask"] == "0077"
    assert svc["Service"]["NoNewPrivileges"] == "yes"
    assert "backup-local.py" in svc["Service"]["ExecStart"]
    assert "--apply" in svc["Service"]["ExecStart"]

    tmr = configparser.ConfigParser(interpolation=None)
    tmr.read(UNIT_DIR / "reach-around-local-backup.timer", encoding="utf-8")
    assert tmr["Timer"]["Persistent"] == "true"
    assert tmr["Timer"]["Unit"] == "reach-around-local-backup.service"
    assert tmr["Install"]["WantedBy"] == "timers.target"

    doc = (ROOT / "docs" / "backup-restore.md").read_text(encoding="utf-8")
    assert "Local observations store" in doc
    assert "scripts/backup-local.py" in doc
    assert "--verify-backup" in doc
    assert "AGE-SECRET-KEY-" in doc
    assert "\u2014" not in doc
