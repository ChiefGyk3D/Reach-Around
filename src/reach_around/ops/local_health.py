# SPDX-License-Identifier: Apache-2.0
"""Local host monitoring and alerting for Reach Around (#1229).

Monitors:
  1. Rootless systemd user units (persistent services and oneshot timer jobs).
  2. Local Grafana SQLite export freshness and basic SQLite validity.
  3. Local backup freshness and bundle completeness (SHA256SUMS + manifest.json).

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
  3  no ALERT, but at least one check returned UNKNOWN or alert delivery failed
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import ipaddress
import json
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
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SYSTEMCTL_TIMEOUT_SECONDS = 10
HTTP_TIMEOUT_SECONDS = 10
CLOCK_SKEW_TOLERANCE_SECONDS = 300
MAX_STATE_BYTES = 1024 * 1024  # 1 MiB
MAX_SECRET_BYTES = 4096

UNIT_NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.(service|timer)$")
SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
BACKUP_STAMP_RE = re.compile(r"^([a-z0-9]+-)(\d{8}T\d{6}Z)$")
DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/[0-9]{15,25}/[A-Za-z0-9_-]{20,120}$"
)
MATRIX_ROOM_RE = re.compile(r"^![A-Za-z0-9._=-]+:[A-Za-z0-9.-]+$")
PUBLIC_HOST_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".localhost",
    ".nip.io",
    ".sslip.io",
    ".xip.io",
    ".traefik.me",
    ".localtest.me",
    ".lvh.me",
)
SQLITE_HEADER = b"SQLite format 3\x00"


class CheckStatus(enum.StrEnum):
    OK = "OK"
    ALERT = "ALERT"
    UNKNOWN = "UNKNOWN"


@dataclasses.dataclass(frozen=True)
class CheckResult:
    name: str
    kind: str  # "unit", "export", "backup"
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
    """Alert delivery failed (forces non-zero exit and preserves retry state)."""


def _scrubbed_systemd_env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LC_ALL": "C",
    }
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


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
    resolved = systemctl_bin or shutil.which("systemctl")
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
        proc = subprocess.run(  # noqa: S603 - fixed argv, resolved binary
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
        if active_state == "failed":
            return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
        if result_state not in ("success", ""):
            return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
        if active_state == "inactive" and exit_status not in ("0", ""):
            return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
        if active_state in ("active", "activating", "inactive"):
            return CheckResult(unit, "unit", CheckStatus.OK, "ok")
        return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_parse_error")

    if active_state in ("active", "activating", "reloading"):
        return CheckResult(unit, "unit", CheckStatus.OK, "ok")
    if active_state == "failed":
        return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_failed")
    if active_state in ("inactive", "deactivating"):
        return CheckResult(unit, "unit", CheckStatus.ALERT, "unit_inactive")
    return CheckResult(unit, "unit", CheckStatus.UNKNOWN, "systemd_parse_error")


def check_export_freshness(
    export_path: Path,
    *,
    max_age_hours: float = 26.0,
    now: datetime | None = None,
    require_grafana_meta: bool = True,
) -> CheckResult:
    """Verify the local Grafana SQLite export exists, is valid SQLite, and is fresh."""
    label = "grafana_export"
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(export_path, flags)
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
    except OSError:
        return CheckResult(label, "export", CheckStatus.UNKNOWN, "export_unreadable")
    finally:
        os.close(fd)

    if st.st_size == 0 or header != SQLITE_HEADER:
        return CheckResult(label, "export", CheckStatus.ALERT, "export_invalid")

    try:
        uri = f"file:{export_path.as_posix()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            qc = conn.execute("PRAGMA quick_check").fetchall()
            if qc != [("ok",)]:
                return CheckResult(label, "export", CheckStatus.ALERT, "export_invalid")
            if require_grafana_meta:
                meta = conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'grafana_meta'"
                ).fetchone()
                if meta is None:
                    return CheckResult(
                        label, "export", CheckStatus.ALERT, "export_invalid"
                    )
    except sqlite3.Error:
        return CheckResult(label, "export", CheckStatus.ALERT, "export_invalid")

    now_ts = (now or datetime.now(UTC)).timestamp()
    age_seconds = now_ts - st.st_mtime
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        return CheckResult(label, "export", CheckStatus.UNKNOWN, "clock_skew")
    age_hours = max(0, int(age_seconds // 3600))
    if age_seconds > max_age_hours * 3600:
        return CheckResult(
            label, "export", CheckStatus.ALERT, "export_stale", age_hours=age_hours
        )
    return CheckResult(label, "export", CheckStatus.OK, "ok", age_hours=age_hours)


def _regular_nonempty(path: Path) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        return stat.S_ISREG(st.st_mode) and st.st_size > 0
    finally:
        os.close(fd)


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

    dir_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(backup_dir, dir_flags)
    except OSError:
        return CheckResult(
            label, "backup", CheckStatus.UNKNOWN, "backup_dir_unreadable"
        )

    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            return CheckResult(
                label, "backup", CheckStatus.UNKNOWN, "backup_dir_unreadable"
            )
        names = sorted(os.listdir(fd))
    except OSError:
        return CheckResult(
            label, "backup", CheckStatus.UNKNOWN, "backup_dir_unreadable"
        )
    finally:
        os.close(fd)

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

    if not candidates:
        return CheckResult(label, "backup", CheckStatus.ALERT, "backup_missing")

    # Inspect the newest matching bundle strictly: never hide a broken newest backup
    # behind an older healthy one.
    newest_ts, newest_name = max(candidates, key=lambda pair: pair[0])
    bundle_path = backup_dir / newest_name
    try:
        bst = os.lstat(bundle_path)
    except OSError:
        return CheckResult(
            label, "backup", CheckStatus.UNKNOWN, "backup_dir_unreadable"
        )
    if stat.S_ISLNK(bst.st_mode) or not stat.S_ISDIR(bst.st_mode):
        return CheckResult(label, "backup", CheckStatus.ALERT, "backup_invalid")

    if not _regular_nonempty(bundle_path / "SHA256SUMS"):
        return CheckResult(label, "backup", CheckStatus.ALERT, "backup_invalid")
    if prefix == "local-" and not _regular_nonempty(bundle_path / "manifest.json"):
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
    if not DISCORD_WEBHOOK_RE.fullmatch(cleaned):
        raise ConfigValidationError(
            "Discord webhook URL did not match the allowed Discord webhook pattern"
        )
    return cleaned


def validate_matrix_config(
    server_url: str,
    room_id: str,
    access_token: str,
    allowed_hosts: tuple[str, ...],
) -> tuple[str, str, str]:
    parsed = urllib.parse.urlsplit(server_url.strip())
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ConfigValidationError("Matrix server must be plain https://<host>")
    host = parsed.hostname.lower().rstrip(".")
    if not PUBLIC_HOST_RE.fullmatch(host):
        raise ConfigValidationError("Matrix server host is not a valid public DNS name")
    try:
        ipaddress.ip_address(host)
        raise ConfigValidationError("Matrix server host must not be an IP address")
    except ValueError:
        pass
    if any(host.endswith(sfx) for sfx in BLOCKED_HOST_SUFFIXES):
        raise ConfigValidationError(
            "Matrix server host uses a private or reserved suffix"
        )
    normalized_allowed = {
        h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()
    }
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


def _post_json_no_redirect(
    url: str, payload: dict[str, Any], headers: dict[str, str]
) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - validated https URL only
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            status = int(getattr(resp, "status", 0))
            if not (200 <= status < 300):
                raise DeliveryError(f"alert destination returned HTTP {status}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DeliveryError(f"alert delivery failed: {type(exc).__name__}") from None


def _put_json_no_redirect(
    url: str, payload: dict[str, Any], headers: dict[str, str]
) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(  # noqa: S310 - validated https URL only
        url,
        data=body,
        headers={"Content-Type": "application/json", **headers},
        method="PUT",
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
    safe_name = result.name if SAFE_LABEL_RE.fullmatch(result.name) else "local_check"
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
    _post_json_no_redirect(validated, payload, {})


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
    _put_json_no_redirect(url, payload, {"Authorization": f"Bearer {token}"})


def load_state(state_path: Path) -> dict[str, dict[str, str]]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(state_path, flags)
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
        raw = fh.read(MAX_STATE_BYTES + 1)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise DeliveryError("alert state file is corrupted JSON") from None
    if not isinstance(parsed, dict):
        raise DeliveryError("alert state file root must be an object")
    out: dict[str, dict[str, str]] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, dict):
            out[k] = {str(ik): str(iv) for ik, iv in v.items()}
    return out


def save_state_atomic(state_path: Path, state: dict[str, dict[str, str]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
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
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, state_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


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
    return (now.astimezone(UTC) - last_dt).total_seconds() >= reminder_hours * 3600


def _read_secret_file(path: Path) -> str:
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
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
    return raw.decode("utf-8").strip()


def evaluate_and_notify(
    results: list[CheckResult],
    *,
    state_path: Path | None = None,
    discord_webhook: str | None = None,
    matrix_config: tuple[str, str, str, tuple[str, ...]] | None = None,
    reminder_hours: float = 24.0,
    now: datetime | None = None,
) -> tuple[list[str], bool]:
    """Process transitions, deliver alerts, and persist state only on success."""
    ts = (now or datetime.now(UTC)).astimezone(UTC)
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

        if not channel_failed:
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

    if not (args.unit or args.oneshot_unit or args.export_file or args.backup_dir):
        print(
            "error: specify at least one check "
            "(--unit, --oneshot-unit, --export-file, or --backup-dir)",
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
