# SPDX-License-Identifier: Apache-2.0
"""One fixed-vocabulary token health report for the daily counts refresh.

Collectors already say what they know: Instagram and Threads carry the
non-secret ``token_expires`` day in the config; every collector ends a source
with a fixed error word (``token_expired``, ``token_rejected`` and so on) that
the status file keeps; YouTube has only a key, so a rejected key shows as the
fetch words ``http_400`` or ``http_401``. This module turns those signals, and
nothing else, into one record per platform: ``source``, ``state`` (``ok``,
``expiring``, ``expired`` or ``rejected``), ``days_left`` when a date is known,
and per-source consecutive failure counts from the health history. It reads no
secret and no environment variable, so no token value can reach a line, a
summary, a history file, a notification, or an annotation. It sends nothing
anywhere: the owner's alert channels belong to the instance repository's
workflow (docs/token-health.md).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from reach_around.config.loader import ConfigError, _read
from reach_around.config.numbers_sources import InstagramSource, ThreadsSource
from reach_around.counts.files import utc_stamp

OK = "ok"
EXPIRING = "expiring"
EXPIRED = "expired"
REJECTED = "rejected"
STATES = (OK, EXPIRING, EXPIRED, REJECTED)
STATUS_VALUES = frozenset({"ok", "error", "skipped"})

DEFAULT_MAX_STATUS_AGE_HOURS = 36
CLOCK_SKEW_TOLERANCE_SECONDS = 300
DEFAULT_REPEAT_FAILURE_THRESHOLD = 3
MAX_HISTORY_EVENTS = 30
MAX_HEALTH_HISTORY_BYTES = 256 * 1024

SOURCE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
UTC_STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_HTTP_CODE_RE = re.compile(r"^http_[1-5][0-9]{2}$")

# Source kinds that hold a platform token or key.
KINDS = frozenset({"instagram", "threads", "twitch", "tiktok", "youtube"})

# Every fixed error word a collector can put in the status file, sorted into
# "about the token or key" (mapped to a state) or "not about the token" (a
# setting, a response shape, a network failure). tests/test_counts_token_health.py
# reads the collectors' own raise statements and fails on a word in neither set,
# so a new collector word cannot appear without a decision here.
WORD_STATES = {
    "token_expired": EXPIRED,
    "token_rejected": REJECTED,
    "refresh_failed": REJECTED,  # the platform refused the refresh token
    "refresh_store_failed": REJECTED,  # a rotated pair could not be kept
    "refresh_response_invalid": REJECTED,  # TikTok's refresh answer was unusable
    "scope_missing": REJECTED,
    "missing_credential": REJECTED,  # the credential is not set or not usable
    "invalid_credential": REJECTED,
}
NOT_TOKEN_WORDS = frozenset(
    {
        "api_error",
        "bad_aggregate",
        "bad_auto_refresh",
        "bad_count",
        "bad_credential_name",
        "bad_env_name",
        "bad_host",
        "bad_source_setting",
        "bad_well_known",
        "fetch_failed",
        "invalid_handle",
        "missing_field",
        "missing_handle",
        "refresh_needs_sink",
        "refresh_sink_required",
        "room_not_public",
        "window_incomplete",
        "window_mismatch",
    }
)
EXPIRED_WORDS = frozenset(w for w, v in WORD_STATES.items() if v == EXPIRED)
REJECTED_WORDS = frozenset(w for w, v in WORD_STATES.items() if v == REJECTED)
# YouTube has no token words; its API refuses a bad key with these fetch words.
# UNVERIFIED: http_403 is also what a quota stop looks like, so it is NOT counted.
# http_400 may be a malformed request rather than a bad key (docs/token-health.md).
YOUTUBE_REJECTED_WORDS = frozenset({"http_400", "http_401"})

# Closed vocabulary of non-secret error/skip words allowed in persisted health history.
_CLOSED_HISTORY_WORDS = (
    frozenset(WORD_STATES)
    | NOT_TOKEN_WORDS
    | YOUTUBE_REJECTED_WORDS
    | frozenset(
        {
            "zero_suspect",
            "drop_suspect",
            "missing_env",
            "same_day_kept",
            "timeout",
            "network_error",
            "dns_failed",
            "connect_failed",
            "tls_failed",
            "bad_json",
            "too_large",
            "redirect",
            "invalid_response",
            "unknown_error",
        }
    )
)

STATUS_PROBLEM_MESSAGES = {
    "status_missing": "token health check failed: status file missing",
    "status_unreadable": "token health check failed: status file unreadable",
    "status_damaged": "token health check failed: status file damaged",
    "status_uncommitted": "token health check failed: status file uncommitted",
    "status_timestamp_missing": (
        "token health check failed: status file timestamp missing"
    ),
    "status_timestamp_invalid": (
        "token health check failed: status file timestamp invalid"
    ),
    "status_stale": "token health check failed: status file stale",
    "report_failed": "token health check failed: token report failed",
}


def parse_utc_stamp(text: str) -> datetime:
    """Parse ``YYYY-MM-DDTHH:MM:SSZ`` strictly as a UTC datetime."""
    if not isinstance(text, str) or not UTC_STAMP_RE.fullmatch(text):
        raise ValueError("invalid UTC timestamp")
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def safe_source_slug(source: str) -> str:
    """Return ``source`` when it matches the closed slug grammar, else a sentinel."""
    return source if SOURCE_SLUG_RE.fullmatch(source) else "unknown-source"


def closed_detail_word(word: str | None) -> str | None:
    """Map an error or skip word into the closed vocabulary; never echo raw text."""
    if word is None or word == "":
        return None
    if word in _CLOSED_HISTORY_WORDS or _HTTP_CODE_RE.fullmatch(word):
        return word
    return "unknown_error"


@dataclass(frozen=True)
class HealthEvent:
    """One recorded refresh outcome for one source. Holds no secret or value."""

    at: str
    status: str
    state: str
    word: str | None = None

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "at": self.at,
            "status": self.status,
            "state": self.state,
        }
        if self.word is not None:
            out["word"] = self.word
        return out


@dataclass(frozen=True)
class SourceHealthHistory:
    """Per-source health streak and bounded recent outcome ring buffer."""

    consecutive_failures: int
    first_failure_at: str | None
    last_ok_at: str | None
    last_status: str
    last_state: str
    last_at: str
    last_word: str | None = None
    recent: tuple[HealthEvent, ...] = ()

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "consecutive_failures": self.consecutive_failures,
            "first_failure_at": self.first_failure_at,
            "last_ok_at": self.last_ok_at,
            "last_status": self.last_status,
            "last_state": self.last_state,
            "last_at": self.last_at,
            "recent": [event.to_dict() for event in self.recent],
        }
        if self.last_word is not None:
            out["last_word"] = self.last_word
        return out


@dataclass(frozen=True)
class RepeatedFailure:
    """A source that reached or passed the consecutive failure threshold."""

    source: str
    consecutive_failures: int
    state: str
    first_failure_at: str | None
    last_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source": safe_source_slug(self.source),
            "consecutive_failures": self.consecutive_failures,
            "state": self.state if self.state in STATES else OK,
            "first_failure_at": self.first_failure_at,
            "last_at": self.last_at,
        }


@dataclass(frozen=True)
class TokenHealth:
    """One platform's token state. Holds no secret by construction."""

    source: str
    kind: str
    state: str
    days_left: int | None = None
    consecutive_failures: int = 0
    repeated_failure: bool = False

    def line(self) -> str:
        days = "unknown" if self.days_left is None else str(self.days_left)
        base = f"token-health: source={self.source} state={self.state} days_left={days}"
        if self.consecutive_failures > 0:
            base += f" failures={self.consecutive_failures}"
        if self.repeated_failure:
            base += " alert=repeated_failure"
        return base


