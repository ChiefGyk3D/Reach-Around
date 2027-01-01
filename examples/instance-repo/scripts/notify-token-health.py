#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Send content-free token health alerts to Pushover, Discord, and Matrix (#662).

Usage:
  python3 -I scripts/notify-token-health.py \\
      --status "$RUNNER_TEMP/counts/numbers.status.json" \\
      --report-json "$RUNNER_TEMP/counts/token-health.json" \\
      [--report-exit 0] \\
      [--max-status-age-hours 36] \\
      [--repeat-threshold 3] \\
      [--matrix-allowed-host matrix.example.org] \\
      [--dry-run]

Fail-closed design:
  1. Independently verifies numbers.status.json BEFORE trusting any report or
     exit 0: regular file (O_NOFOLLOW), size capped, strict JSON (no duplicate
     keys or NaN/Infinity), version 1, committed=true, valid UTC timestamp,
     not future-skewed, and within --max-status-age-hours.
  2. Independently parses the JSON output of `counts tokens --format json` and
     reconstructs every alert line solely from validated closed-vocabulary
     fields (source slug, state, integer days_left, integer consecutive_failures).
     Free-text strings in the report JSON are never forwarded.
  3. Sends one fixed line per condition to each configured channel using
     secrets from the environment (populated by the secret manager, never
     arguments or repository files):
       - Pushover: ALERT_PUSHOVER_APP_TOKEN + ALERT_PUSHOVER_USER_KEY
       - Discord:  ALERT_DISCORD_WEBHOOK (pinned discord.com webhook pattern)
       - Matrix:   ALERT_MATRIX_SERVER + ALERT_MATRIX_ROOM_ID +
                   ALERT_MATRIX_ACCESS_TOKEN (+ allowed host match)
  4. Never follows HTTP redirects, enforces a 10-second timeout, discards
     response bodies, and never prints secrets, URLs, or body text.

Exit codes:
  0  status valid and fresh, report valid, and every configured channel delivered
  2  invalid options/channel config, OR status/report failed closed
  3  at least one configured channel failed delivery (others still attempted)

