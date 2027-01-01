#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hardened local backup and restore-drill CLI for Reach Around (#1230).

Backs up the local SQLite observations store (via the SQLite online backup API)
and the local D1 export folder into a private owner-only destination directory
outside every Git work tree. Optionally creates an age-encrypted archive ready
for off-machine copy, verifies bundles with a built-in offline restore drill
before pruning, and prunes old local backups only after verification passes.

Exit codes:
  0  success or dry run
  1  backup, encryption, or verification failure
  2  usage or option error
  3  refused unsafe directory, file, symlink, ACL, or Git work tree
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_EXPORT_FILES = 2_000
MAX_EXPORT_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_EXPORT_DIRS = 500
MAX_EXPORT_DEPTH = 16
MAX_EXPORT_ENTRIES = 5_000
MAX_MANIFEST_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_RECIPIENT_BYTES = 64 * 1024  # 64 KiB
MAX_KEEP = 365
GIT_TIMEOUT_SECONDS = 15
AGE_TIMEOUT_SECONDS = 120
LOCK_WAIT_SECONDS = 10.0

BUNDLE_NAME_RE = re.compile(r"^local-\d{8}T\d{6}Z$")
# Matches atomic staging files written by scripts/pull-analytics-export.py.
PULL_STAGING_RE = re.compile(r"^\.pull-[0-9a-f]{32}\.json$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_./-]")
SQLITE_HEADER = b"SQLite format 3\x00"
ACL_XATTRS = frozenset({"system.posix_acl_access", "system.posix_acl_default"})
UNSUPPORTED_XATTR_ERRNOS = frozenset(
    err
    for err in (
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "ENOSYS", None),
    )
    if err is not None
)


class BackupError(Exception):
    """Operational backup or restore-drill failure (exit 1)."""


class RefusedError(Exception):
    """Safety/confinement refusal (exit 3)."""


@dataclasses.dataclass(frozen=True)
class BackupResult:
    bundle_dir: Path
    stamp: str
    store_tables: dict[str, int]
    export_files: int
    encrypted_archive: Path | None
    pruned: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class DrillResult:
    bundle_label: str
    verified_at_utc: str
    store_integrity: str
    store_tables: dict[str, int]
    export_files: int
    elapsed_seconds: float


def _sanitize_label(text: str) -> str:
    cleaned = SAFE_NAME_RE.sub("?", text)
    if len(cleaned) > 80:
        return cleaned[:80] + "..."
    return cleaned


def _os_reason(exc: BaseException) -> str:
    """Path-free, control-byte-free reason text for an OS or SQLite error."""
    reason = getattr(exc, "strerror", None)
    if not isinstance(reason, str) or not reason:
        reason = type(exc).__name__
    return re.sub(r"[^A-Za-z0-9 _-]", "?", reason)[:80]


def _scrubbed_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LC_ALL": "C",
    }


def _sqlite_ro_uri(path: Path, *, immutable: bool = False) -> str:
    encoded = urllib.parse.quote(path.resolve().as_posix(), safe="/")
    suffix = "&immutable=1" if immutable else ""
    return f"file:{encoded}?mode=ro{suffix}"