def _word_state(kind: str, word: str | None) -> str | None:
    if word is None:
        return None
    if word in WORD_STATES:
        return WORD_STATES[word]
    if kind == "youtube" and word in YOUTUBE_REJECTED_WORDS:
        return REJECTED
    return None


def assess(
    sources: Iterable[object],
    status: Mapping[str, Mapping[str, str]],
    today: date,
    *,
    history: Mapping[str, SourceHealthHistory] | None = None,
    repeat_threshold: int = DEFAULT_REPEAT_FAILURE_THRESHOLD,
    require_present: bool = False,
) -> list[TokenHealth]:
    """The health of every token-holding source, in config order.

    ``status`` maps a platform slug to ``{"status": ..., "detail": ...}`` (the
    status file's shape). A word from the last run wins over the date, because
    a platform that refused the token has said so already. For Instagram and
    Threads the config's ``token_expires`` gives ``days_left``; at or inside
    ``refresh_within_days`` the state is ``expiring``, past the day ``expired``.
    Without a date ``days_left`` stays ``None`` and the state follows the words.
    """
    report: list[TokenHealth] = []
    for source in sources:
        kind = getattr(source, "kind", None)
        platform = getattr(source, "platform", None)
        if kind not in KINDS or not isinstance(platform, str):
            continue
        if require_present and platform not in status:
            raise ValueError("configured token source missing from status file")
        entry = status.get(platform, {})
        word = entry.get("detail") if entry.get("status") == "error" else None
        days: int | None = None
        state = OK
        if isinstance(source, InstagramSource | ThreadsSource):
            if source.token_expires is not None:
                days = (source.token_expires - today).days
                if days < 0:
                    state = EXPIRED
                elif days <= source.refresh_within_days:
                    state = EXPIRING
        from_word = _word_state(str(kind), word)
        if from_word is not None:
            state = from_word
        streak = 0
        if history is not None and platform in history:
            streak = history[platform].consecutive_failures
        repeated = streak >= repeat_threshold
        report.append(TokenHealth(platform, str(kind), state, days, streak, repeated))
    return report