Standard library only.
"""

from __future__ import annotations

import argparse
import email.message
import http.client
import ipaddress
import json
import math
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_JSON_BYTES = 256 * 1024
HTTP_TIMEOUT_SECONDS = 10
CLOCK_SKEW_TOLERANCE_SECONDS = 300
DEFAULT_MAX_STATUS_AGE_HOURS = 36
DEFAULT_REPEAT_THRESHOLD = 3
MAX_ALERTS = 20
TOTAL_DELIVERY_BUDGET_S = 30.0
# Closed set of status detail words that mean a token or key problem; kept in
# step with WORD_STATES and YOUTUBE_REJECTED_WORDS in the counts module.
UNIVERSAL_TOKEN_ERROR_STATE_MAP: dict[str, str] = {
    "token_expired": "expired",
    "token_rejected": "rejected",
    "refresh_failed": "rejected",
    "refresh_store_failed": "rejected",
    "refresh_response_invalid": "rejected",
    "scope_missing": "rejected",
    "missing_credential": "rejected",
    "invalid_credential": "rejected",
}
# YouTube reports auth failures as bare HTTP codes; other sources do not.
YOUTUBE_REJECTED_DETAILS = frozenset({"http_400", "http_401"})
CANONICAL_PLATFORMS = frozenset(
    {
        "instagram",
        "threads",
        "tiktok",
        "twitch",
        "youtube",
        "bluesky",
        "mastodon",
        "github",
        "discord",
        "matrix",
        "kick",
        "peertube",
        "owncast",
        "pixelfed",
        "lemmy",
        "reddit",
        "linkedin",
        "facebook",
        "x",
        "patreon",
        "kofi",
        "podcast",
        "newsletter",
        "blog",
    }
)
STATUS_KINDS = CANONICAL_PLATFORMS | frozenset({"fediverse"})

PUSHOVER_ENDPOINT = "https://api.pushover.net/1/messages.json"
PUSHOVER_KEY_RE = re.compile(r"^[A-Za-z0-9]{30}$")
DISCORD_WEBHOOK_RE = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api"
    r"(?:/v[0-9]{1,2})?/webhooks/[0-9]{15,25}/[A-Za-z0-9_-]{20,120}$"
)
MATRIX_ROOM_RE = re.compile(r"^![A-Za-z0-9._=+-]{1,128}(?::[a-z0-9.-]{1,253})?$")
MATRIX_TOKEN_RE = re.compile(r"^[\x21-\x7e]+$")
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

SOURCE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
UTC_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
STATES = frozenset({"ok", "expiring", "expired", "rejected"})
STATUS_VALUES = frozenset({"ok", "error", "skipped"})
ACTION_TEXT = {
    "expiring": "renew it soon",
    "expired": "renew it now",
    "rejected": "the platform refused it; authorize again",
}


class ConfigError(Exception):
    """Invalid CLI option or channel configuration (exit 2)."""


class StatusGuardError(Exception):
    """Status or report validation failed closed (exit 2)."""

    def __init__(self, reason_line: str) -> None:
        super().__init__(reason_line)
        self.reason_line = reason_line


class DeliveryError(Exception):
    """Alert delivery failed for a channel (exit 3)."""


def _open_flags_ro() -> int:
    return (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )


def _read_regular_bounded(path: Path, missing_msg: str, unreadable_msg: str) -> bytes:
    try:
        fd = os.open(path, _open_flags_ro())
    except FileNotFoundError:
        raise StatusGuardError(missing_msg) from None
    except OSError:
        raise StatusGuardError(unreadable_msg) from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_JSON_BYTES:
            raise StatusGuardError(unreadable_msg)
        buf = bytearray()
        remaining = MAX_JSON_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            buf.extend(chunk)
            remaining -= len(chunk)
        if len(buf) > MAX_JSON_BYTES:
            raise StatusGuardError(unreadable_msg)
        return bytes(buf)
    except StatusGuardError:
        raise
    except OSError:
        raise StatusGuardError(unreadable_msg) from None
    finally:
        os.close(fd)


def _reject_constant(_name: str) -> Any:
    raise ValueError("disallowed JSON constant")


def _reject_non_finite(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError("disallowed float")
    return val


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _strict_json(data: bytes, damaged_msg: str) -> object:
    try:
        text = data.decode("utf-8")
        return json.loads(
            text,
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
            parse_float=_reject_non_finite,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise StatusGuardError(damaged_msg) from None


def _alert_label(slug: str, kind: object = None) -> str:
    """A closed-vocabulary label; a custom slug may be an account handle."""
    if slug in CANONICAL_PLATFORMS:
        return slug
    if isinstance(kind, str) and kind in CANONICAL_PLATFORMS:
        return kind
    return "configured-source"


def _parse_utc(text: object) -> datetime | None:
    if not isinstance(text, str) or not UTC_STAMP_RE.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def verify_status_file(path: Path, *, max_age_hours: int, now: datetime) -> datetime:
    """Fail-closed verification of numbers.status.json; returns its UTC stamp."""
    return verify_status_document(path, max_age_hours=max_age_hours, now=now)[0]


def verify_status_document(
    path: Path, *, max_age_hours: int, now: datetime
) -> tuple[datetime, dict[str, dict[str, str]]]:
    """Fail-closed verification; returns the UTC stamp and verified sources."""
    raw = _read_regular_bounded(
        path,
        "token health check failed: status file missing",
        "token health check failed: status file unreadable",
    )
    doc = _strict_json(raw, "token health check failed: status file damaged")
    if not isinstance(doc, dict):
        raise StatusGuardError("token health check failed: status file damaged")
    if type(doc.get("version")) is not int or doc.get("version") != 1:
        raise StatusGuardError("token health check failed: status file damaged")
    committed = doc.get("committed")
    if not isinstance(committed, bool):
        raise StatusGuardError("token health check failed: status file damaged")
    if not committed:
        raise StatusGuardError("token health check failed: status file uncommitted")
    sources = doc.get("sources")
    if not isinstance(sources, dict):
        raise StatusGuardError("token health check failed: status file damaged")

    updated_at: datetime | None = None
    if "updated_at" in doc:
        updated_at = _parse_utc(doc["updated_at"])
        if updated_at is None:
            raise StatusGuardError(
                "token health check failed: status file timestamp invalid"
            )

    newest_at: datetime | None = None
    verified: dict[str, dict[str, str]] = {}
    for slug, entry in sources.items():
        if (
            not isinstance(slug, str)
            or not slug
            or len(slug) > 40
            or not isinstance(entry, dict)
            or not isinstance(entry.get("status"), str)
            or entry.get("status") not in STATUS_VALUES
            or not isinstance(entry.get("at"), str)
        ):
            raise StatusGuardError("token health check failed: status file damaged")
        parsed = _parse_utc(entry.get("at"))
        if parsed is None:
            raise StatusGuardError(
                "token health check failed: status file timestamp invalid"
            )
        entry_age = (now.astimezone(UTC) - parsed).total_seconds()
        if entry_age < -CLOCK_SKEW_TOLERANCE_SECONDS:
            raise StatusGuardError(
                "token health check failed: status file timestamp invalid"
            )
        if entry_age > max_age_hours * 3600:
            raise StatusGuardError("token health check failed: status file stale")
        if newest_at is None or parsed > newest_at:
            newest_at = parsed
        kept: dict[str, str] = {"status": entry["status"], "at": entry["at"]}
        if "kind" in entry:
            kind_val = entry["kind"]
            if not isinstance(kind_val, str) or kind_val not in STATUS_KINDS:
                raise StatusGuardError("token health check failed: status file damaged")
            kept["kind"] = kind_val
        if "detail" in entry:
            detail_val = entry["detail"]
            if not isinstance(detail_val, str) or len(detail_val) > 60:
                raise StatusGuardError("token health check failed: status file damaged")
            kept["detail"] = detail_val
        verified[slug] = kept

    stamp = updated_at if updated_at is not None else newest_at
    if stamp is None:
        raise StatusGuardError(
            "token health check failed: status file timestamp missing"
        )
    age_seconds = (now.astimezone(UTC) - stamp).total_seconds()
    if age_seconds < -CLOCK_SKEW_TOLERANCE_SECONDS:
        raise StatusGuardError(
            "token health check failed: status file timestamp invalid"
        )
    if age_seconds > max_age_hours * 3600:
        raise StatusGuardError("token health check failed: status file stale")
    return stamp, verified


def parse_report_alerts(
    path: Path,
    *,
    repeat_threshold: int,
    expected_status_updated_at: datetime | None = None,
    verified_sources: Mapping[str, Mapping[str, str]] | None = None,
) -> list[str]:
    """Reconstruct fixed content-free alert lines strictly from closed fields."""
    raw = _read_regular_bounded(
        path,
        "token health check failed: report output missing",
        "token health check failed: report output unreadable",
    )
    doc = _strict_json(raw, "token health check failed: report output damaged")
    if not isinstance(doc, dict):
        raise StatusGuardError("token health check failed: report output damaged")
    if expected_status_updated_at is not None and "status_updated_at" not in doc:
        raise StatusGuardError("token health check failed: report output stale")
    if "status_updated_at" in doc:
        report_stamp = _parse_utc(doc["status_updated_at"])
        if report_stamp is None:
            raise StatusGuardError("token health check failed: report output damaged")
        if (
            expected_status_updated_at is not None
            and report_stamp != expected_status_updated_at.astimezone(UTC)
        ):
            raise StatusGuardError("token health check failed: report output stale")
    tokens = doc.get("tokens")
    if not isinstance(tokens, list):
        raise StatusGuardError("token health check failed: report output damaged")
    raw_repeated = doc.get("repeated_failures", [])
    if not isinstance(raw_repeated, list):
        raise StatusGuardError("token health check failed: report output damaged")

    repeated_map: dict[str, int] = {}
    for entry in raw_repeated:
        if not isinstance(entry, dict):
            raise StatusGuardError("token health check failed: report output damaged")
        slug = entry.get("source")
        streak = entry.get("consecutive_failures")
        if (
            not isinstance(slug, str)
            or not SOURCE_SLUG_RE.fullmatch(slug)
            or type(streak) is not int
            or streak < 0
        ):
            raise StatusGuardError("token health check failed: report output damaged")
        if streak >= repeat_threshold:
            repeated_map[slug] = max(repeated_map.get(slug, 0), streak)

    lines: list[str] = []
    covered: set[str] = set()
    seen: set[str] = set()
    kinds: dict[str, object] = {}
    reported_states: dict[str, str] = {}
    for item in tokens:
        if not isinstance(item, dict):
            raise StatusGuardError("token health check failed: report output damaged")
        slug = item.get("source")
        state = item.get("state")
        days = item.get("days_left")
        if (
            not isinstance(slug, str)
            or not SOURCE_SLUG_RE.fullmatch(slug)
            or not isinstance(state, str)
            or state not in STATES
            or (days is not None and type(days) is not int)
        ):
            raise StatusGuardError("token health check failed: report output damaged")
        if slug in reported_states:
            raise StatusGuardError("token health check failed: report output damaged")
        raw_kind = item.get("kind")
        if not isinstance(raw_kind, str) or raw_kind not in CANONICAL_PLATFORMS:
            raise StatusGuardError("token health check failed: report output damaged")
        kinds[slug] = raw_kind
        reported_states[slug] = state
        if state == "ok" or slug in seen:
            continue
        seen.add(slug)
        label = _alert_label(slug, item.get("kind"))
        days_part = "" if days is None else f", {days} days left"
        if slug in repeated_map:
            covered.add(slug)
            lines.append(
                f"{label} token {state}{days_part} "
                f"({repeated_map[slug]} consecutive failures); {ACTION_TEXT[state]}"
            )
        else:
            lines.append(f"{label} token {state}{days_part}; {ACTION_TEXT[state]}")

    if verified_sources is not None:
        for slug, vsrc in verified_sources.items():
            status_kind = vsrc.get("kind")
            report_kind = kinds.get(slug)
            if (
                status_kind is not None
                and report_kind is not None
                and report_kind != status_kind
            ):
                raise StatusGuardError(
                    "token health check failed: report output contradicts "
                    "verified status"
                )
            if vsrc.get("status") != "error":
                continue
            detail = vsrc.get("detail")
            if detail in UNIVERSAL_TOKEN_ERROR_STATE_MAP:
                expected_state = UNIVERSAL_TOKEN_ERROR_STATE_MAP[detail]
            elif detail in YOUTUBE_REJECTED_DETAILS:
                if status_kind == "youtube" or (
                    status_kind is None
                    and (slug == "youtube" or slug not in CANONICAL_PLATFORMS)
                ):
                    expected_state = "rejected"
                else:
                    continue
            else:
                continue
            if reported_states.get(slug) != expected_state:
                raise StatusGuardError(
                    "token health check failed: report output contradicts "
                    "verified status"
                )

    for slug in sorted(repeated_map):
        if slug in covered:
            continue
        lines.append(
            f"{_alert_label(slug, kinds.get(slug))} source failed repeatedly "
            f"({repeated_map[slug]} consecutive failures); check refresh logs"
        )
    if len(lines) > MAX_ALERTS:
        overflow = len(lines) - (MAX_ALERTS - 1)
        lines = lines[: MAX_ALERTS - 1]
        lines.append(
            f"{overflow} additional token health alerts omitted; check refresh logs"
        )
    return lines


def _embeds_ip_literal(host: str) -> bool:
    for label in host.split("."):
        if re.fullmatch(r"[0-9]+", label) or re.fullmatch(r"0x[0-9a-f]*", label):
            return True
        if re.fullmatch(r"[0-9a-f]{8}", label) and re.search(r"[0-9]", label):
            return True
    return bool(EMBEDDED_IP_RE.search(host))


def _under_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == sfx or host.endswith(f".{sfx}") for sfx in suffixes)


def validate_pushover_config(app_token: str, user_key: str) -> tuple[str, str]:
    tok = app_token.strip()
    usr = user_key.strip()
    if not PUSHOVER_KEY_RE.fullmatch(tok) or not PUSHOVER_KEY_RE.fullmatch(usr):
        raise ConfigError("Pushover credentials did not match expected format")
    return tok, usr


def validate_discord_webhook(url: str) -> str:
    cleaned = url.strip()
    if len(cleaned) > 300 or not DISCORD_WEBHOOK_RE.fullmatch(cleaned):
        raise ConfigError("Discord webhook URL did not match allowed pattern")
    return cleaned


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
        raise ConfigError("Matrix server URL is malformed") from None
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
        raise ConfigError("Matrix server must be plain https://<host>")
    host = parsed.hostname.lower()
    if host.startswith(".") or host.endswith(".") or len(host) > 253:
        raise ConfigError("Matrix server host is not a valid public DNS name")
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(LABEL_RE.fullmatch(lbl) for lbl in labels)
        or not TLD_RE.fullmatch(labels[-1])
    ):
        raise ConfigError("Matrix server host is not a valid public DNS name")
    try:
        ipaddress.ip_address(host)
        raise ConfigError("Matrix server host must not be an IP address")
    except ValueError:
        pass
    if _embeds_ip_literal(host):
        raise ConfigError("Matrix server host must not embed an IP literal")
    if _under_suffix(host, PRIVATE_SUFFIXES) or _under_suffix(
        host, WILDCARD_DNS_SUFFIXES
    ):
        raise ConfigError("Matrix server host uses a private or wildcard-DNS suffix")
    allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if host not in allowed:
        raise ConfigError("Matrix server host is not in allowed hosts")
    room = room_id.strip()
    if not MATRIX_ROOM_RE.fullmatch(room):
        raise ConfigError("Matrix room ID is invalid")
    token = access_token.strip()
    if not token or not MATRIX_TOKEN_RE.fullmatch(token):
        raise ConfigError("Matrix access token is missing or invalid")
    return f"https://{host}", room, token


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: email.message.Message,
    ) -> Any:
        if fp is not None and hasattr(fp, "close"):
            fp.close()
        raise urllib.error.HTTPError("", code, "redirects are refused", headers, None)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        hdrs = (
            args[4]
            if len(args) > 4 and isinstance(args[4], email.message.Message)
            else email.message.Message()
        )
        raise urllib.error.HTTPError("", 302, "redirects are refused", hdrs, None)


def _build_https_opener() -> urllib.request.OpenerDirector:
    """HTTPS-only opener with no proxy, plain HTTP, FTP, file, or data handlers."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(_NoRedirectHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.UnknownHandler())
    return opener