def _open_flags_ro_nonblock() -> int:
    return (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


def _check_no_acl(fd: int, label: str) -> None:
    listxattr = getattr(os, "listxattr", None)
    if listxattr is None:
        return
    try:
        attrs = set(listxattr(fd))
    except OSError as exc:
        if exc.errno in UNSUPPORTED_XATTR_ERRNOS:
            return
        raise RefusedError(
            f"cannot verify POSIX ACLs on {label}: {_os_reason(exc)}"
        ) from None
    if attrs & ACL_XATTRS:
        raise RefusedError(
            f"{label} has a POSIX ACL; remove it with setfacl -b -k before backing up"
        )


def _check_not_in_git(dest: Path) -> None:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RefusedError("git is required to prove DEST_DIR is outside a repository")
    for flag in ("--is-inside-work-tree", "--is-inside-git-dir"):
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, resolved binary
                [git_bin, "-C", str(dest), "rev-parse", flag],
                env=_scrubbed_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RefusedError(
                f"could not verify git boundary for DEST_DIR: {type(exc).__name__}"
            ) from None
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").lower()
        if proc.returncode == 0 and out == "true":
            raise RefusedError(
                "DEST_DIR is inside a git repository; backups must never be committed"
            )
        if proc.returncode == 0 and out == "false":
            continue
        if proc.returncode == 128 and "not a git repository" in err:
            continue
        raise RefusedError("could not prove DEST_DIR is outside a git repository")


def verify_private_dest_dir(dest: Path) -> Path:
    """Validate destination directory: real, euid-owned, 0700, no ACL, outside Git."""
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        raise RefusedError("DEST_DIR does not exist") from None
    except OSError as exc:
        raise RefusedError(f"cannot inspect DEST_DIR: {_os_reason(exc)}") from None
    if stat.S_ISLNK(st.st_mode):
        raise RefusedError("DEST_DIR must not be a symbolic link")
    if not stat.S_ISDIR(st.st_mode):
        raise RefusedError("DEST_DIR is not a directory")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(dest, flags)
    except OSError as exc:
        raise RefusedError(f"cannot open DEST_DIR safely: {_os_reason(exc)}") from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISDIR(fst.st_mode):
            raise RefusedError("DEST_DIR is not a directory")
        if fst.st_uid != os.geteuid():
            raise RefusedError("DEST_DIR is not owned by the current user")
        if stat.S_IMODE(fst.st_mode) & 0o077:
            raise RefusedError(
                "DEST_DIR must not be accessible to group or others (run: chmod 700)"
            )
        _check_no_acl(fd, "DEST_DIR")
    finally:
        os.close(fd)

    resolved = dest.resolve()
    _check_not_in_git(resolved)
    return resolved


def _verify_parent_chain(path: Path, label: str) -> None:
    me = os.geteuid()
    parent = Path(os.path.abspath(path)).parent
    for directory in reversed([parent, *parent.parents]):
        try:
            info = os.lstat(directory)
        except OSError as exc:
            raise RefusedError(
                f"cannot inspect {label} parent: {_os_reason(exc)}"
            ) from None
        if stat.S_ISLNK(info.st_mode):
            raise RefusedError(f"{label} parent path contains a symbolic link")
        if not stat.S_ISDIR(info.st_mode):
            raise RefusedError(f"{label} parent path is not a directory")
        is_parent = directory == parent
        if info.st_uid != me and (is_parent or info.st_uid != 0):
            raise RefusedError(f"{label} directory belongs to another user")
        if (info.st_mode & 0o022) and (is_parent or not (info.st_mode & stat.S_ISVTX)):
            raise RefusedError(f"{label} directory is writable by group or others")


def _read_regular_bounded(path: Path, label: str, max_bytes: int) -> bytes:
    _verify_parent_chain(path, label)
    try:
        fd = os.open(path, _open_flags_ro_nonblock())
    except FileNotFoundError:
        raise BackupError(f"{label} does not exist") from None
    except OSError as exc:
        raise RefusedError(f"cannot open {label} safely: {_os_reason(exc)}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RefusedError(f"{label} must be a regular file")
        if st.st_uid != os.geteuid():
            raise RefusedError(f"{label} is not owned by the current user")
        if st.st_nlink != 1:
            raise RefusedError(f"{label} has multiple hard links")
        if st.st_size > max_bytes:
            raise BackupError(f"{label} exceeds size limit")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise BackupError(f"{label} exceeds size limit")
        return data
    finally:
        os.close(fd)


def _sha256_file(path: Path, *, max_bytes: int | None = None) -> tuple[str, int]:
    try:
        fd = os.open(path, _open_flags_ro_nonblock())
    except OSError as exc:
        raise RefusedError(
            f"cannot open file safely for hashing: {_os_reason(exc)}"
        ) from None
    digest = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise RefusedError("non-regular file refused during hashing")
        if max_bytes is not None and st.st_size > max_bytes:
            raise BackupError("file exceeded maximum allowed size during hashing")
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise BackupError("file exceeded maximum allowed size during hashing")
            digest.update(chunk)
    return digest.hexdigest(), total


def _snapshot_sqlite(store_path: Path, dst_path: Path) -> dict[str, int]:
    """Take a consistent online backup of a SQLite store and verify integrity."""
    _verify_parent_chain(store_path, "store database")
    try:
        pfd = os.open(store_path, _open_flags_ro_nonblock())
    except FileNotFoundError:
        raise BackupError("store database does not exist") from None
    except OSError as exc:
        raise RefusedError(
            f"cannot open store database safely: {_os_reason(exc)}"
        ) from None
    with os.fdopen(pfd, "rb") as probe:
        st = os.fstat(probe.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise RefusedError("store database must be a regular file")
        if st.st_uid != os.geteuid():
            raise RefusedError("store database is not owned by the current user")
        if st.st_nlink != 1:
            raise RefusedError("store database has multiple hard links")
        header = probe.read(len(SQLITE_HEADER))
    if header != SQLITE_HEADER:
        raise BackupError("store file does not have a valid SQLite header")

    fd = os.open(
        dst_path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    os.close(fd)

    try:
        src_uri = _sqlite_ro_uri(store_path, immutable=False)
        with (
            closing(sqlite3.connect(src_uri, uri=True, timeout=10.0)) as src_conn,
            closing(sqlite3.connect(str(dst_path), timeout=10.0)) as dst_conn,
        ):
            src_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=DELETE")
            dst_conn.commit()
    except sqlite3.Error as exc:
        raise BackupError(
            f"SQLite online backup failed: {type(exc).__name__}"
        ) from None

    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{dst_path}{suffix}").unlink(missing_ok=True)
    os.chmod(dst_path, 0o600)
    return _verify_sqlite_file(dst_path)


def _verify_sqlite_file(db_path: Path) -> dict[str, int]:
    """Run PRAGMA integrity_check and return sorted table row counts."""
    try:
        uri = _sqlite_ro_uri(db_path, immutable=True)
        with closing(sqlite3.connect(uri, uri=True, timeout=10.0)) as conn:
            check = conn.execute("PRAGMA integrity_check").fetchall()
            if check != [("ok",)]:
                raise BackupError("SQLite integrity_check did not return ok")
            rows = conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
            counts: dict[str, int] = {}
            for (name,) in rows:
                if not isinstance(name, str) or not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*", name
                ):
                    raise BackupError("unexpected table name in SQLite store")
                quoted = '"' + name.replace('"', '""') + '"'
                n = conn.execute(
                    f"SELECT COUNT(*) FROM {quoted}"  # noqa: S608 - validated sqlite_master identifier
                ).fetchone()
                counts[name] = int(n[0]) if n else 0
            return counts
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite verification failed: {type(exc).__name__}") from None


def _copy_export_dir(
    src_dir: Path,
    dst_dir: Path,
    *,
    max_files: int = MAX_EXPORT_FILES,
    max_bytes: int = MAX_EXPORT_BYTES,
    max_dirs: int = MAX_EXPORT_DIRS,
    max_depth: int = MAX_EXPORT_DEPTH,
    max_entries: int = MAX_EXPORT_ENTRIES,
) -> dict[str, dict[str, Any]]:
    """Copy a local export folder safely without following symlinks or special files."""
    _verify_parent_chain(src_dir, "export directory")
    dir_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        root_fd = os.open(src_dir, dir_flags)
    except FileNotFoundError:
        raise BackupError("export directory does not exist") from None
    except OSError as exc:
        raise RefusedError(
            f"cannot open export directory safely: {_os_reason(exc)}"
        ) from None

    files_meta: dict[str, dict[str, Any]] = {}
    budget = [max_bytes]
    count = [0]
    dir_count = [0]
    entry_count = [0]
    child_flags = _open_flags_ro_nonblock()

    def _walk(cur_fd: int, rel_prefix: str, cur_dst: Path, depth: int) -> None:
        dir_count[0] += 1
        if dir_count[0] > max_dirs:
            raise BackupError(
                f"export directory exceeds maximum directory limit ({max_dirs})"
            )
        if depth > max_depth:
            raise BackupError(
                f"export directory exceeds maximum depth limit ({max_depth})"
            )
        st = os.fstat(cur_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise RefusedError("export path component is not a directory")
        if st.st_uid != os.geteuid():
            raise RefusedError(
                "export directory contains entries owned by another user"
            )
        os.makedirs(cur_dst, mode=0o700, exist_ok=True)
        os.chmod(cur_dst, 0o700)

        names = []
        with os.scandir(cur_fd) as entries:
            for entry in entries:
                entry_count[0] += 1
                if entry_count[0] > max_entries:
                    raise BackupError(
                        f"export directory exceeds maximum entry limit ({max_entries})"
                    )
                names.append(entry.name)
        for name in sorted(names):
            if name in {".", ".."} or any(
                ord(c) < 0x20 or c in "/\x7f\x85\u2028\u2029" for c in name
            ):
                raise RefusedError(
                    f"invalid filename in export directory: {_sanitize_label(name)}"
                )
            if depth == 0 and PULL_STAGING_RE.fullmatch(name):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            try:
                child_fd = os.open(name, child_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RefusedError(
                        "symbolic link refused in export directory: "
                        f"{_sanitize_label(rel)}"
                    ) from None
                raise RefusedError(
                    f"cannot open export entry safely: {_sanitize_label(rel)}"
                ) from None

            fst = os.fstat(child_fd)
            if fst.st_uid != os.geteuid():
                os.close(child_fd)
                raise RefusedError(
                    f"export entry owned by another user: {_sanitize_label(rel)}"
                )
            if stat.S_ISDIR(fst.st_mode):
                try:
                    _walk(child_fd, rel, cur_dst / name, depth + 1)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(fst.st_mode):
                count[0] += 1
                if count[0] > max_files:
                    os.close(child_fd)
                    raise BackupError(
                        f"export directory exceeds maximum file limit ({max_files})"
                    )
                digest = hashlib.sha256()
                file_bytes = 0
                out_path = cur_dst / name
                out_fd = os.open(
                    out_path,
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_NOFOLLOW
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
                with (
                    os.fdopen(child_fd, "rb") as src_fh,
                    os.fdopen(out_fd, "wb") as dst_fh,
                ):
                    while True:
                        chunk = src_fh.read(65536)
                        if not chunk:
                            break
                        file_bytes += len(chunk)
                        budget[0] -= len(chunk)
                        if budget[0] < 0:
                            raise BackupError(
                                "export directory exceeds maximum byte budget "
                                f"({max_bytes})"
                            )
                        digest.update(chunk)
                        dst_fh.write(chunk)
                os.chmod(out_path, 0o600)
                files_meta[f"exports/{rel}"] = {
                    "sha256": digest.hexdigest(),
                    "bytes": file_bytes,
                }
            else:
                os.close(child_fd)
                raise RefusedError(
                    f"special file refused in export directory: {_sanitize_label(rel)}"
                )

    try:
        _walk(root_fd, "", dst_dir, 0)
    finally:
        os.close(root_fd)

    return files_meta


def _validate_recipient_file(path: Path) -> Path:
    data = _read_regular_bounded(path, "age recipient file", MAX_RECIPIENT_BYTES)
    if not data:
        raise BackupError("age recipient file is empty")
    text = data.decode("utf-8")
    if "AGE-SECRET-KEY-" in text:
        raise RefusedError(
            "recipient file contains an age secret key; supply public recipients only"
        )
    recipients = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not recipients:
        raise BackupError("age recipient file contains no recipient lines")
    if not any(r.startswith(("age1", "ssh-ed25519 ", "ssh-rsa ")) for r in recipients):
        raise BackupError("age recipient file contains no recognized public recipient")
    return path.resolve()


def _encrypt_bundle_age(
    bundle_dir: Path,
    dest_dir: Path,
    stamp: str,
    recipient_file: Path,
    *,
    age_bin: str | None = None,
) -> Path:
    resolved_age = age_bin or shutil.which("age")
    if resolved_age is None:
        raise BackupError(
            "age binary not found on PATH; cannot create encrypted off-machine copy"
        )
    validated_recipient = _validate_recipient_file(recipient_file)

    final_archive = dest_dir / f"local-{stamp}.tar.age"
    final_sha = dest_dir / f"local-{stamp}.tar.age.sha256"
    tmp_tar = dest_dir / f".local-{stamp}.{uuid.uuid4().hex}.tar.gz"
    tmp_age = dest_dir / f".local-{stamp}.{uuid.uuid4().hex}.tar.age"
    tmp_sha = dest_dir / f".local-{stamp}.{uuid.uuid4().hex}.sha256"

    try:
        tar_fd = os.open(
            tmp_tar,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        os.close(tar_fd)

        def _normalize_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            ti.mode = 0o700 if ti.isdir() else 0o600
            return ti

        with tarfile.open(tmp_tar, mode="w:gz", dereference=False) as tf:
            root_info = os.lstat(bundle_dir)
            if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
                raise RefusedError("bundle must be a real directory while archiving")
            tf.add(
                bundle_dir,
                arcname=f"local-{stamp}",
                recursive=False,
                filter=_normalize_tarinfo,
            )
            for item in sorted(bundle_dir.rglob("*")):
                ist = os.lstat(item)
                if stat.S_ISLNK(ist.st_mode):
                    raise RefusedError("symbolic link encountered while archiving")
                if stat.S_ISREG(ist.st_mode) or stat.S_ISDIR(ist.st_mode):
                    arcname = f"local-{stamp}/{item.relative_to(bundle_dir).as_posix()}"
                    tf.add(
                        item,
                        arcname=arcname,
                        recursive=False,
                        filter=_normalize_tarinfo,
                    )
        os.chmod(tmp_tar, 0o600)

        proc = subprocess.run(  # noqa: S603 - fixed argv, resolved binary
            [
                resolved_age,
                "-R",
                str(validated_recipient),
                "-o",
                str(tmp_age),
                "--",
                str(tmp_tar),
            ],
            env=_scrubbed_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=AGE_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise BackupError(f"age encryption failed (exit {proc.returncode})")
        os.chmod(tmp_age, 0o600)

        digest, _ = _sha256_file(tmp_age)
        sha_fd = os.open(
            tmp_sha,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        with os.fdopen(sha_fd, "w", encoding="utf-8") as fh:
            fh.write(f"{digest}  {final_archive.name}\n")
        os.chmod(tmp_sha, 0o600)

        os.replace(tmp_age, final_archive)
        os.replace(tmp_sha, final_sha)
        return final_archive
    finally:
        for leftover in (tmp_tar, tmp_age, tmp_sha):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def _dest_lock(dest_dir: Path) -> Iterator[None]:
    lock_path = dest_dir / ".local-backup.lock"
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise RefusedError(
            f"cannot open backup lock file safely: {_os_reason(exc)}"
        ) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise RefusedError("backup lock file is not a trusted regular file")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BackupError(
                        "another local backup run holds the lock"
                    ) from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _prune_old_backups(dest_dir: Path, keep: int) -> tuple[str, ...]:
    bundles = sorted(
        (
            p
            for p in dest_dir.iterdir()
            if BUNDLE_NAME_RE.fullmatch(p.name) and not p.is_symlink() and p.is_dir()
        ),
        key=lambda p: p.name,
        reverse=True,
    )
    pruned: list[str] = []
    for old_dir in bundles[keep:]:
        shutil.rmtree(old_dir)
        pruned.append(old_dir.name)
        for suffix in (".tar.age", ".tar.age.sha256"):
            arch = dest_dir / f"{old_dir.name}{suffix}"
            if arch.exists() and not arch.is_symlink() and arch.is_file():
                arch.unlink()
                pruned.append(arch.name)
    return tuple(pruned)


def create_local_backup(
    dest_dir: Path,
    *,
    store_path: Path | None,
    export_dir: Path | None,
    encrypt_recipient_file: Path | None = None,
    keep: int | None = None,
    now: datetime | None = None,
    age_bin: str | None = None,
) -> BackupResult:
    """Execute a verified local backup into dest_dir."""
    if store_path is None and export_dir is None:
        raise ValueError("at least one of store_path or export_dir must be provided")
    if keep is not None and not (1 <= keep <= MAX_KEEP):
        raise ValueError(f"keep must be between 1 and {MAX_KEEP}")

    safe_dest = verify_private_dest_dir(dest_dir)
    if export_dir is not None:
        exp_resolved = export_dir.resolve()
        if safe_dest == exp_resolved or exp_resolved in safe_dest.parents:
            raise RefusedError(
                "export_dir must not be equal to or an ancestor of DEST_DIR"
            )
    if encrypt_recipient_file is not None:
        _validate_recipient_file(encrypt_recipient_file)
        if age_bin is None and shutil.which("age") is None:
            raise BackupError("age binary not found on PATH; cannot encrypt backup")

    ts = (now or datetime.now(UTC)).astimezone(UTC)
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")

    with _dest_lock(safe_dest):
        final_dir = safe_dest / f"local-{stamp}"
        if os.path.lexists(final_dir):
            raise BackupError(f"backup folder already exists: {final_dir.name}")
        staging = safe_dest / f".local-{stamp}.tmp-{uuid.uuid4().hex}"
        os.mkdir(staging, 0o700)
        os.chmod(staging, 0o700)
        try:
            files_meta: dict[str, dict[str, Any]] = {}
            store_tables: dict[str, int] = {}

            if store_path is not None:
                db_dst = staging / "observations.sqlite3"
                store_tables = _snapshot_sqlite(store_path, db_dst)
                digest, size = _sha256_file(db_dst)
                files_meta["observations.sqlite3"] = {"sha256": digest, "bytes": size}

            export_files_meta: dict[str, dict[str, Any]] = {}
            if export_dir is not None:
                export_files_meta = _copy_export_dir(export_dir, staging / "exports")
                files_meta.update(export_files_meta)

            manifest: dict[str, Any] = {
                "schema_version": 1,
                "created_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "bundle": final_dir.name,
                "store_included": store_path is not None,
                "export_included": export_dir is not None,
                "store_tables": store_tables,
                "files": dict(sorted(files_meta.items())),
            }
            manifest_bytes = (
                json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            manifest_path = staging / "manifest.json"
            mfd = os.open(
                manifest_path,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            with os.fdopen(mfd, "wb") as fh:
                fh.write(manifest_bytes)
            os.chmod(manifest_path, 0o600)

            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            checksum_lines = [
                f"{meta['sha256']}  {rel}" for rel, meta in sorted(files_meta.items())
            ]
            checksum_lines.append(f"{manifest_sha}  manifest.json")
            sums_path = staging / "SHA256SUMS"
            sfd = os.open(
                sums_path,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            with os.fdopen(sfd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(checksum_lines) + "\n")
            os.chmod(sums_path, 0o600)

            os.replace(staging, final_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

        # Prove the new bundle restores cleanly BEFORE encrypting or pruning older ones.
        run_restore_drill(final_dir, now=ts)

        encrypted: Path | None = None
        if encrypt_recipient_file is not None:
            encrypted = _encrypt_bundle_age(
                final_dir,
                safe_dest,
                stamp,
                encrypt_recipient_file,
                age_bin=age_bin,
            )

        pruned: tuple[str, ...] = ()
        if keep is not None:
            pruned = _prune_old_backups(safe_dest, keep)

        return BackupResult(
            bundle_dir=final_dir,
            stamp=stamp,
            store_tables=store_tables,
            export_files=len(export_files_meta),
            encrypted_archive=encrypted,
            pruned=pruned,
        )


def _bundle_inventory(bundle_dir: Path) -> set[str]:
    """Count the root and all files, including SHA256SUMS, against scan limits."""
    files: set[str] = set()
    directories = 1
    entries_seen = files_seen = 0
    flags = _open_flags_ro_nonblock() | os.O_DIRECTORY

    def walk(fd: int, prefix: str, depth: int) -> None:
        nonlocal directories, entries_seen, files_seen
        with os.scandir(fd) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > MAX_EXPORT_ENTRIES + 4:
                    raise BackupError("backup bundle exceeds entry limit")
                mode = entry.stat(follow_symlinks=False).st_mode
                rel = prefix + entry.name
                if stat.S_ISDIR(mode):
                    if depth + 1 > MAX_EXPORT_DEPTH + 1:
                        raise BackupError("backup bundle exceeds depth limit")
                    directories += 1
                    if directories > MAX_EXPORT_DIRS + 2:
                        raise BackupError("backup bundle exceeds directory limit")
                    child = os.open(entry.name, flags, dir_fd=fd)
                    try:
                        walk(child, rel + "/", depth + 1)
                    finally:
                        os.close(child)
                elif stat.S_ISREG(mode):
                    files_seen += 1
                    if files_seen > MAX_EXPORT_FILES + 4:
                        raise BackupError("backup bundle exceeds file limit")
                    if rel != "SHA256SUMS":
                        files.add(rel)
                elif stat.S_ISLNK(mode):
                    raise RefusedError("symbolic link refused inside backup bundle")
                else:
                    raise RefusedError("special file refused inside backup bundle")

    try:
        root = os.open(bundle_dir, flags)
        try:
            walk(root, "", 0)
        finally:
            os.close(root)
    except OSError as exc:
        raise RefusedError(
            f"cannot scan backup bundle safely: {_os_reason(exc)}"
        ) from None
    return files


def _verify_bundle_hashes(
    bundle_dir: Path, expected_sums: dict[str, str]
) -> dict[str, tuple[str, int]]:
    actual_meta: dict[str, tuple[str, int]] = {}
    remaining = MAX_EXPORT_BYTES
    for rel, expected_hex in sorted(expected_sums.items()):
        if rel == "manifest.json":
            continue
        cap = remaining if rel.startswith("exports/") else None
        actual_hex, actual_size = _sha256_file(bundle_dir / rel, max_bytes=cap)
        if cap is not None:
            remaining -= actual_size
        if actual_hex != expected_hex:
            raise BackupError(f"checksum mismatch for {_sanitize_label(rel)}")
        actual_meta[rel] = (actual_hex, actual_size)
    return actual_meta


def run_restore_drill(bundle_dir: Path, *, now: datetime | None = None) -> DrillResult:
    """Offline restore drill: verify SHA256SUMS, manifest, and SQLite integrity."""
    started = time.monotonic()
    _verify_parent_chain(bundle_dir, "backup bundle")
    try:
        st = os.lstat(bundle_dir)
    except FileNotFoundError:
        raise BackupError("backup bundle directory does not exist") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RefusedError(
            "backup bundle must be a real directory, not a symbolic link"
        )
    if st.st_uid != os.geteuid():
        raise RefusedError("backup bundle is not owned by the current user")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise RefusedError("backup bundle permissions are too loose (expected 0700)")

    sums_path = bundle_dir / "SHA256SUMS"
    manifest_path = bundle_dir / "manifest.json"
    sums_raw = _read_regular_bounded(sums_path, "SHA256SUMS", MAX_MANIFEST_BYTES)
    expected_sums: dict[str, str] = {}
    for line in sums_raw.decode("utf-8").split("\n"):
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise BackupError("malformed line in SHA256SUMS")
        rel = parts[1]
        if rel.startswith("/") or ".." in Path(rel).parts or rel in expected_sums:
            raise BackupError(
                f"unsafe or duplicate entry in SHA256SUMS: {_sanitize_label(rel)}"
            )
        expected_sums[rel] = parts[0]

    if "manifest.json" not in expected_sums:
        raise BackupError("SHA256SUMS does not cover manifest.json")

    manifest_raw = _read_regular_bounded(
        manifest_path, "manifest.json", MAX_MANIFEST_BYTES
    )
    if hashlib.sha256(manifest_raw).hexdigest() != expected_sums["manifest.json"]:
        raise BackupError("checksum mismatch for manifest.json")
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except ValueError:
        raise BackupError("manifest.json is not valid JSON") from None
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise BackupError("manifest.json has an unsupported schema_version")

    store_flag = manifest.get("store_included")
    export_flag = manifest.get("export_included")
    if not isinstance(store_flag, bool) or not isinstance(export_flag, bool):
        raise BackupError("manifest.json store/export flags must be booleans")
    exports = bundle_dir / "exports"
    if export_flag:
        if exports.is_symlink() or not exports.is_dir():
            raise BackupError(
                "manifest.json export_included requires a real exports directory"
            )
    elif os.path.lexists(exports):
        raise BackupError("manifest.json export_included disagrees with bundle")

    actual_files = _bundle_inventory(bundle_dir)
    if actual_files != set(expected_sums):
        missing = sorted(set(expected_sums) - actual_files)
        extra = sorted(actual_files - set(expected_sums))
        raise BackupError(
            f"bundle inventory mismatch (missing={len(missing)}, extra={len(extra)})"
        )

    actual_meta = _verify_bundle_hashes(bundle_dir, expected_sums)

    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, dict):
        raise BackupError("manifest.json missing files map")
    if set(manifest_files) != (set(expected_sums) - {"manifest.json"}):
        raise BackupError("manifest.json file list disagrees with SHA256SUMS")

    for rel, meta in manifest_files.items():
        actual = actual_meta.get(rel)
        if (
            actual is None
            or not isinstance(meta, dict)
            or meta.get("sha256") != actual[0]
            or type(meta.get("bytes")) is not int
            or meta.get("bytes") != actual[1]
        ):
            raise BackupError(
                f"manifest.json metadata mismatch for {_sanitize_label(str(rel))}"
            )

    if store_flag != ("observations.sqlite3" in actual_files):
        raise BackupError("manifest.json store_included disagrees with bundle")
    store_integrity = "not_included"
    restored_tables: dict[str, int] = {}
    if manifest.get("store_included") is True:
        db_src = bundle_dir / "observations.sqlite3"
        if not db_src.is_file():
            raise BackupError(
                "manifest expects observations.sqlite3, but file is missing"
            )
        drill_tmp = Path(tempfile.mkdtemp(prefix="ra-restore-drill-"))
        os.chmod(drill_tmp, 0o700)
        try:
            restored = drill_tmp / "restored.sqlite3"
            in_fd = os.open(db_src, _open_flags_ro_nonblock())
            out_fd = os.open(
                restored,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            with os.fdopen(in_fd, "rb") as src_fh, os.fdopen(out_fd, "wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            os.chmod(restored, 0o600)
            restored_tables = _verify_sqlite_file(restored)
            expected_tables = manifest.get("store_tables")
            if (
                not isinstance(expected_tables, dict)
                or restored_tables != expected_tables
            ):
                raise BackupError(
                    "restored SQLite table counts do not match manifest.json"
                )
            store_integrity = "ok"
        finally:
            shutil.rmtree(drill_tmp, ignore_errors=True)

    export_count = sum(1 for k in manifest_files if k.startswith("exports/"))
    verified_at = (
        (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    return DrillResult(
        bundle_label=_sanitize_label(bundle_dir.name),
        verified_at_utc=verified_at,
        store_integrity=store_integrity,
        store_tables=restored_tables,
        export_files=export_count,
        elapsed_seconds=round(time.monotonic() - started, 3),
    )


def _positive_int(text: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", text):
        raise argparse.ArgumentTypeError("must be a positive whole number")
    val = int(text)
    if val > MAX_KEEP:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_KEEP}")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup-local.py",
        description=(
            "Back up the local observations store and export folder to a private "
            "folder outside Git, or run an offline restore drill."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--dest",
        type=Path,
        help="private destination directory (mode 0700, no ACL, outside Git)",
    )
    parser.add_argument(
        "--store",
        type=Path,
        help="path to the local SQLite observations store",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        help="path to the local D1 export folder to include",
    )
    parser.add_argument(
        "--encrypt-recipient-file",
        type=Path,
        help="optional age public recipients file to emit an encrypted archive",
    )
    parser.add_argument(
        "--keep",
        type=_positive_int,
        help=f"after a verified backup, keep only the newest N bundles (1..{MAX_KEEP})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the backup (without --apply, runs a dry run and writes nothing)",
    )
    parser.add_argument(
        "--verify-backup",
        type=Path,
        help="run an offline restore drill against a local-<timestamp> bundle",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.verify_backup is not None:
        if args.apply or args.dest is not None:
            print(
                "error: --verify-backup cannot be combined with --dest or --apply",
                file=sys.stderr,
            )
            return 2
        try:
            drill = run_restore_drill(args.verify_backup)
        except RefusedError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 3
        except BackupError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(
            "restore-drill: PASS "
            f"bundle={drill.bundle_label} "
            f"verified_utc={drill.verified_at_utc} "
            f"sqlite={drill.store_integrity} "
            f"tables={len(drill.store_tables)} "
            f"export_files={drill.export_files} "
            f"seconds={drill.elapsed_seconds}"
        )
        return 0

    if args.dest is None:
        print(
            "error: --dest is required unless --verify-backup is used", file=sys.stderr
        )
        return 2
    if args.store is None and args.export_dir is None:
        print("error: specify --store and/or --export-dir", file=sys.stderr)
        return 2

    try:
        safe_dest = verify_private_dest_dir(args.dest)
        if not args.apply:
            print("dry run: nothing is written and no archive is created.")
            label = _sanitize_label(safe_dest.name)
            print(f"dest_verified: {label} (mode 0700, outside git)")
            print(f"include_store: {args.store is not None}")
            print(f"include_export_dir: {args.export_dir is not None}")
            print(f"encrypt_age: {args.encrypt_recipient_file is not None}")
            print(f"prune_keep: {args.keep if args.keep is not None else 'disabled'}")
            print("run again with --apply to write the backup.")
            return 0

        res = create_local_backup(
            safe_dest,
            store_path=args.store,
            export_dir=args.export_dir,
            encrypt_recipient_file=args.encrypt_recipient_file,
            keep=args.keep,
        )
    except RefusedError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    except (BackupError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(
        "done: "
        f"bundle={res.bundle_dir.name} "
        f"tables={len(res.store_tables)} "
        f"export_files={res.export_files} "
        f"encrypted={res.encrypted_archive.name if res.encrypted_archive else 'no'} "
        f"pruned={len(res.pruned)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