def update_health_history(
    previous: Mapping[str, SourceHealthHistory],
    status: Mapping[str, Mapping[str, str]],
    report: Iterable[TokenHealth],
    moment: datetime,
) -> dict[str, SourceHealthHistory]:
    """Advance per-source failure streaks and bounded recent events by one run."""
    at_default = utc_stamp(moment)
    report_by_source = {item.source: item for item in report}
    updated: dict[str, SourceHealthHistory] = dict(previous)
    slugs = sorted(set(status) | set(report_by_source))
    for slug in slugs:
        if not SOURCE_SLUG_RE.fullmatch(slug):
            continue
        entry = status.get(slug)
        token_item = report_by_source.get(slug)
        if entry is None and token_item is None:
            continue
        if entry is None and not (
            token_item is not None and token_item.state in {EXPIRED, REJECTED}
        ):
            # Not evaluated this run (for example refresh --only): keep the
            # prior streak and events untouched.
            continue
        raw_status = entry.get("status", "ok") if entry is not None else "ok"
        run_status = raw_status if raw_status in STATUS_VALUES else "error"
        raw_at = entry.get("at") if entry is not None else None
        try:
            at = utc_stamp(parse_utc_stamp(raw_at)) if raw_at else at_default
        except ValueError:
            at = at_default
        token_state = (
            token_item.state
            if token_item is not None and token_item.state in STATES
            else OK
        )
        word = (
            closed_detail_word(entry.get("detail"))
            if entry is not None and run_status != "ok"
            else None
        )
        prev = previous.get(slug)
        failed = run_status == "error" or (
            run_status != "skipped" and token_state in {EXPIRED, REJECTED}
        )
        if failed:
            consecutive = (prev.consecutive_failures if prev is not None else 0) + 1
            first_failure_at = (
                prev.first_failure_at
                if prev is not None
                and prev.consecutive_failures > 0
                and prev.first_failure_at is not None
                else at
            )
            last_ok_at = prev.last_ok_at if prev is not None else None
        elif run_status == "ok":
            consecutive = 0
            first_failure_at = None
            last_ok_at = at
        else:
            consecutive = prev.consecutive_failures if prev is not None else 0
            first_failure_at = prev.first_failure_at if prev is not None else None
            last_ok_at = prev.last_ok_at if prev is not None else None
        prior_events = prev.recent if prev is not None else ()
        event = HealthEvent(at=at, status=run_status, state=token_state, word=word)
        recent = (*prior_events, event)[-MAX_HISTORY_EVENTS:]
        updated[slug] = SourceHealthHistory(
            consecutive_failures=consecutive,
            first_failure_at=first_failure_at,
            last_ok_at=last_ok_at,
            last_status=run_status,
            last_state=token_state,
            last_at=at,
            last_word=word,
            recent=recent,
        )
    return updated