def _send_request(
    channel: str,
    method: str,
    url: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> None:
    req = urllib.request.Request(  # noqa: S310 - validated https destination only
        url,
        data=body,
        headers=headers,
        method=method,
    )
    opener = _build_https_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 0))
            if not (200 <= status < 300):
                raise DeliveryError(f"{channel}: delivery failed (http_{status})")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise DeliveryError(f"{channel}: delivery failed (http_{code})") from None
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        OSError,
    ) as exc:
        raise DeliveryError(
            f"{channel}: delivery failed ({type(exc).__name__})"
        ) from None


def send_pushover(
    app_token: str,
    user_key: str,
    message: str,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> None:
    form = urllib.parse.urlencode(
        {
            "token": app_token,
            "user": user_key,
            "title": "Reach Around token health",
            "message": message[:1024],
        }
    ).encode("utf-8")
    _send_request(
        "pushover",
        "POST",
        PUSHOVER_ENDPOINT,
        form,
        {"Content-Type": "application/x-www-form-urlencoded"},
        timeout=timeout,
    )


def send_discord(
    webhook_url: str, message: str, timeout: float = HTTP_TIMEOUT_SECONDS
) -> None:
    body = json.dumps(
        {"content": message[:1900], "allowed_mentions": {"parse": []}},
        separators=(",", ":"),
    ).encode("utf-8")
    _send_request(
        "discord",
        "POST",
        webhook_url,
        body,
        {"Content-Type": "application/json"},
        timeout=timeout,
    )


def send_matrix(
    base_url: str,
    room_id: str,
    access_token: str,
    message: str,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> None:
    txn_id = uuid.uuid4().hex
    encoded_room = urllib.parse.quote(room_id, safe="")
    url = (
        f"{base_url}/_matrix/client/v3/rooms/{encoded_room}"
        f"/send/m.room.message/{txn_id}"
    )
    body = json.dumps(
        {"msgtype": "m.text", "body": message[:1900]},
        separators=(",", ":"),
    ).encode("utf-8")
    _send_request(
        "matrix",
        "PUT",
        url,
        body,
        {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        timeout=timeout,
    )


def _configured_channels(
    env: Mapping[str, str], allowed_hosts: tuple[str, ...]
) -> list[tuple[str, Any]]:
    channels: list[tuple[str, Any]] = []

    po_token = env.get("ALERT_PUSHOVER_APP_TOKEN", "")
    po_user = env.get("ALERT_PUSHOVER_USER_KEY", "")
    if po_token or po_user:
        tok, usr = validate_pushover_config(po_token, po_user)
        channels.append(("pushover", (tok, usr)))

    discord_url = env.get("ALERT_DISCORD_WEBHOOK", "")
    if discord_url:
        channels.append(("discord", validate_discord_webhook(discord_url)))

    mx_server = env.get("ALERT_MATRIX_SERVER", "")
    mx_room = env.get("ALERT_MATRIX_ROOM_ID", "")
    mx_token = env.get("ALERT_MATRIX_ACCESS_TOKEN", "")
    if mx_server or mx_room or mx_token:
        channels.append(
            (
                "matrix",
                validate_matrix_config(mx_server, mx_room, mx_token, allowed_hosts),
            )
        )

    return channels


def _deliver(channels: list[tuple[str, Any]], lines: list[str], dry_run: bool) -> int:
    if dry_run:
        names = ", ".join(name for name, _ in channels) or "none"
        for line in lines:
            print(f"dry-run [{names}]: {line}")
        return 0
    if not channels:
        for line in lines:
            print(f"alert (no channels configured): {line}", file=sys.stderr)
        return 0
    failed = False
    deadline = time.monotonic() + TOTAL_DELIVERY_BUDGET_S
    for name, cfg in channels:
        for line in lines:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print("error: alert delivery budget exceeded", file=sys.stderr)
                return 3
            limit = min(HTTP_TIMEOUT_SECONDS, remaining)
            try:
                if name == "pushover":
                    send_pushover(cfg[0], cfg[1], line, timeout=limit)
                elif name == "discord":
                    send_discord(cfg, line, timeout=limit)
                elif name == "matrix":
                    send_matrix(cfg[0], cfg[1], cfg[2], line, timeout=limit)
            except DeliveryError as exc:
                print(f"error: {exc}", file=sys.stderr)
                failed = True
                break
            if time.monotonic() > deadline:
                print("error: alert delivery budget exceeded", file=sys.stderr)
                return 3
    return 3 if failed else 0


def main(
    argv: list[str] | None = None,
    *,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Deliver content-free token health alerts after verifying status."
    )
    parser.add_argument("--status", type=Path, required=True)
    parser.add_argument("--report-json", type=Path, required=True)
    parser.add_argument("--report-exit", type=int, default=0)
    parser.add_argument(
        "--max-status-age-hours", type=int, default=DEFAULT_MAX_STATUS_AGE_HOURS
    )
    parser.add_argument(
        "--repeat-threshold", type=int, default=DEFAULT_REPEAT_THRESHOLD
    )
    parser.add_argument(
        "--matrix-allowed-host",
        action="append",
        default=[],
        help="allowed Matrix homeserver hostname (repeatable)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.max_status_age_hours <= 0:
        print("error: --max-status-age-hours must be positive", file=sys.stderr)
        return 2
    if args.repeat_threshold < 2:
        print("error: --repeat-threshold must be at least 2", file=sys.stderr)
        return 2

    active_env = os.environ if env is None else env
    raw_env_hosts = active_env.get("ALERT_MATRIX_ALLOWED_HOSTS", "")
    env_hosts = [item for item in re.split(r"[\s,]+", raw_env_hosts) if item]
    allowed_hosts = tuple([*args.matrix_allowed_host, *env_hosts])

    try:
        channels = _configured_channels(active_env, allowed_hosts)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    ref_now = (now or datetime.now(UTC)).astimezone(UTC)
    guard_failed = False
    alerts: list[str] = []

    status_stamp: datetime | None = None
    verified_sources: dict[str, dict[str, str]] | None = None
    try:
        status_stamp, verified_sources = verify_status_document(
            args.status, max_age_hours=args.max_status_age_hours, now=ref_now
        )
    except StatusGuardError as exc:
        guard_failed = True
        alerts.append(exc.reason_line)
        print(f"error: {exc.reason_line}", file=sys.stderr)

    if not guard_failed:
        if args.report_exit not in (0, 3, 4):
            guard_failed = True
            line = "token health check failed: token report failed"
            alerts.append(line)
            print(f"error: {line}", file=sys.stderr)
        else:
            try:
                report_alerts = parse_report_alerts(
                    args.report_json,
                    repeat_threshold=args.repeat_threshold,
                    expected_status_updated_at=status_stamp,
                    verified_sources=verified_sources,
                )
            except StatusGuardError as exc:
                guard_failed = True
                alerts.append(exc.reason_line)
                print(f"error: {exc.reason_line}", file=sys.stderr)
            else:
                if args.report_exit in (3, 4) and not report_alerts:
                    guard_failed = True
                    line = "token health check failed: token report failed"
                    alerts.append(line)
                    print(f"error: {line}", file=sys.stderr)
                else:
                    alerts.extend(report_alerts)

    if not alerts:
        return 0

    delivery_rc = _deliver(channels, alerts, args.dry_run)
    if delivery_rc != 0:
        return delivery_rc
    return 2 if guard_failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
