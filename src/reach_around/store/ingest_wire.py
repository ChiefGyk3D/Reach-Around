# SPDX-License-Identifier: Apache-2.0
"""The wire format and validation rules of the snapshot ingest route (#1219).

This is the Python reference for ``worker/src/snapshotspec.ts``. Both are driven
by ``tests/fixtures/snapshots_ingest.json`` so the client and the Worker cannot
drift. Nothing here touches a network, a file or a database.

A row is refused in one of two ways, matching ``SqlStore.write``:

* an *error* code (``check_row``): the row is malformed or breaks a retention
  rule, so the whole batch is refused and nothing is stored;
* a *refusal* reason (``refusal``): the row is well formed but its day is closed,
  in the future, incomplete or sealed, so only that row is skipped.

Error codes and values never carry a row value.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from reach_around.store.models import (
    Access,
    Observation,
    Run,
    check_zone,
    fmt_ts,
    local_day,
    parse_ts,
)

FIELDS = (
    "platform",
    "account",
    "metric",
    "kind",
    "day",
    "day_tz",
    "observed_at",
    "value",
    "source",
    "access",
    "expires_on",
    "coverage",
    "coverage_note",
)
RUN_FIELDS = ("platform", "account", "ts", "ok", "reason", "partial", "access")

MAX_ROWS = 100
MAX_BODY_BYTES = 262_144
MAX_IMPORT_BYTES = 26_214_400
MAX_NOTE_CHARS = 120
MAX_RUN_REASON_CHARS = 200
# Until the owner holds YouTube Analytics and Reporting approval, nothing taken
# from the YouTube API may be kept for 30 days: the cap is 29 (owner decision).
YOUTUBE_PLATFORM = "youtube"
YOUTUBE_MAX_RETENTION_DAYS = 29
IMPORT_MAX_RETENTION_DAYS = 365
SETTLE_DAYS = 3
MIN_YEAR = 2000

SLUG = r"^[a-z0-9][a-z0-9._-]{0,63}$"
ZONE = r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+){0,2}$"
DATE = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
TIMESTAMP = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$"
SHA256 = r"^[0-9a-f]{64}$"
_SLUG = re.compile(SLUG)
_ZONE = re.compile(ZONE)
_DATE = re.compile(DATE)
_TIMESTAMP = re.compile(TIMESTAMP)
_SHA256 = re.compile(SHA256)

KINDS = ("snapshot", "aggregate")
SOURCES = ("fetched", "imported", "typed")
ACCESSES = ("public", "owner_authorized")
COVERAGES = ("complete", "partial")

Destination = Literal["public", "owner_authorized"]
Refusal = Literal["day_closed", "future_day", "day_incomplete", "day_sealed"]


def _is_ascii_printable(text: str) -> bool:
    return all(0x20 <= ord(ch) <= 0x7E for ch in text)


def _slug(value: object) -> bool:
    return isinstance(value, str) and _SLUG.fullmatch(value) is not None


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str) or _DATE.fullmatch(value) is None:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.year >= MIN_YEAR else None


def _parse_stamp(value: object) -> datetime | None:
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        return None
    try:
        return parse_ts(value)
    except ValueError:
        return None


def _is_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _is_count(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number == int(number) and 0 <= number <= 1e9


def check_row(row: object, now: datetime) -> str | None:
    """The error code for a malformed or retention-breaking wire row, else None."""
    if not isinstance(row, dict):
        return "bad_row"
    if set(row) != set(FIELDS):
        return "bad_field"
    for name in ("platform", "account", "metric"):
        if not _slug(row[name]):
            return "bad_slug"
    if row["kind"] not in KINDS:
        return "bad_kind"
    if row["source"] not in SOURCES:
        return "bad_source"
    if row["access"] not in ACCESSES:
        return "bad_access"
    if row["coverage"] not in COVERAGES:
        return "bad_coverage"
    day = _parse_date(row["day"])
    if day is None:
        return "bad_day"
    zone = row["day_tz"]
    if not isinstance(zone, str) or _ZONE.fullmatch(zone) is None:
        return "bad_zone"
    try:
        check_zone(zone)
    except ValueError:
        return "bad_zone"
    observed = _parse_stamp(row["observed_at"])
    if observed is None:
        return "bad_observed_at"
    value = row["value"]
    if not _is_number(value) or float(value) < 0:
        return "bad_value"
    note = row["coverage_note"]
    if note is not None and (
        not isinstance(note, str)
        or len(note) > MAX_NOTE_CHARS
        or not _is_ascii_printable(note)
    ):
        return "bad_note"
    expires = row["expires_on"]
    if row["access"] == "public":
        if expires is not None:
            return "bad_expiry"
    else:
        if expires is None:
            return "owner_no_expiry"
        expiry_day = _parse_date(expires)
        today = now.astimezone(UTC).date()
        if expiry_day is None or expiry_day < today:
            return "bad_expiry"
        if row["platform"] == YOUTUBE_PLATFORM and expiry_day > today + timedelta(
            days=YOUTUBE_MAX_RETENTION_DAYS
        ):
            return "youtube_retention"
    if (
        row["kind"] == "snapshot"
        and row["source"] == "fetched"
        and local_day(observed, zone) != day
    ):
        return "bad_day_match"
    return None


def refusal(
    row: Mapping[str, object], now: datetime, settle_days: int = SETTLE_DAYS
) -> Refusal | None:
    """Why a valid row is skipped (the same rules as ``SqlStore.write``), else None."""
    zone = str(row["day_tz"])
    today = local_day(now, zone)
    day = date.fromisoformat(str(row["day"]))
    fetched = row["source"] == "fetched"
    if row["kind"] == "snapshot":
        if day > today:
            return "future_day"
        if fetched and day < today:
            return "day_closed"
        return None
    if day > today:
        return "future_day"
    if day == today:
        return "day_incomplete"
    if fetched and (today - day).days > settle_days:
        return "day_sealed"
    return None


def route(row: Mapping[str, object]) -> Destination:
    """The one database a valid row belongs in: its access, nothing else."""
    return "public" if row["access"] == "public" else "owner_authorized"


def check_run(run: object, now: datetime) -> str | None:
    if not isinstance(run, dict):
        return "bad_row"
    if set(run) != set(RUN_FIELDS):
        return "bad_field"
    if not _slug(run["platform"]) or not _slug(run["account"]):
        return "bad_slug"
    if run["access"] not in ACCESSES:
        return "bad_access"
    ts = _parse_stamp(run["ts"])
    if ts is None:
        return "bad_observed_at"
    if ts - now > timedelta(minutes=5):
        return "future_ts"
    ok, partial, reason = run["ok"], run["partial"], run["reason"]
    if not isinstance(ok, bool) or not isinstance(partial, bool):
        return "bad_run"
    if partial and not ok:
        return "bad_run"
    if reason is not None and (
        not isinstance(reason, str)
        or len(reason) > MAX_RUN_REASON_CHARS
        or not _is_ascii_printable(reason)
    ):
        return "bad_run"
    return None


def check_import(
    platform: object,
    access: object,
    sha256: object,
    rows: object,
    expires_on: object,
    now: datetime,
) -> str | None:
    """The error code for a bad import request, else None. Mirrors the Worker."""
    if not _slug(platform):
        return "bad_slug"
    if access not in ACCESSES:
        return "bad_access"
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        return "bad_hash"
    if not _is_count(rows):
        return "bad_rows"
    expiry = _parse_date(expires_on)
    today = now.date()
    if (
        expiry is None
        or expiry < today
        or expiry > today + timedelta(days=IMPORT_MAX_RETENTION_DAYS)
    ):
        return "bad_expiry"
    if platform == YOUTUBE_PLATFORM and expiry > today + timedelta(
        days=YOUTUBE_MAX_RETENTION_DAYS
    ):
        return "youtube_retention"
    return None


def encode_observation(obs: Observation) -> dict[str, object]:
    return {
        "platform": obs.platform,
        "account": obs.account,
        "metric": obs.metric,
        "kind": obs.kind.value,
        "day": obs.day.isoformat(),
        "day_tz": obs.day_tz,
        "observed_at": fmt_ts(obs.observed_at),
        "value": float(obs.value),
        "source": obs.source.value,
        "access": obs.access.value,
        "expires_on": None if obs.expires_at is None else obs.expires_at.isoformat(),
        "coverage": obs.coverage.value,
        "coverage_note": obs.coverage_note,
    }


def encode_run(run: Run, *, access: Access) -> dict[str, object]:
    """A run for the wire. The reason is cut to printable ASCII, 200 characters."""
    reason = run.reason
    if reason is not None:
        reason = "".join(ch if 0x20 <= ord(ch) <= 0x7E else "?" for ch in reason)
        reason = reason[:MAX_RUN_REASON_CHARS]
    return {
        "platform": run.platform,
        "account": run.account,
        "ts": fmt_ts(run.ts),
        "ok": run.ok,
        "reason": reason,
        "partial": run.partial,
        "access": access.value,
    }


def encode_batch(
    observations: Sequence[Mapping[str, object]] = (),
    runs: Sequence[Mapping[str, object]] = (),
) -> bytes:
    """The request body. Refuses a batch the route would refuse for size."""
    if len(observations) > MAX_ROWS or len(runs) > MAX_ROWS:
        raise ValueError("too many rows in one batch")
    body = json.dumps(
        {"observations": list(observations), "runs": list(runs)},
        separators=(",", ":"),
        allow_nan=False,
        sort_keys=True,
    ).encode("utf-8")
    if len(body) > MAX_BODY_BYTES:
        raise ValueError("batch is too large")
    return body


def destination_of(access: Access) -> Destination:
    return "public" if access is Access.PUBLIC else "owner_authorized"