def repeated_failures(
    history: Mapping[str, SourceHealthHistory],
    *,
    threshold: int = DEFAULT_REPEAT_FAILURE_THRESHOLD,
) -> list[RepeatedFailure]:
    """All sources whose consecutive failure streak is at least ``threshold``."""
    if threshold < 2:
        raise ValueError("repeat threshold must be at least 2")
    found = [
        RepeatedFailure(
            source=slug,
            consecutive_failures=item.consecutive_failures,
            state=item.last_state,
            first_failure_at=item.first_failure_at,
            last_at=item.last_at,
        )
        for slug, item in sorted(history.items())
        if item.consecutive_failures >= threshold
    ]
    return found


def _reject_json_constant(_name: str) -> Any:
    raise ValueError("disallowed JSON constant")


def _reject_non_finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("disallowed non-finite float")
    return value


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def strict_json_loads(data: bytes) -> object:
    """Parse UTF-8 JSON strictly, refusing duplicate keys and non-finite numbers."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("file is not valid UTF-8") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_json_pairs,
            parse_constant=_reject_json_constant,
            parse_float=_reject_non_finite_float,
        )
    except RecursionError:
        raise ValueError("JSON is nested too deeply") from None
    except json.JSONDecodeError:
        raise ValueError("file is not valid JSON") from None


def _parse_optional_stamp(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string or null")
    return utc_stamp(parse_utc_stamp(value))


def parse_health_history_map(raw: object) -> dict[str, SourceHealthHistory]:
    """Validate a mapping of source slugs to persisted ``SourceHealthHistory``."""
    if not isinstance(raw, dict):
        raise ValueError("health history sources must be an object")
    out: dict[str, SourceHealthHistory] = {}
    for slug, entry in raw.items():
        if not isinstance(slug, str) or not SOURCE_SLUG_RE.fullmatch(slug):
            raise ValueError("health history contains an invalid source slug")
        if not isinstance(entry, dict):
            raise ValueError("health history source entry must be an object")
        streak = entry.get("consecutive_failures")
        if type(streak) is not int or streak < 0 or streak > 100_000:
            raise ValueError("consecutive_failures must be a non-negative integer")
        first_failure_at = _parse_optional_stamp(entry.get("first_failure_at"))
        last_ok_at = _parse_optional_stamp(entry.get("last_ok_at"))
        last_status = entry.get("last_status")
        if not isinstance(last_status, str) or last_status not in STATUS_VALUES:
            raise ValueError("last_status is invalid")
        last_state = entry.get("last_state")
        if not isinstance(last_state, str) or last_state not in STATES:
            raise ValueError("last_state is invalid")
        last_at_raw = entry.get("last_at")
        if not isinstance(last_at_raw, str):
            raise ValueError("last_at must be a UTC timestamp")
        last_at = utc_stamp(parse_utc_stamp(last_at_raw))
        raw_word = entry.get("last_word")
        if raw_word is not None and not isinstance(raw_word, str):
            raise ValueError("last_word must be a string or null")
        last_word = closed_detail_word(raw_word)
        raw_recent = entry.get("recent", [])
        if not isinstance(raw_recent, list) or len(raw_recent) > MAX_HISTORY_EVENTS:
            raise ValueError("recent history entries are invalid")
        events: list[HealthEvent] = []
        for item in raw_recent:
            if not isinstance(item, dict):
                raise ValueError("recent history event must be an object")
            ev_at_raw = item.get("at")
            ev_status = item.get("status")
            ev_state = item.get("state")
            ev_word_raw = item.get("word")
            if (
                not isinstance(ev_at_raw, str)
                or not isinstance(ev_status, str)
                or ev_status not in STATUS_VALUES
                or not isinstance(ev_state, str)
                or ev_state not in STATES
                or (ev_word_raw is not None and not isinstance(ev_word_raw, str))
            ):
                raise ValueError("recent history event has invalid fields")
            events.append(
                HealthEvent(
                    at=utc_stamp(parse_utc_stamp(ev_at_raw)),
                    status=ev_status,
                    state=ev_state,
                    word=closed_detail_word(ev_word_raw),
                )
            )
        out[slug] = SourceHealthHistory(
            consecutive_failures=streak,
            first_failure_at=first_failure_at,
            last_ok_at=last_ok_at,
            last_status=last_status,
            last_state=last_state,
            last_at=last_at,
            last_word=last_word,
            recent=tuple(events),
        )
    return out


def serialize_health_history_map(
    history: Mapping[str, SourceHealthHistory],
) -> dict[str, dict[str, object]]:
    """Serialize per-source health history in deterministic key order."""
    return {slug: history[slug].to_dict() for slug in sorted(history)}


def load_health_history(
    path: Path, *, missing_ok: bool = False
) -> dict[str, SourceHealthHistory]:
    """Read and validate a standalone per-source health history JSON file."""
    try:
        data = _read(path, MAX_HEALTH_HISTORY_BYTES)
    except ConfigError as exc:
        if (
            missing_ok
            and isinstance(exc.__cause__, FileNotFoundError)
            and not path.is_symlink()
        ):
            return {}
        raise
    doc = strict_json_loads(data)
    if not isinstance(doc, dict):
        raise ValueError("health history file must be a JSON object")
    if type(doc.get("version")) is not int or doc.get("version") != 1:
        raise ValueError("health history version must be 1")
    updated = doc.get("updated_at")
    if updated is not None:
        if not isinstance(updated, str):
            raise ValueError("health history updated_at must be a UTC timestamp")
        parse_utc_stamp(updated)
    return parse_health_history_map(doc.get("sources"))


def dump_health_history(
    history: Mapping[str, SourceHealthHistory], updated_at: datetime
) -> str:
    """Serialize the standalone per-source health history JSON file."""
    return (
        json.dumps(
            {
                "version": 1,
                "updated_at": utc_stamp(updated_at),
                "sources": serialize_health_history_map(history),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def exit_code(
    report: Iterable[TokenHealth],
    failed: int,
    warned: int,
    *,
    repeated: Iterable[RepeatedFailure] = (),
) -> int:
    """``failed`` for expired/rejected tokens or repeated failures, ``warned`` for
    expiring, else 0."""
    items = list(report)
    states = {item.state for item in items}
    if (
        states & {EXPIRED, REJECTED}
        or any(item.repeated_failure for item in items)
        or any(True for _ in repeated)
    ):
        return failed
    if EXPIRING in states:
        return warned
    return 0


_ACTION = {
    EXPIRING: "renew it soon",
    EXPIRED: "renew it now",
    REJECTED: "the platform refused it; authorize again",
}


def render_notifications(
    report: Iterable[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
    *,
    status_problem: str | None = None,
) -> list[str]:
    """Fixed-word, single-line, content-free alert lines. Zero secrets or URLs."""
    lines: list[str] = []
    if status_problem is not None:
        lines.append(
            STATUS_PROBLEM_MESSAGES.get(
                status_problem,
                STATUS_PROBLEM_MESSAGES["report_failed"],
            )
        )
    repeated_by_source = {
        safe_source_slug(item.source): item.consecutive_failures for item in repeated
    }
    covered_repeated: set[str] = set()
    for item in report:
        slug = safe_source_slug(item.source)
        streak = max(item.consecutive_failures, repeated_by_source.get(slug, 0))
        is_repeated = item.repeated_failure or slug in repeated_by_source
        if item.state == OK:
            continue
        days = "" if item.days_left is None else f", {item.days_left} days left"
        if is_repeated and streak > 0:
            covered_repeated.add(slug)
            lines.append(
                f"{slug} token {item.state}{days} "
                f"({streak} consecutive failures); {_ACTION[item.state]}"
            )
        else:
            lines.append(f"{slug} token {item.state}{days}; {_ACTION[item.state]}")
    for rep in repeated:
        slug = safe_source_slug(rep.source)
        if slug in covered_repeated:
            continue
        lines.append(
            f"{slug} source failed repeatedly "
            f"({rep.consecutive_failures} consecutive failures); check refresh logs"
        )
    return lines


def render_notify(
    report: list[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
) -> str:
    """One fixed notification line per actionable condition; empty when all ok."""
    lines = render_notifications(report, repeated)
    return "".join(line + "\n" for line in lines)


def render_text(
    report: list[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
) -> str:
    lines = [item.line() for item in report]
    token_sources = {item.source for item in report}
    for rep in repeated:
        if rep.source in token_sources:
            continue
        slug = safe_source_slug(rep.source)
        lines.append(
            f"token-health: source={slug} state=ok days_left=unknown "
            f"failures={rep.consecutive_failures} alert=repeated_failure"
        )
    return "".join(line + "\n" for line in lines)


def render_json(
    report: list[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
    *,
    status_updated_at: str | None = None,
) -> str:
    rep_list = list(repeated)
    payload: dict[str, object] = {
        "tokens": [
            {
                "source": i.source,
                "kind": i.kind if i.kind in KINDS else "unknown",
                "state": i.state,
                "days_left": i.days_left,
            }
            for i in report
        ],
        "repeated_failures": [item.to_dict() for item in rep_list],
        "alerts": render_notifications(report, rep_list),
    }
    if status_updated_at is not None:
        payload["status_updated_at"] = status_updated_at
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def render_markdown(
    report: list[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
) -> str:
    """A GitHub step summary table. Fixed words and numbers only."""
    lines = [
        "### Token health",
        "",
        "| Source | State | Days left | Action |",
        "| --- | --- | --- | --- |",
    ]
    for item in report:
        days = "unknown" if item.days_left is None else str(item.days_left)
        lines.append(
            f"| {item.source} | {item.state} | {days} | {_ACTION.get(item.state, '')} |"
        )
    rep_list = list(repeated)
    if rep_list:
        lines.extend(
            [
                "",
                "### Repeated source failures",
                "",
                "| Source | Consecutive failures | Since |",
                "| --- | --- | --- |",
            ]
        )
        for rep in rep_list:
            since = rep.first_failure_at or rep.last_at
            slug = safe_source_slug(rep.source)
            lines.append(f"| {slug} | {rep.consecutive_failures} | {since} |")
    return "\n".join(lines) + "\n"


def render_github(
    report: list[TokenHealth],
    repeated: Iterable[RepeatedFailure] = (),
) -> str:
    """GitHub Actions annotations: a warning while expiring, an error otherwise."""
    out = []
    rep_by_source = {rep.source: rep for rep in repeated}
    covered: set[str] = set()
    for item in report:
        if item.state == OK:
            continue
        level = "warning" if item.state == EXPIRING else "error"
        days = "" if item.days_left is None else f", {item.days_left} days left"
        rep = rep_by_source.get(item.source)
        if rep is not None or item.repeated_failure:
            covered.add(item.source)
            streak = (
                rep.consecutive_failures
                if rep is not None
                else item.consecutive_failures
            )
            out.append(
                f"::{level} title=Token health::{item.source} token {item.state}{days} "
                f"({streak} consecutive failures); {_ACTION[item.state]}"
            )
        else:
            out.append(
                f"::{level} title=Token health::{item.source} token "
                f"{item.state}{days}; {_ACTION[item.state]}"
            )
    for rep in repeated:
        if rep.source in covered:
            continue
        slug = safe_source_slug(rep.source)
        out.append(
            f"::error title=Repeated source failure::{slug} source failed repeatedly "
            f"({rep.consecutive_failures} consecutive failures); check refresh logs"
        )
    return "".join(line + "\n" for line in out)
