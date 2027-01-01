# SPDX-License-Identifier: Apache-2.0
"""Run the configured sources and update the numbers and status files.

Rules: a failed source keeps its previous number untouched and is recorded in
the status file by error class and time only; a failure is never written as
zero; platforms in the numbers file that have no source (manual values) are
left exactly as they are.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reach_around.config.loader import ConfigError, _read
from reach_around.config.numbers import MAX_NUMBERS_BYTES, NumbersEntry
from reach_around.config.numbers_sources import (
    MastodonSource,
    MatrixSource,
    NumbersConfig,
    OwncastSource,
    PeerTubeSource,
)
from reach_around.config.numbers_sources import (
    Source as Source,
)
from reach_around.counts.files import utc_stamp
from reach_around.counts.meta_user import MetaTokenSink
from reach_around.counts.providers import (
    PROVIDERS,
    Context,
    SourceError,
    SourceSkip,
)
from reach_around.counts.tiktok_user import TokenSink as TiktokTokenSink
from reach_around.counts.token_health import (
    STATUS_VALUES,
    SourceHealthHistory,
    parse_health_history_map,
    parse_utc_stamp,
    serialize_health_history_map,
    strict_json_loads,
)
from reach_around.counts.twitch_user import TokenSink
from reach_around.net.egress import Transport
from reach_around.net.fetch import FetchError, fetch_json

Numbers = dict[str, NumbersEntry]

_FIXED_HOSTS = {
    "bluesky": "public.api.bsky.app",
    "github": "api.github.com",
    "discord": "discord.com",
    "youtube": "www.googleapis.com",
    "twitch": "id.twitch.tv, api.twitch.tv",
    "instagram": "graph.instagram.com",
    "threads": "graph.threads.com",
    "tiktok": "open.tiktokapis.com",
}


def host_of(source: Source) -> str:
    """The host(s) a source talks to. Never holds a secret."""
    if isinstance(source, (MastodonSource, PeerTubeSource, OwncastSource)):
        return source.host
    if isinstance(source, MatrixSource):
        return source.room.split(":", 1)[1].lower() + " (and its client API host)"
    return _FIXED_HOSTS[source.kind]


# A good number is not replaced by a suspicious one without an explicit
# --accept-drop. A zero over a positive number, or a fall of more than
# DROP_PERCENT percent from a previous value of at least DROP_MIN_PREVIOUS, is
# far more likely a glitching API than a real change.
DROP_MIN_PREVIOUS = 1000
DROP_PERCENT = 90
ZERO_SUSPECT = "zero_suspect"
DROP_SUSPECT = "drop_suspect"
SUSPECT_KINDS = (ZERO_SUSPECT, DROP_SUSPECT)


def suspect_kind(previous: NumbersEntry | None, count: int) -> str | None:
    """A ``*_suspect`` word if ``count`` should not replace ``previous``."""
    if previous is None or previous.count == 0:
        return None
    if count == 0:
        return ZERO_SUSPECT
    if previous.count >= DROP_MIN_PREVIOUS and count * 100 < previous.count * (
        100 - DROP_PERCENT
    ):
        return DROP_SUSPECT
    return None


@dataclass(frozen=True)
class Outcome:
    platform: str
    kind: str
    status: str  # "ok", "error" or "skipped"
    count: int | None = None
    detail: str | None = None  # error class or skip reason, nothing else


def select(config: NumbersConfig, only: list[str] | None) -> list[Source]:
    """The sources to run; unknown ``only`` slugs raise ``ValueError``."""
    if not only:
        return list(config.sources)
    known = {source.platform for source in config.sources}
    unknown = sorted(set(only) - known)
    if unknown:
        raise ValueError(f"--only names no configured source: {', '.join(unknown)}")
    return [source for source in config.sources if source.platform in set(only)]


def refresh(
    sources: list[Source],
    previous: Numbers,
    *,
    env: Mapping[str, str],
    transport: Transport | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    fetch: Callable[..., dict[str, object]] = fetch_json,
    sleep: Callable[[float], None] | None = None,
    accept_drop: frozenset[str] = frozenset(),
    token_sink: TokenSink | None = None,
    meta_sink: MetaTokenSink | None = None,
    tiktok_sink: TiktokTokenSink | None = None,
) -> tuple[Numbers, list[Outcome]]:
    """Fetch every source; return the new numbers and one outcome per source."""
    numbers: Numbers = dict(previous)
    outcomes: list[Outcome] = []

    def call(url: str, **kwargs: Any) -> dict[str, object]:
        if transport is not None:
            kwargs["transport"] = transport
        if sleep is not None:
            kwargs["sleep"] = sleep
        return fetch(url, **kwargs)

    context = Context(
        fetch=call,
        env=env,
        meta_sink=meta_sink,
        token_sink=token_sink,
        tiktok_sink=tiktok_sink,
        today=now().astimezone(UTC).date(),
    )
    for source in sources:
        provider = PROVIDERS[source.kind]
        try:
            count = provider(source, context)
        except SourceSkip as skip:
            outcomes.append(
                Outcome(source.platform, source.kind, "skipped", None, skip.reason)
            )
        except (FetchError, SourceError) as err:
            outcomes.append(
                Outcome(source.platform, source.kind, "error", None, err.kind)
            )
        except Exception as exc:  # report the class only; text could hold anything
            outcomes.append(
                Outcome(source.platform, source.kind, "error", None, type(exc).__name__)
            )
        else:
            suspect = (
                None
                if source.platform in accept_drop
                else suspect_kind(previous.get(source.platform), count)
            )
            if suspect is not None:
                outcomes.append(
                    Outcome(source.platform, source.kind, "error", None, suspect)
                )
                continue
            numbers[source.platform] = NumbersEntry(
                count, now().astimezone(UTC).replace(microsecond=0), "api"
            )
            outcomes.append(Outcome(source.platform, source.kind, "ok", count))
    return numbers, outcomes


@dataclass(frozen=True)
class StatusDocument:
    """Validated contents of a ``numbers.status.json`` file."""

    committed: bool
    sources: dict[str, dict[str, str]]
    updated_at: datetime | None
    health_history: dict[str, SourceHealthHistory]


def load_status(path: Path) -> dict[str, dict[str, str]]:
    """The previous per-source status, or an empty mapping if absent or damaged."""
    try:
        raw = json.loads(_read(path, MAX_NUMBERS_BYTES))
    except (ConfigError, ValueError, RecursionError):
        return {}
    sources = raw.get("sources") if isinstance(raw, dict) else None
    if not isinstance(sources, dict):
        return {}
    clean: dict[str, dict[str, str]] = {}
    for slug, entry in sources.items():
        if isinstance(entry, dict) and all(
            isinstance(entry.get(key), str) for key in ("status", "at")
        ):
            item = {"status": str(entry["status"])[:40], "at": str(entry["at"])[:30]}
            if isinstance(entry.get("kind"), str):
                item["kind"] = str(entry["kind"])[:40]
            if isinstance(entry.get("detail"), str):
                item["detail"] = str(entry["detail"])[:60]
            clean[str(slug)[:40]] = item
    return clean


def load_status_history(path: Path) -> dict[str, SourceHealthHistory]:
    """Best-effort read of prior per-source health history inside a status file."""
    try:
        raw = strict_json_loads(_read(path, MAX_NUMBERS_BYTES))
    except (ConfigError, ValueError):
        return {}
    if not isinstance(raw, dict) or "health_history" not in raw:
        return {}
    try:
        return parse_health_history_map(raw["health_history"])
    except ValueError:
        return {}


def load_status_strict(path: Path) -> StatusDocument:
    """Strictly parse and validate ``numbers.status.json`` (fail-closed)."""
    raw = strict_json_loads(_read(path, MAX_NUMBERS_BYTES))
    if not isinstance(raw, dict):
        raise ValueError("status file must be a JSON object")
    if type(raw.get("version")) is not int or raw.get("version") != 1:
        raise ValueError("status file version must be 1")
    committed = raw.get("committed")
    if not isinstance(committed, bool):
        raise ValueError("status file committed flag must be a boolean")
    raw_sources = raw.get("sources")
    if not isinstance(raw_sources, dict):
        raise ValueError("status file sources must be an object")

    updated_at: datetime | None = None
    if "updated_at" in raw:
        raw_updated = raw["updated_at"]
        if not isinstance(raw_updated, str):
            raise ValueError("status file updated_at must be a UTC timestamp")
        updated_at = parse_utc_stamp(raw_updated)

    clean: dict[str, dict[str, str]] = {}
    newest_entry_at: datetime | None = None
    for slug, entry in raw_sources.items():
        if not isinstance(slug, str) or not slug or len(slug) > 40:
            raise ValueError("status file has an invalid source key")
        if not isinstance(entry, dict):
            raise ValueError("status file source entry must be an object")
        status_val = entry.get("status")
        at_val = entry.get("at")
        if not isinstance(status_val, str) or status_val not in STATUS_VALUES:
            raise ValueError("status file source has an invalid status")
        if not isinstance(at_val, str) or not at_val or len(at_val) > 30:
            raise ValueError("status file source has an invalid timestamp")
        item: dict[str, str] = {"status": status_val, "at": at_val}
        if "kind" in entry:
            kind_val = entry["kind"]
            if not isinstance(kind_val, str) or not kind_val or len(kind_val) > 40:
                raise ValueError("status file source has an invalid kind")
            item["kind"] = kind_val
        if "detail" in entry:
            detail_val = entry["detail"]
            if not isinstance(detail_val, str) or len(detail_val) > 60:
                raise ValueError("status file source has an invalid detail")
            item["detail"] = detail_val
        clean[slug] = item
        try:
            parsed_at = parse_utc_stamp(at_val)
        except ValueError:
            raise ValueError("status file source has an invalid timestamp") from None
        if newest_entry_at is None or parsed_at > newest_entry_at:
            newest_entry_at = parsed_at

    health_history: dict[str, SourceHealthHistory] = {}
    if "health_history" in raw:
        health_history = parse_health_history_map(raw["health_history"])

    return StatusDocument(
        committed=committed,
        sources=clean,
        updated_at=updated_at if updated_at is not None else newest_entry_at,
        health_history=health_history,
    )


def render_status(
    previous: dict[str, dict[str, str]],
    outcomes: list[Outcome],
    moment: datetime,
    committed: bool = True,
    *,
    health_history: Mapping[str, SourceHealthHistory] | None = None,
) -> str:
    """Status text: for each source only status, error class or reason, and time."""
    at = utc_stamp(moment)
    sources = dict(previous)
    for outcome in outcomes:
        item = {"status": outcome.status, "at": at}
        if outcome.kind:
            item["kind"] = outcome.kind
        if outcome.detail is not None:
            item["detail"] = outcome.detail
        sources[outcome.platform] = item
    payload: dict[str, object] = {
        "version": 1,
        "committed": committed,
        "updated_at": at,
        "sources": dict(sorted(sources.items())),
    }
    if health_history is not None:
        payload["health_history"] = serialize_health_history_map(health_history)
    return json.dumps(payload, indent=2) + "\n"
