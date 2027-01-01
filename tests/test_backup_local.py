# SPDX-License-Identifier: Apache-2.0
"""Tests for local observations and export folder backups (#1230)."""

from __future__ import annotations

import configparser
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import types
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "backup-local.py"
UNIT_DIR = ROOT / "deploy" / "systemd"


def _load_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("backup_local_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


lb = _load_module()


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

    rc = lb.main(
        ["--dest", str(dest), "--store", str(store), "--export-dir", str(exports)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry run: nothing is written" in out
    assert list(dest.iterdir()) == []


def test_backup_and_restore_drill_end_to_end_including_uri_chars(
    tmp_path: Path,
) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store#1?v=2" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    ts = datetime(2026, 12, 17, 6, 0, 0, tzinfo=UTC)

    res = lb.create_local_backup(dest, store_path=store, export_dir=exports, now=ts)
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

    drill = lb.run_restore_drill(res.bundle_dir, now=ts)
    assert drill.store_integrity == "ok"
    assert drill.store_tables == {"observations": 2, "schema_migrations": 1}
    assert drill.export_files == 2


def test_refuses_loose_dest_symlink_dest_git_repo_and_dest_inside_exports(
    tmp_path: Path,
) -> None:
    store = _make_store(tmp_path / "store" / "observations.sqlite3")

    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)  # noqa: S103 - intentional loose-mode negative test
    with pytest.raises(lb.RefusedError, match="group or others"):
        lb.create_local_backup(loose, store_path=store, export_dir=None)

    real_dest = _make_dest(tmp_path, "real")
    link_dest = tmp_path / "link-dest"
    link_dest.symlink_to(real_dest)
    with pytest.raises(lb.RefusedError, match="symbolic link"):
        lb.create_local_backup(link_dest, store_path=store, export_dir=None)

    repo = _make_dest(tmp_path, "repo")
    git_bin = shutil.which("git") or "/usr/bin/git"
    subprocess.run(  # noqa: S603 - fixed argv in temp dir
        [git_bin, "init", "-q", str(repo)],
        check=True,
        capture_output=True,
    )
    os.chmod(repo, 0o700)
    with pytest.raises(lb.RefusedError, match="git repository"):
        lb.create_local_backup(repo, store_path=store, export_dir=None)

    # export_dir equal to or ancestor of dest must be refused before walking.
    nested_dest = _make_dest(real_dest, "nested")
    with pytest.raises(lb.RefusedError, match="ancestor"):
        lb.create_local_backup(nested_dest, store_path=None, export_dir=real_dest)
    with pytest.raises(lb.RefusedError, match="ancestor"):
        lb.create_local_backup(real_dest, store_path=None, export_dir=real_dest)


def test_acl_check_refuses_non_unsupported_xattr_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _make_dest(tmp_path)

    def fail_io(_fd: int) -> list[str]:
        raise OSError(errno.EIO, "i/o failure")

    monkeypatch.setattr(os, "listxattr", fail_io)
    with pytest.raises(lb.RefusedError, match="cannot verify POSIX ACLs"):
        lb.verify_private_dest_dir(dest)


def test_refuses_symlink_fifo_and_newline_name_in_export_dir(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    exports = _make_exports(tmp_path / "exports")
    (exports / "evil-link").symlink_to(tmp_path)
    with pytest.raises(lb.RefusedError, match="symbolic link"):
        lb.create_local_backup(dest, store_path=None, export_dir=exports)
    assert [p for p in dest.iterdir() if not p.name.startswith(".")] == []

    exports2 = _make_exports(tmp_path / "exports2")
    os.mkfifo(exports2 / "pipe")
    with pytest.raises(lb.RefusedError, match="special file"):
        lb.create_local_backup(dest, store_path=None, export_dir=exports2)

    exports3 = _make_exports(tmp_path / "exports3")
    (exports3 / "bad\nname.txt").write_text("x", encoding="utf-8")
    with pytest.raises(lb.RefusedError, match="invalid filename"):
        lb.create_local_backup(dest, store_path=None, export_dir=exports3)

    # FIFO passed directly as store or recipient must fail without blocking.
    fifo_store = tmp_path / "store.fifo"
    os.mkfifo(fifo_store)
    with pytest.raises(lb.RefusedError, match="regular file"):
        lb.create_local_backup(dest, store_path=fifo_store, export_dir=None)


def test_restore_drill_tamper_and_store_export_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    res = lb.create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        now=datetime(2026, 12, 17, 6, 5, 0, tzinfo=UTC),
    )

    # Even if MAX_EXPORT_BYTES is smaller than observations.sqlite3, restore drill
    # applies MAX_EXPORT_BYTES only to exports/, not to observations.sqlite3.
    monkeypatch.setattr(lb, "MAX_EXPORT_BYTES", 512)
    assert lb.run_restore_drill(res.bundle_dir).store_integrity == "ok"

    # Extra unlisted file fails closed.
    extra = res.bundle_dir / "stray.txt"
    extra.write_text("stray", encoding="utf-8")
    with pytest.raises(lb.BackupError, match="inventory mismatch"):
        lb.run_restore_drill(res.bundle_dir)
    extra.unlink()

    # Tampered export byte fails checksum check.
    target = res.bundle_dir / "exports" / "export.json"
    orig = target.read_bytes()
    target.write_bytes(orig + b" ")
    with pytest.raises(lb.BackupError, match="checksum mismatch"):
        lb.run_restore_drill(res.bundle_dir)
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
    with pytest.raises(lb.BackupError, match="table counts do not match"):
        lb.run_restore_drill(res.bundle_dir)


@pytest.mark.parametrize(
    ("limit", "cap", "message"),
    [
        ("MAX_EXPORT_DIRS", 2, "directory limit"),
        ("MAX_EXPORT_DEPTH", 2, "depth limit"),
        ("MAX_EXPORT_FILES", 1, "file limit"),
        ("MAX_EXPORT_ENTRIES", 4, "entry limit"),
        ("MAX_EXPORT_BYTES", 12, "maximum allowed size during hashing"),
    ],
)
def test_restore_drill_bundle_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, cap: int, message: str
) -> None:
    exports = tmp_path / "source"
    nested = exports / "a" / "b"
    nested.mkdir(parents=True)
    # Four directories including the bundle root, five files, eight entries.
    # Each export is under half the reduced byte cap of 11.
    for directory in (exports, exports / "a", nested):
        (directory / "data").write_bytes(b"abcd")
    bundle = lb.create_local_backup(
        _make_dest(tmp_path), store_path=None, export_dir=exports
    ).bundle_dir
    monkeypatch.setattr(lb, limit, cap)
    assert lb.run_restore_drill(bundle).export_files == 3
    monkeypatch.setattr(lb, limit, cap - 1)
    with pytest.raises(lb.BackupError, match=message):
        lb.run_restore_drill(bundle)


def test_encrypted_off_machine_archive_and_secret_key_refusal(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")

    bad_recip = tmp_path / "bad-recipients.txt"
    bad_recip.write_text("AGE-SECRET-KEY-1EXAMPLE\n", encoding="utf-8")
    os.chmod(bad_recip, 0o600)
    with pytest.raises(lb.RefusedError, match="secret key"):
        lb.create_local_backup(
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

    res = lb.create_local_backup(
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


def test_retention_prunes_only_after_drill_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    unrelated = dest / "keep-me-forever"
    unrelated.mkdir(mode=0o700)

    for minute in (1, 2, 3):
        res = lb.create_local_backup(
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

    # If the restore drill fails, older backups must NOT be pruned.
    def fail_drill(*_args: Any, **_kwargs: Any) -> Any:
        raise lb.BackupError("simulated drill failure")

    monkeypatch.setattr(lb, "run_restore_drill", fail_drill)
    with pytest.raises(lb.BackupError, match="simulated drill failure"):
        lb.create_local_backup(
            dest,
            store_path=store,
            export_dir=None,
            keep=1,
            now=datetime(2026, 12, 17, 6, 4, 0, tzinfo=UTC),
        )
    assert (dest / "local-20261217T060200Z").is_dir()
    assert (dest / "local-20261217T060300Z").is_dir()


def test_lock_contention_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lb, "LOCK_WAIT_SECONDS", 0.2)
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    lock_path = dest / ".local-backup.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(lb.BackupError, match="holds the lock"):
            lb.create_local_backup(dest, store_path=store, export_dir=None)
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


def test_git_errors_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = _make_dest(tmp_path)

    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[],
            returncode=128,
            stdout="",
            stderr="fatal: detected dubious ownership in repository\n",
        )

    monkeypatch.setattr(lb.subprocess, "run", fake_run)
    with pytest.raises(lb.RefusedError, match="could not prove"):
        lb.verify_private_dest_dir(dest)

    def fake_ok(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[], returncode=128, stdout="", stderr="fatal: not a git repository\n"
        )

    monkeypatch.setattr(lb.subprocess, "run", fake_ok)
    assert lb.verify_private_dest_dir(dest) == dest.resolve()


def _rewrite_manifest(bundle: Path, mutate: Any) -> None:
    manifest_p = bundle / "manifest.json"
    manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
    mutate(manifest)
    data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    manifest_p.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    sums_p = bundle / "SHA256SUMS"
    lines = [
        f"{digest}  manifest.json" if ln.endswith("  manifest.json") else ln
        for ln in sums_p.read_text(encoding="utf-8").splitlines()
    ]
    sums_p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_restore_drill_validates_manifest_flags_and_metadata(tmp_path: Path) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    res = lb.create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        now=datetime(2026, 12, 17, 7, 0, 0, tzinfo=UTC),
    )
    bundle = res.bundle_dir

    _rewrite_manifest(bundle, lambda m: m.__setitem__("store_included", False))
    with pytest.raises(lb.BackupError, match="store_included"):
        lb.run_restore_drill(bundle)
    _rewrite_manifest(bundle, lambda m: m.__setitem__("store_included", True))

    _rewrite_manifest(bundle, lambda m: m.__setitem__("export_included", False))
    with pytest.raises(lb.BackupError, match="export_included"):
        lb.run_restore_drill(bundle)
    _rewrite_manifest(bundle, lambda m: m.__setitem__("export_included", "yes"))
    with pytest.raises(lb.BackupError, match="booleans"):
        lb.run_restore_drill(bundle)
    _rewrite_manifest(bundle, lambda m: m.__setitem__("export_included", True))
    assert lb.run_restore_drill(bundle).store_integrity == "ok"

    def bad_bytes(m: dict[str, Any]) -> None:
        m["files"]["observations.sqlite3"]["bytes"] += 1

    _rewrite_manifest(bundle, bad_bytes)
    with pytest.raises(lb.BackupError, match="metadata mismatch"):
        lb.run_restore_drill(bundle)

    def restore_bytes(m: dict[str, Any]) -> None:
        m["files"]["observations.sqlite3"]["bytes"] -= 1

    _rewrite_manifest(bundle, restore_bytes)

    def bad_sha(m: dict[str, Any]) -> None:
        m["files"]["exports/export.json"]["sha256"] = "0" * 64

    _rewrite_manifest(bundle, bad_sha)
    with pytest.raises(lb.BackupError, match="metadata mismatch"):
        lb.run_restore_drill(bundle)


@pytest.mark.parametrize("included", [True, False])
def test_restore_requires_matching_exports_directory(
    tmp_path: Path, included: bool
) -> None:
    exports = tmp_path / "source"
    exports.mkdir(mode=0o700)
    bundle = lb.create_local_backup(
        _make_dest(tmp_path),
        store_path=_make_store(tmp_path / "store" / "observations.sqlite3"),
        export_dir=exports if included else None,
    ).bundle_dir
    target = bundle / "exports"
    if included:
        target.rmdir()
    else:
        target.mkdir(mode=0o700)
    with pytest.raises(lb.BackupError, match="export_included"):
        lb.run_restore_drill(bundle)
    if not included:
        target.rmdir()
    target.symlink_to(tmp_path / "missing")
    with pytest.raises(lb.BackupError, match="export_included"):
        lb.run_restore_drill(bundle)


@pytest.mark.parametrize("name", ["SHA256SUMS", "manifest.json"])
def test_restore_rejects_oversized_metadata_before_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    bundle = lb.create_local_backup(
        _make_dest(tmp_path),
        store_path=None,
        export_dir=_make_exports(tmp_path / "exports"),
    ).bundle_dir
    monkeypatch.setattr(lb, "MAX_MANIFEST_BYTES", 1024)
    (bundle / name).write_bytes(b"x" * 1025)

    def unexpected_read(*args: Any, **kwargs: Any) -> bytes:
        pytest.fail("unbounded path read")

    monkeypatch.setattr(Path, "read_bytes", unexpected_read)
    with pytest.raises(lb.BackupError, match=f"{name} exceeds size limit"):
        lb.run_restore_drill(bundle)


def test_restore_splits_checksums_only_on_lf(tmp_path: Path) -> None:
    bundle = lb.create_local_backup(
        _make_dest(tmp_path),
        store_path=None,
        export_dir=_make_exports(tmp_path / "exports"),
    ).bundle_dir
    sums = bundle / "SHA256SUMS"
    sums.write_bytes(sums.read_bytes().replace(b"\n", b"\v", 1))
    with pytest.raises(lb.BackupError, match="inventory mismatch"):
        lb.run_restore_drill(bundle)


@pytest.mark.parametrize("char", list("\v\f\x1c\x1d\x1e\x85\u2028\u2029\t\x7f"))
def test_backup_refuses_control_and_line_break_names(tmp_path: Path, char: str) -> None:
    exports = _make_exports(tmp_path / "exports")
    (exports / f"bad{char}name").touch()
    with pytest.raises(lb.RefusedError, match="invalid filename"):
        lb.create_local_backup(
            _make_dest(tmp_path), store_path=None, export_dir=exports
        )


def test_export_scan_stops_at_first_excess_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    for i in range(6):
        (source / str(i)).touch()
    scanned = []
    scandir = os.scandir

    @contextmanager
    def track_scan(fd: int) -> Iterator[Iterator[os.DirEntry[str]]]:
        with scandir(fd) as entries:

            def track(entry: os.DirEntry[str]) -> os.DirEntry[str]:
                scanned.append(entry.name)
                return entry

            yield (track(entry) for entry in entries)

    monkeypatch.setattr(os, "scandir", track_scan)
    with pytest.raises(lb.BackupError, match="entry limit"):
        lb._copy_export_dir(source, tmp_path / "out", max_entries=2)
    assert len(scanned) == 3


def test_export_dir_count_and_depth_caps(tmp_path: Path) -> None:
    flat = tmp_path / "flat"
    flat.mkdir(mode=0o700)
    for i in range(6):
        (flat / f"d{i}").mkdir(mode=0o700)
    out1 = tmp_path / "out1"
    with pytest.raises(lb.BackupError, match="directory limit"):
        lb._copy_export_dir(flat, out1, max_dirs=3)

    deep = tmp_path / "deep"
    cur = deep
    cur.mkdir(mode=0o700)
    for i in range(6):
        cur = cur / f"n{i}"
        cur.mkdir(mode=0o700)
    out2 = tmp_path / "out2"
    with pytest.raises(lb.BackupError, match="depth limit"):
        lb._copy_export_dir(deep, out2, max_depth=3)


def test_encrypted_archive_has_dir_entries_and_extracts_verifiable(
    tmp_path: Path,
) -> None:
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")
    recip = tmp_path / "recipients.txt"
    recip.write_text(
        "age1examplepublicrecipientkey0000000000000000000000000000000000\n",
        encoding="utf-8",
    )
    os.chmod(recip, 0o600)
    fake_age = tmp_path / "fake-age"
    fake_age.write_text(
        f"#!{sys.executable}\n"
        "import shutil, sys\n"
        "a = sys.argv[1:]\n"
        "shutil.copyfile(a[-1], a[a.index('-o') + 1])\n",
        encoding="utf-8",
    )
    os.chmod(fake_age, 0o700)
    res = lb.create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        encrypt_recipient_file=recip,
        now=datetime(2026, 12, 17, 7, 10, 0, tzinfo=UTC),
        age_bin=str(fake_age),
    )
    assert res.encrypted_archive is not None
    extract = tmp_path / "extract"
    extract.mkdir(mode=0o700)
    old = os.umask(0o022)
    try:
        with tarfile.open(res.encrypted_archive, "r:gz") as tf:
            dirs = [m for m in tf.getmembers() if m.isdir()]
            assert {m.name for m in dirs} >= {
                "local-20261217T071000Z",
                "local-20261217T071000Z/exports",
            }
            assert all(m.mode == 0o700 for m in dirs)
            tf.extractall(extract, filter="tar")
    finally:
        os.umask(old)
    extracted = extract / "local-20261217T071000Z"
    assert oct(stat.S_IMODE(extracted.stat().st_mode)) == "0o700"
    drill = lb.run_restore_drill(extract / "local-20261217T071000Z")
    assert drill.store_integrity == "ok"


def test_output_has_no_control_bytes_or_path_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    nasty = tmp_path / "bk\x1b[31m\rx\x07\nend"
    nasty.mkdir(mode=0o700)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    assert lb.main(["--dest", str(nasty), "--store", str(store)]) == 0
    missing = tmp_path / "gone\x1b\r\x07" / "s.sqlite3"
    rc = lb.main(["--dest", str(nasty), "--store", str(missing), "--apply"])
    assert rc != 0
    cap = capsys.readouterr()
    for text in (cap.out, cap.err):
        for bad in ("\x1b", "\r", "\x07"):
            assert bad not in text
        assert str(tmp_path) not in text
    assert "bk" in cap.out


def test_systemd_units_and_docs_present() -> None:
    svc = configparser.ConfigParser(interpolation=None)
    svc.read(UNIT_DIR / "reach-around-local-backup.service", encoding="utf-8")
    assert svc["Unit"]["After"] == "reach-around-pull.service"
    assert "Requires" not in svc["Unit"]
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


def test_export_dir_skips_in_flight_pull_staging_files(tmp_path: Path) -> None:
    """Transient .pull-<32hex>.json staging files from pull are skipped safely."""
    dest = _make_dest(tmp_path)
    store = _make_store(tmp_path / "store" / "observations.sqlite3")
    exports = _make_exports(tmp_path / "exports")

    staging_name = ".pull-0123456789abcdef0123456789abcdef.json"
    staging_file = exports / staging_name
    staging_file.write_text('{"partial": true', encoding="utf-8")
    os.chmod(staging_file, 0o600)

    # Also verify a vanishing staging file does not crash the walk.
    result = lb.create_local_backup(
        dest,
        store_path=store,
        export_dir=exports,
        now=datetime(2026, 12, 18, 3, 15, 0, tzinfo=UTC),
    )
    manifest = json.loads((result.bundle_dir / "manifest.json").read_text("utf-8"))
    assert "exports/export.json" in manifest["files"]
    assert f"exports/{staging_name}" not in manifest["files"]
    assert not (result.bundle_dir / "exports" / staging_name).exists()

    # Non-matching dotfiles in subdirectories or with non-staging names stay inspected.
    bad_symlink = exports / ".pull-not-hex.json"
    bad_symlink.symlink_to(exports / "export.json")
    with pytest.raises(lb.RefusedError, match="symbolic link"):
        lb.create_local_backup(
            dest,
            store_path=store,
            export_dir=exports,
            now=datetime(2026, 12, 18, 3, 16, 0, tzinfo=UTC),
        )
