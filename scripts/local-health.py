#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Local host monitoring and alerting CLI for Reach Around (#1229).

Monitors:
  1. Rootless systemd user units (persistent services and oneshot timer jobs).
  2. Pulled analytics input (export.json) freshness and envelope validity.
  3. Local Grafana SQLite export freshness and basic SQLite validity.
  4. Local backup freshness and bundle completeness (SHA256SUMS + manifest.json).

CIA contract:
  - Tri-state reporting: OK, ALERT, UNKNOWN.
  - Never reports a false OK or false ALERT when a check cannot run (returns UNKNOWN).
  - Never goes silent on its own failure: prints a visible message and exits non-zero.
  - Content-free alerts: fixed labels, status codes, UTC time, and integer age hours
    only. No hostnames, file paths, secrets, or raw command output leave the host.

Exit codes:
  0  all configured checks succeeded with status OK (and any recovery alert delivered)
  1  at least one check returned ALERT
  2  usage or configuration error
  3  no ALERT, but at least one check returned UNKNOWN or alert/state delivery failed
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import errno
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TRUSTED_PATH = "/usr/bin:/bin"
SYSTEMCTL_TIMEOUT_SECONDS = 10
HTTP_TIMEOUT_SECONDS = 10
CLOCK_SKEW_TOLERANCE_SECONDS = 300
MAX_STATE_BYTES = 1024 * 1024  # 1 MiB
MAX_INPUT_BYTES = 16 * 1024 * 1024  # 16 MiB (matches MAX_EXPORT_BYTES)
MAX_SECRET_BYTES = 4096

UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.(service|timer)$")
SAFE_UNIT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,48}\.(service|timer)$")
ALERT_CHECK_NAMES = {
    "grafana_export",
    "pull_input",
    "backup_local",
    "backup_d1",
    "local_check",
}
BACKUP_STAMP_RE = re.compile(r"^([a-z0-9]+-)(\d{8}T\d{6}Z)$")
DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api"
    r"(?:/v[0-9]{1,2})?/webhooks/[0-9]{15,25}/[A-Za-z0-9_-]{20,120}$"
)
MATRIX_ROOM_RE = re.compile(r"^![A-Za-z0-9._=+-]{1,128}(?::[a-z0-9.-]{1,253})?$")
LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
EMBEDDED_IP_RE = re.compile(r"(?:^|[^0-9])[0-9]{1,3}(?:[.-][0-9]{1,3}){3}(?:$|[^0-9])")
PRIVATE_SUFFIXES = (
    "localhost",
    "local",
    "internal",
    "localdomain",
    "lan",
    "home",
    "corp",
    "intranet",
    "private",
    "test",
    "invalid",
    "example",
    "onion",
    "arpa",
    "home.arpa",
)
WILDCARD_DNS_SUFFIXES = (
    "nip.io",
    "sslip.io",
    "xip.io",
    "traefik.me",
    "localtest.me",
    "lvh.me",
    "localhost.run",
    "lacolhost.com",
    "vcap.me",
    "fbi.com",
    "1u.ms",
    "rebind.it",
    "rbndr.us",
    "rebind.network",
    "ssrf.cc",
    "local.gd",
    "xip.name",
    "nip.name",
)
SQLITE_HEADER = b"SQLite format 3\x00"


class CheckStatus(enum.StrEnum):
    OK = "OK"
    ALERT = "ALERT"
    UNKNOWN = "UNKNOWN"


@dataclasses.dataclass(frozen=True)
class CheckResult:
    name: str
    kind: str  # "unit", "input", "export", "backup"
    status: CheckStatus
    code: str
    age_hours: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "status": self.status.value,
            "code": self.code,
        }
        if self.age_hours is not None:
            out["age_hours"] = self.age_hours
        return out


class ConfigValidationError(Exception):
    """Invalid user option, unit name, or webhook configuration (exit 2)."""


class DeliveryError(Exception):
    """Alert delivery or state persistence failed (exit 3)."""


def _scrubbed_systemd_env() -> dict[str, str]:
    env = {
        "PATH": TRUSTED_PATH,
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LC_ALL": "C",
    }
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _open_flags_ro_nonblock() -> int:
    return (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


def validate_unit_name(unit: str) -> str:
    if not UNIT_NAME_RE.fullmatch(unit) or unit.startswith("-"):
        raise ConfigValidationError(f"invalid systemd unit name: {unit!r}")
    return unit


def check_systemd_unit(
    unit: str,
    *,
    oneshot: bool = False,
    systemctl_bin: str | None = None,
    timeout: int = SYSTEMCTL_TIMEOUT_SECONDS,
) -> CheckResult:
    """Check one systemd user unit; never fabricate OK or ALERT on probe errors."""
    unit = validate_unit_name(unit)
    resolved = systemctl_bin or shutil.which("systemctl", path=TRUSTED_PATH)
    if resolved is None:
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_unreachable")

    argv = [
        resolved,
        "--user",
        "show",
        "--property=LoadState,ActiveState,SubState,Result,ExecMainStatus",
        "--value",
        "--",
        unit,
    ]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, trusted binary path
            argv,
            env=_scrubbed_systemd_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_unreachable")

    if proc.returncode != 0:
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_unreachable")

    lines = [ln.strip() for ln in proc.stdout.splitlines()]
    if len(lines) != 5:
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_parse_error")

    load_state, active_state, _sub_state, result_state, exit_status = lines

    if load_state != "loaded":
        return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_not_loaded")

    if oneshot:
        if active_state == "activating":
            return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "unit_transitioning")
        if (
            active_state == "failed"
            or result_state not in ("success", "")
            or exit_status not in ("0", "")
        ):
            return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
        if active_state in ("active", "inactive"):
            if not result_state or (active_state == "inactive" and not exit_status):
                return CheckResult(
                    unit, "unit", CheckStatus.UNKNOWN, "unit_indeterminate"
                )
            return CheckResult(unit, "unit", CheckStatus.OK, "ok")
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_parse_error")

    if active_state == "active":
        return CheckResult(unit, "unit", CheckStatus.OK, "ok")
    if active_state in ("activating", "reloading"):
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "unit_transitioning")
    if active_state == "failed":
        return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
    if active_state in ("inactive", "deactivating"):
        return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_inactive")
    return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_parse_error")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"disallowed JSON constant: {token}")


def _reject_non_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"disallowed non-finite JSON float: {token}")
    return value


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def check_input_freshness(
    input_path: Path,
    *,
    max_age_hours: float = 26.0,
    now: datetime | None = None,
) -> CheckResult:
    """Verify the pulled export.json input exists, is valid v1 JSON, and is fresh."""
    label = "pull_input"
    try:
        fd = os.open(input_path, _open_flags_ro_nonblock())
    except FileNotFoundError:
        return CheckResult(label, "input", CheckStatus.ALERT, "input_missing")
    except OSError:
        return CheckResult(label, "input", CheckStatus.UNKNOWN, "input_unreadable")

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return CheckResult(label, "input", CheckStatus.UNKNOWN, "input_unreadable")
        mtime = st.st_mtime
        if st.st_size == 0 or st.st_size > MAX_INPUT_BYTES:
            return CheckResult(label, "input", CheckStatus.ALERT, "input_invalid")
        raw = bytearray()
        remaining = MAX_INPUT_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            raw.extend(chunk)
            remaining -= len(chunk)
        if not raw or len(raw) > MAX_INPUT_BYTES:
            return CheckResult(label, "input", CheckStatus.ALERT, "input_invalid")
        try:
            parsed = json.loads(
                raw.decode("utf-8"),
                parse_constant=_reject_json_constant,
                parse_float=_reject_non_finite_float,
                object_pairs_hook=_unique_json_pairs,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            return CheckResult(label, "input", CheckStatus.ALERT, "input_invalid")
        if (
            not isinstance(parsed, dict)
            or set(parsed) != {"version", "tables"}
            or type(parsed.get("version")) is not int
            or parsed.get("version") != 1
        ):
            return CheckResult(label, "input", CheckStatus.ALERT, "input_invalid")
        tables = parsed.get("tables")
        if (
            not isinstance(tables, dict)
            or not tables
            or not all(
                isinstance(k, str)
                and isinstance(v, list)
                and all(isinstance(row, dict) for row in v)
                for k, v in tables.items()
            )
        ):
            return CheckResult(label, "input", CheckStatus.ALERT, "input_invalid")
    except OSError:
        return CheckResult(label, "input", CheckStatus.UNKNOWN, "input_unreadable")
    finally:
        os.close(fd)

    now_ts = (now or datetime.now(UTC)).timestamp()
    age_seconds = now_ts - mtime
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return CheckResult(label, "input", CheckStatus.UNKNOWN, "clock_skew")
    age_hours = max(0, int(age_seconds // 3600))
    if age_seconds > max_age_hours * 3600:
        return CheckResult(
            label, "input", CheckStatus.ALERT, "input_stale", age_hours=age_hours
        )
    return CheckResult(label, "input", CheckStatus.OK, "ok", age_hours=age_hours)


def check_export_freshness(
    export_path: Path,
    *,
    max_age_hours: float = 26.0,
    now: datetime | None = None,
    require_grafana_meta: bool = True,
) -> CheckResult:
    """Verify the local Grafana SQLite export exists, is valid SQLite, and is fresh."""
    label = "grafana_export"
    try:
        fd = os.open(export_path, _open_flags_ro_nonblock())
    except FileNotFoundError:
        return CheckResult(label, "export", CheckStatus.ALERT, "export_missing")
    except OSError:
        return CheckResult(label, "export", CheckStatus.UNKNOWN, "export_unreadable")

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return CheckResult(
                label, "export", CheckStatus.UNKNOWN, "export_unreadable"
            )
        header = os.read(fd, len(SQLITE_HEADER))
        identity = (st.st_dev, st.st_ino)
        mtime = st.st_mtime
        if st.st_size == 0 or header != SQLITE_HEADER:
            return CheckResult(label, "export", CheckStatus.ALERT, "export_invalid")

        encoded = urllib.parse.quote(export_path.resolve().as_posix(), safe="/")
        uri = f"file:{encoded}?mode=ro&immutable=1"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
                # Recheck path inode while holding the verified descriptor open.
                post = os.lstat(export_path)
                if (
                    stat.S_ISLNK(post.st_mode)
                    or not stat.S_ISREG(post.st_mode)
                    or (post.st_dev, post.st_ino) != identity
                ):
                    return CheckResult(
                        label, "export", CheckStatus.UNKNOWN, "export_unreadable"
                    )
                qc = conn.execute("PRAGMA quick_check").fetchall()
                if qc != [("ok",)]:
                    return CheckResult(
                        label, "export", CheckStatus.ALERT, "export_invalid"
                    )
                if require_grafana_meta:
                    meta = conn.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type = 'table' AND name = 'grafana_meta'"
                    ).fetchone()
                    if meta is None:
                        return CheckResult(
                            label, "export", CheckStatus.ALERT, "export_invalid"
                        )
        except OSError:
            return CheckResult(
                label, "export", CheckStatus.UNKNOWN, "export_unreadable"
            )
        except sqlite3.Error:
            return CheckResult(label, "export", CheckStatus.ALERT, "export_invalid")
    except OSError:
        return CheckResult(label, "export", CheckStatus.UNKNOWN, "export_unreadable")
    finally:
        os.close(fd)

    now_ts = (now or datetime.now(UTC)).timestamp()
    age_seconds = now_ts - mtime
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return CheckResult(label, "export", CheckStatus.UNKNOWN, "clock_skew")
    age_hours = max(0, int(age_seconds // 3600))
    if age_seconds > max_age_hours * 3600:
        return CheckResult(
            label, "export", CheckStatus.ALERT, "export_stale", age_hours=age_hours
        )
    return CheckResult(label, "export", CheckStatus.OK, "ok", age_hours=age_hours)


_FILE_OK = "ok"
_FILE_INVALID = "invalid"
_FILE_UNREADABLE = "unreadable"
SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-f]{64})  (\S.*)$")


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _read_bundle_file(
    bundle_fd: int, rel: str, *, metadata: bool = False
) -> tuple[bytes, str, int]:
    """Read a validated relative path, retaining only metadata in memory."""
    with ExitStack() as stack:
        parent = bundle_fd
        *dirs, name = rel.split("/")
        for part in dirs:
            parent = os.open(part, _DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(name, _open_flags_ro_nonblock(), dir_fd=parent)
        stack.callback(os.close, fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            raise ValueError("invalid bundle file")
        if metadata and st.st_size > MAX_STATE_BYTES:
            raise ValueError("oversized bundle metadata")

        # Cap reads at the initial size plus one byte to detect growth.
        digest = hashlib.sha256()
        data = bytearray()
        remaining = st.st_size
        while remaining:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                raise ValueError("truncated bundle file")
            digest.update(chunk)
            if metadata:
                data.extend(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise ValueError("bundle file grew")
        return bytes(data), digest.hexdigest(), st.st_size


def _safe_relpath(rel: str) -> bool:
    if not rel or rel.startswith("/") or "\x00" in rel or "\\" in rel:
        return False
    return all(part not in ("", ".", "..") for part in rel.split("/"))


def _verify_bundle(root_fd: int, name: str, prefix: str) -> str:
    try:
        bundle_fd = os.open(name, _DIR_FLAGS, dir_fd=root_fd)
        try:
            return _verify_contents(bundle_fd, prefix)
        finally:
            os.close(bundle_fd)
    except (ValueError, RecursionError):
        return _FILE_INVALID
    except OSError as exc:
        # Linux can report ENOTDIR for a symlink opened with O_DIRECTORY.
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return _FILE_INVALID
        return _FILE_UNREADABLE


def _verify_contents(bundle_fd: int, prefix: str) -> str:
    sums_raw, _, _ = _read_bundle_file(bundle_fd, "SHA256SUMS", metadata=True)
    sums_text = sums_raw.decode("utf-8")
    entries: dict[str, str] = {}
    for line in sums_text.splitlines():
        if not line.strip():
            continue
        m = SHA256SUMS_LINE_RE.fullmatch(line)
        if not m or not _safe_relpath(m.group(2)):
            return _FILE_INVALID
        expected, rel = m.groups()
        if rel in entries:
            return _FILE_INVALID
        entries[rel] = expected

    manifest_hash = entries.pop("manifest.json", None)
    if not entries:
        return _FILE_INVALID
    payload: dict[str, dict[str, str | int]] = {}
    for rel, expected in entries.items():
        _, digest, size = _read_bundle_file(bundle_fd, rel)
        if digest != expected:
            return _FILE_INVALID
        payload[rel] = {"sha256": digest, "bytes": size}

    if prefix != "local-" and manifest_hash is None:
        return _FILE_OK
    mraw, digest, _ = _read_bundle_file(bundle_fd, "manifest.json", metadata=True)
    if manifest_hash is not None and manifest_hash != digest:
        return _FILE_INVALID
    if prefix != "local-":
        return _FILE_OK
    manifest = json.loads(mraw.decode("utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        return _FILE_INVALID
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return _FILE_INVALID
    if set(files) != set(payload):
        return _FILE_INVALID
    for rel, actual in payload.items():
        recorded = files[rel]
        if (
            not isinstance(recorded, dict)
            or type(recorded.get("bytes")) is not int
            or recorded["bytes"] != actual["bytes"]
            or recorded.get("sha256") != actual["sha256"]
        ):
            return _FILE_INVALID
    store = manifest.get("store_included") is True
    export = manifest.get("export_included") is True
    if not (store or export):
        return _FILE_INVALID
    if store and "observations.sqlite3" not in payload:
        return _FILE_INVALID
    if export != any(rel.startswith("exports/") for rel in payload):
        return _FILE_INVALID
    return _FILE_OK


def _newest_bundle(names: list[str], prefix: str) -> tuple[datetime, str] | None:
    candidates: list[tuple[datetime, str]] = []
    for name in names:
        m = BACKUP_STAMP_RE.fullmatch(name)
        if not m or m.group(1) != prefix:
            continue
        try:
            ts = datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        except ValueError:
            continue
        candidates.append((ts, name))
    return max(candidates, default=None)


def check_backup_freshness(
    backup_dir: Path,
    *,
    prefix: str = "local-",
    max_age_hours: float = 36.0,
    now: datetime | None = None,
) -> CheckResult:
    """Verify newest backup bundle with prefix exists, is complete, and is fresh."""
    if not re.fullmatch(r"[a-z0-9]+-", prefix):
        raise ConfigValidationError(f"invalid backup prefix: {prefix!r}")
    label = f"backup_{prefix.rstrip('-')}"

    try:
        fd = os.open(backup_dir, _DIR_FLAGS)
        try:
            names = os.listdir(fd)
            newest = _newest_bundle(names, prefix)
            if newest is None:
                return CheckResult(label, "backup", CheckStatus.ALERT, "backup_missing")
            newest_ts, newest_name = newest
            verdict = _verify_bundle(fd, newest_name, prefix)
        finally:
            os.close(fd)
    except OSError:
        return CheckResult(
            label, "backup", CheckStatus.UNKNOWN, "backup_dir_unreadable"
        )

    if verdict == _FILE_UNREADABLE:
        return CheckResult(label, "backup", CheckStatus.UNKNOWN, "backup_unreadable")
    if verdict != _FILE_OK:
        return CheckResult(label, "backup", CheckStatus.ALERT, "backup_invalid")

    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    age_seconds = (now_dt - newest_ts).total_seconds()
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return CheckResult(label, "backup", CheckStatus.UNKNOWN, "clock_skew")
    age_hours = max(0, int(age_seconds // 3600))
    if age_seconds > max_age_hours * 3600:
        return CheckResult(
            label, "backup", CheckStatus.ALERT, "backup_stale", age_hours=age_hours
        )
    return CheckResult(label, "backup", CheckStatus.OK, "ok", age_hours=age_hours)


def validate_discord_webhook(url: str) -> str:
    cleaned = url.strip()
    if len(cleaned) > 300 or not DISCORD_WEBHOOK_RE.fullmatch(cleaned):
        raise ConfigValidationError(
            "Discord webhook URL did not match the allowed Discord webhook pattern"
        )
    return cleaned


def _embeds_ip_literal(host: str) -> bool:
    for label in host.split("."):
        if re.fullmatch(r"[0-9]+", label) or re.fullmatch(r"0x[0-9a-f]*", label):
            return True
        if re.fullmatch(r"[0-9a-f]{8}", label) and re.search(r"[0-9]", label):
            return True
    return bool(EMBEDDED_IP_RE.search(host))


def _under_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == sfx or host.endswith(f".{sfx}") for sfx in suffixes)


def validate_matrix_config(
    server_url: str,
    room_id: str,
    access_token: str,
    allowed_hosts: tuple[str, ...],
) -> tuple[str, str, str]:
    raw = server_url.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise ConfigValidationError("Matrix server URL is malformed") from None

    if (
        len(raw) > 270
        or parsed.scheme != "https"
        or not parsed.hostname
        or port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigValidationError("Matrix server must be plain https://<host>")
    host = parsed.hostname.lower()
    if host.startswith(".") or host.endswith(".") or len(host) > 253:
        raise ConfigValidationError("Matrix server host is not a valid public DNS name")
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(LABEL_RE.fullmatch(lbl) for lbl in labels)
        or not TLD_RE.fullmatch(labels[-1])
    ):
        raise ConfigValidationError("Matrix server host is not a valid public DNS name")
    try:
        ipaddress.ip_address(host)
        raise ConfigValidationError("Matrix server host must not be an IP address")
    except ValueError:
        pass
    if _embeds_ip_literal(host):
        raise ConfigValidationError("Matrix server host must not embed an IP literal")
    if _under_suffix(host, PRIVATE_SUFFIXES) or _under_suffix(
        host, WILDCARD_DNS_SUFFIXES
    ):
        raise ConfigValidationError(
            "Matrix server host uses a private, reserved, or wildcard-DNS suffix"
        )
    normalized_allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if host not in normalized_allowed:
        raise ConfigValidationError("Matrix server host is not in allowed_hosts")
    if not MATRIX_ROOM_RE.fullmatch(room_id.strip()):
        raise ConfigValidationError("Matrix room_id is invalid")
    token = access_token.strip()
    if not token or any(ch in token for ch in "\r\n\x00"):
        raise ConfigValidationError("Matrix access token is missing or invalid")
    return f"https://{host}", room_id.strip(), token


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise urllib.error.HTTPError(
            str(args[1] if len(args) > 1 else ""),
            302,
            "redirects are refused",
            args[4] if len(args) > 4 else None,  # type: ignore[arg-type]
            None,
        )


def _send_json_no_redirect(
    method: str, url: str, payload: dict[str, Any], headers: dict[str, str]
) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - validated https URL only
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method=method,
    )
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            status = int(getattr(resp, "status", 0))
            if not (200 <= status < 300):
                raise DeliveryError(f"alert destination returned HTTP {status}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DeliveryError(f"alert delivery failed: {type(exc).__name__}") from None


def format_content_free_alert(result: CheckResult, now: datetime) -> str:
    """Render one content-free, single-line alert message with no paths or secrets."""
    ts = now.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    if result.kind == "unit":
        safe_name = result.name if SAFE_UNIT_RE.fullmatch(result.name) else "local_unit"
    else:
        safe_name = result.name if result.name in ALERT_CHECK_NAMES else "local_check"
    age_part = f" (age {result.age_hours}h)" if result.age_hours is not None else ""
    if result.status is CheckStatus.OK:
        return f"reach-around local health recovered: {safe_name} is OK at {ts}."
    if result.status is CheckStatus.UNKNOWN:
        return (
            f"reach-around local health UNKNOWN (could not verify): "
            f"{safe_name} code={result.code}{age_part} at {ts}."
        )
    return (
        f"reach-around local health ALERT: "
        f"{safe_name} code={result.code}{age_part} at {ts}."
    )


def send_discord_alert(webhook_url: str, message: str) -> None:
    validated = validate_discord_webhook(webhook_url)
    payload = {
        "content": message[:1900],
        "allowed_mentions": {"parse": []},
    }
    _send_json_no_redirect("POST", validated, payload, {})


def send_matrix_alert(
    server_url: str,
    room_id: str,
    access_token: str,
    allowed_hosts: tuple[str, ...],
    message: str,
) -> None:
    base, room, token = validate_matrix_config(
        server_url, room_id, access_token, allowed_hosts
    )
    txn_id = uuid.uuid4().hex
    encoded_room = urllib.parse.quote(room, safe="")
    url = f"{base}/_matrix/client/v3/rooms/{encoded_room}/send/m.room.message/{txn_id}"
    payload = {"msgtype": "m.text", "body": message[:1900]}
    _send_json_no_redirect("PUT", url, payload, {"Authorization": f"Bearer {token}"})


def _check_state_parent(state_path: Path) -> None:
    parent = state_path.parent
    try:
        pst = os.lstat(parent)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise DeliveryError(f"cannot inspect alert state directory: {exc}") from None
    if (
        stat.S_ISLNK(pst.st_mode)
        or not stat.S_ISDIR(pst.st_mode)
        or pst.st_uid != os.geteuid()
        or (stat.S_IMODE(pst.st_mode) & 0o022)
    ):
        raise DeliveryError("alert state directory is not private to this user")


def load_state(state_path: Path) -> dict[str, dict[str, str]]:
    _check_state_parent(state_path)
    try:
        fd = os.open(state_path, _open_flags_ro_nonblock())
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise DeliveryError(f"cannot read alert state file: {exc}") from None
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATE_BYTES:
            raise DeliveryError(
                "alert state file is not a regular file within size cap"
            )
        if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077):
            raise DeliveryError("alert state file must be owner-only (mode 0600)")
        raw = fh.read(MAX_STATE_BYTES + 1)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise DeliveryError("alert state file is corrupted JSON") from None
    if not isinstance(parsed, dict):
        raise DeliveryError("alert state file root must be an object")
    out: dict[str, dict[str, str]] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k] = {str(ik): str(iv) for ik, iv in v.items()}
    return out


def save_state_atomic(state_path: Path, state: dict[str, dict[str, str]]) -> None:
    tmp_path: Path | None = None
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        _check_state_parent(state_path)
        tmp_path = state_path.with_name(f".{state_path.name}.tmp-{uuid.uuid4().hex}")
        fd = os.open(
            tmp_path,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, state_path)
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise DeliveryError(f"cannot write alert state file: {exc}") from None


def should_notify(
    prev: dict[str, str] | None,
    result: CheckResult,
    now: datetime,
    *,
    reminder_hours: float = 24.0,
) -> bool:
    """Notify on state transitions (including UNKNOWN/recovery) or reminder_hours."""
    prev_status = prev.get("status") if prev else None
    prev_code = prev.get("code") if prev else None
    if prev_status is None:
        return result.status is not CheckStatus.OK
    if prev_status != result.status.value:
        return True
    if result.status is CheckStatus.OK:
        return False
    if prev_code != result.code:
        return True
    notified_raw = prev.get("notified_utc") if prev else None
    if not notified_raw:
        return True
    try:
        last_dt = datetime.fromisoformat(notified_raw.replace("Z", "+00:00"))
    except ValueError:
        return True
    if last_dt.tzinfo is None or last_dt.utcoffset() is None:
        return True
    elapsed = (now.astimezone(UTC) - last_dt.astimezone(UTC)).total_seconds()
    if elapsed < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return True
    return elapsed >= reminder_hours * 3600


def _read_secret_file(path: Path) -> str:
    try:
        fd = os.open(path, _open_flags_ro_nonblock())
    except OSError as exc:
        raise ConfigValidationError(f"cannot open secret file safely: {exc}") from None
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ConfigValidationError("secret file must be a regular file")
        if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077):
            raise ConfigValidationError("secret file must be owner-only (mode 0600)")
        raw = fh.read(MAX_SECRET_BYTES + 1)
    if not raw or len(raw) > MAX_SECRET_BYTES:
        raise ConfigValidationError("secret file is empty or exceeds size limit")
    try:
        return raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ConfigValidationError("secret file is not valid UTF-8") from None


def evaluate_and_notify(
    results: list[CheckResult],
    *,
    state_path: Path | None = None,
    discord_webhook: str | None = None,
    matrix_config: tuple[str, str, str, tuple[str, ...]] | None = None,
    reminder_hours: float = 24.0,
    now: datetime | None = None,
) -> tuple[list[str], bool]:
    """Process transitions, deliver alerts, and persist state only on real delivery."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
    has_channel = discord_webhook is not None or matrix_config is not None
    state: dict[str, dict[str, str]] = {}
    if state_path is not None:
        state = load_state(state_path)

    sent_messages: list[str] = []
    delivery_failed = False

    for res in results:
        prev = state.get(res.name)
        if not should_notify(prev, res, ts, reminder_hours=reminder_hours):
            if res.status is CheckStatus.OK and prev is None:
                state[res.name] = {
                    "status": res.status.value,
                    "code": res.code,
                    "checked_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            continue

        msg = format_content_free_alert(res, ts)
        if not has_channel:
            # Stdout-only mode: emit visible line on every run without suppressing via
            # dedup state, because no external notification channel took delivery.
            sent_messages.append(msg)
            continue

        channels_attempted = 0
        channel_failed = False

        if discord_webhook is not None:
            channels_attempted += 1
            try:
                send_discord_alert(discord_webhook, msg)
            except DeliveryError as exc:
                channel_failed = True
                delivery_failed = True
                print(f"error: discord {exc}", file=sys.stderr)

        if matrix_config is not None:
            channels_attempted += 1
            try:
                send_matrix_alert(*matrix_config, msg)
            except DeliveryError as exc:
                channel_failed = True
                delivery_failed = True
                print(f"error: matrix {exc}", file=sys.stderr)

        if not channel_failed and channels_attempted > 0:
            sent_messages.append(msg)
            state[res.name] = {
                "status": res.status.value,
                "code": res.code,
                "notified_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "channels": str(channels_attempted),
            }

    if state_path is not None:
        save_state_atomic(state_path, state)

    return sent_messages, delivery_failed


def _positive_float(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not (0.0 < val <= 8760.0):
        raise argparse.ArgumentTypeError("must be > 0 and <= 8760 hours")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-health.py",
        description=(
            "Check local Reach Around systemd units, Grafana export freshness, "
            "and backup age. Never reports a false OK on probe failures."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--unit",
        action="append",
        default=[],
        help="persistent systemd user unit to require active (repeatable)",
    )
    parser.add_argument(
        "--oneshot-unit",
        action="append",
        default=[],
        help="oneshot systemd user service to verify did not fail (repeatable)",
    )
    parser.add_argument(
        "--input-file",
        type=Path,
        help="path to pulled export.json input to check freshness",
    )
    parser.add_argument(
        "--max-input-age-hours",
        type=_positive_float,
        default=26.0,
        help="maximum allowed age of pull input file in hours (default 26)",
    )
    parser.add_argument(
        "--export-file",
        type=Path,
        help="path to local grafana.sqlite3 export to check freshness",
    )
    parser.add_argument(
        "--max-export-age-hours",
        type=_positive_float,
        default=26.0,
        help="maximum allowed age of export file in hours (default 26)",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        help="path to local backup directory containing local-* or d1-* bundles",
    )
    parser.add_argument(
        "--backup-prefix",
        default="local-",
        help="bundle directory prefix to inspect (default: local-)",
    )
    parser.add_argument(
        "--max-backup-age-hours",
        type=_positive_float,
        default=36.0,
        help="maximum allowed age of newest backup in hours (default 36)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        help="private JSON state file for alert transition deduplication (mode 0600)",
    )
    parser.add_argument(
        "--reminder-hours",
        type=_positive_float,
        default=24.0,
        help="hours before repeating an unresolved alert (default 24)",
    )
    parser.add_argument(
        "--discord-webhook-file",
        type=Path,
        help="owner-only file (mode 0600) with Discord webhook URL "
        "(or ALERT_DISCORD_WEBHOOK)",
    )
    parser.add_argument(
        "--matrix-allowed-host",
        action="append",
        default=[],
        help="allowed Matrix homeserver hostname when Matrix alert env vars are set",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="emit structured JSON status summary on stdout",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not (
        args.unit
        or args.oneshot_unit
        or args.input_file
        or args.export_file
        or args.backup_dir
    ):
        print(
            "error: specify at least one check "
            "(--unit, --oneshot-unit, --input-file, --export-file, or --backup-dir)",
            file=sys.stderr,
        )
        return 2

    try:
        discord_webhook: str | None = None
        if args.discord_webhook_file is not None:
            discord_webhook = validate_discord_webhook(
                _read_secret_file(args.discord_webhook_file)
            )
        elif os.environ.get("ALERT_DISCORD_WEBHOOK"):
            discord_webhook = validate_discord_webhook(
                os.environ["ALERT_DISCORD_WEBHOOK"]
            )

        matrix_cfg: tuple[str, str, str, tuple[str, ...]] | None = None
        if os.environ.get("ALERT_MATRIX_SERVER"):
            m_server = os.environ["ALERT_MATRIX_SERVER"]
            m_room = os.environ.get("ALERT_MATRIX_ROOM_ID", "")
            m_token = os.environ.get("ALERT_MATRIX_ACCESS_TOKEN", "")
            allowed = tuple(args.matrix_allowed_host)
            validate_matrix_config(m_server, m_room, m_token, allowed)
            matrix_cfg = (m_server, m_room, m_token, allowed)

        results: list[CheckResult] = []
        for u in args.unit:
            results.append(check_systemd_unit(u, oneshot=False))
        for u in args.oneshot_unit:
            results.append(check_systemd_unit(u, oneshot=True))
        if args.input_file is not None:
            results.append(
                check_input_freshness(
                    args.input_file, max_age_hours=args.max_input_age_hours
                )
            )
        if args.export_file is not None:
            results.append(
                check_export_freshness(
                    args.export_file, max_age_hours=args.max_export_age_hours
                )
            )
        if args.backup_dir is not None:
            results.append(
                check_backup_freshness(
                    args.backup_dir,
                    prefix=args.backup_prefix,
                    max_age_hours=args.max_backup_age_hours,
                )
            )
    except ConfigValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    now = datetime.now(UTC)
    try:
        messages, delivery_failed = evaluate_and_notify(
            results,
            state_path=args.state_file,
            discord_webhook=discord_webhook,
            matrix_config=matrix_cfg,
            reminder_hours=args.reminder_hours,
            now=now,
        )
    except DeliveryError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3

    if args.json_output:
        print(
            json.dumps(
                {
                    "checked_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "results": [r.to_dict() for r in results],
                    "alerts_emitted": len(messages),
                    "delivery_failed": delivery_failed,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for r in results:
            age_s = f" age_hours={r.age_hours}" if r.age_hours is not None else ""
            print(f"{r.status.value} {r.kind} {r.name} code={r.code}{age_s}")
        for m in messages:
            print(f"notify: {m}")

    if any(r.status is CheckStatus.ALERT for r in results):
        return 1
    if any(r.status is CheckStatus.UNKNOWN for r in results) or delivery_failed:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
