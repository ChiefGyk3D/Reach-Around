# SPDX-License-Identifier: Apache-2.0
"""YouTube Data API public statistics for the kit (issue 1258). PUBLIC DATA.

Owner decision 2026-12-16: the vendor kit shows YouTube public numbers like the
Beacons kit does. This collector reads only what the Data API returns for a
public channel with an API key: the channel's viewCount and videoCount (the
subscriber count is stored by the ordinary follower read), and, for the newest
uploads, each video's title, publish date, viewCount, likeCount and
commentCount. Terms: Developer Policies III.E.4.b (no more than 30 days without
a refresh) and III.F.2.a (make clear YouTube is the source); see
docs/research/platform-terms-retention.md.

YouTube Analytics data (``youtube_analytics.py``) is a different class of data,
bound to the owner's authorization, and stays private (decision 2026-11-19).
Nothing here reads OAuth credentials, and every record is tagged
``api_provider=youtube_data_api``, never ``youtube_analytics``. The reader at
the bottom selects records by that tag, so an Analytics record can not be picked
up even if it were named like one of these.

API SPECIFICS (one place to correct them). VERIFIED against the official docs,
read 2026-12-16: channels (developers.google.com/youtube/v3/docs/channels):
statistics.viewCount, subscriberCount and videoCount are strings,
statistics.hiddenSubscriberCount is a boolean, and
contentDetails.relatedPlaylists.uploads is the uploads playlist id;
playlistItems.list (.../docs/playlistItems/list): maxResults 0 to 50 (default 5),
contentDetails.videoId, nextPageToken; videos (.../docs/videos): snippet.title (at
most 100 characters), snippet.publishedAt (ISO 8601), statistics viewCount,
likeCount and commentCount as strings, and videos.list id takes up to 50 comma
separated ids; quota (.../v3/determine_quota_cost): each of the three list calls
costs 1 unit. The x-goog-api-key header is documented for Google API keys
(docs.cloud.google.com/docs/authentication/api-keys-use); that YouTube accepts it
is INFERRED (the follower read already sends it).
INFERRED, not documented, to verify on the first live run: a like or comment
count the channel hides is absent from the answer (it is then stored as a gap,
never as zero); the first page of the uploads playlist holds the recent uploads
(the order of its items is not documented, so the videos are sorted by their own
snippet.publishedAt, newest first, and one with no readable publishedAt is
dropped). The follower read, not this module, reads hiddenSubscriberCount.

Bounds: at most ``MAX_VIDEOS`` videos, ``MAX_PAGES`` page of the uploads
playlist (``nextPageToken`` is never followed) and three requests per run, all
through the shared guarded fetch (https, fixed host, no redirect, key in a
header, fixed failure words).
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urlencode

from reach_around.config.numbers_sources import YOUTUBE_KEY_ENV, YoutubeSource
from reach_around.config.youtube_public import (
    CHANNEL_ID,
    MAX_COUNT,
    MAX_TITLE,
    MAX_VIDEOS,
    VIDEO_ID,
    YoutubePublic,
    YoutubeVideo,
)
from reach_around.counts.history import MAX_TEXT, History, Point, Record, Series
from reach_around.counts.history import parse_as_of as _parse_as_of
from reach_around.counts.providers import (
    _YOUTUBE_HOSTS,
    Context,
    SourceError,
    _guarded_fetch,
    _secret,
)
from reach_around.net.fetch import FetchError

Fetch = Callable[..., dict[str, object]]

PROVIDER = "youtube_data_api"
MAX_PAGES = 1
API = "https://www.googleapis.com/youtube/v3/"
METRIC_VIEWS = "channel_views"
METRIC_VIDEOS = "channel_videos"
METRIC_SUBSCRIBERS = "subscribers"  # stored by the follower read, same provider
_UPLOADS = re.compile(r"UU[A-Za-z0-9_-]{22}", re.ASCII)
_PUBLISHED = re.compile(r"\d{4}-\d{2}-\d{2}T[0-9:.]{8,12}Z", re.ASCII)
_CHANNEL_NOTE = "public channel statistics, YouTube Data API"
_VIDEO_NOTE = "public video statistics, YouTube Data API"


class YoutubePublicError(Exception):
    """A fixed word for a failed run; never a URL, key or response text."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(kind)


@dataclass(frozen=True)
class PublicFigure:
    metric: str
    value: int
    note: str


def video_metric(slot: int, kind: str) -> str:
    return f"video_{slot:02d}_{kind}"


def clean_title(value: object) -> str | None:
    """A title as plain one-line text, or None when nothing readable is left.

    Control, format (bidi and zero-width), surrogate, private-use and unassigned
    characters and line separators are dropped; other whitespace is collapsed."""
    if type(value) is not str:
        return None
    text = unicodedata.normalize("NFC", value)
    text = "".join(
        " "
        if ch.isspace()
        else ""
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}
        else ch
        for ch in text
    )
    return " ".join(text.split()) or None


def _note(fields: dict[str, str], title: str | None = None) -> str:
    """JSON that fits the history note (``MAX_TEXT``), the title cut to fit."""
    shown = (title or "")[:MAX_TITLE]
    while True:
        out = dict(fields)
        if title is not None:
            out["t"] = shown
        text = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
        if len(text) <= MAX_TEXT or not shown:
            return text
        shown = shown[:-1].rstrip()


def _items(payload: Mapping[str, object], limit: int) -> list[object]:
    found = payload.get("items")
    if not isinstance(found, list):
        raise SourceError("missing_field")
    return found[:limit]


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise SourceError("missing_field")
    return value


def _public_count(value: object) -> int:
    """A count the API sends as a string of ASCII digits, up to the model's own
    bound (the follower read's 11-digit limit is not used here, #1258)."""
    if (
        type(value) is str
        and value.isascii()
        and value.isdigit()
        and len(value) <= len(str(MAX_COUNT))
    ):
        value = int(value)
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise SourceError("bad_count")
    return value


def _count_of(stats: Mapping[str, object], name: str) -> int:
    if name not in stats:
        raise SourceError("missing_field")
    return _public_count(stats[name])


def _channel(
    ctx: Context, headers: dict[str, str], channel_id: str
) -> tuple[str, int, int, str]:
    query = {"part": "statistics,contentDetails", "id": channel_id}
    payload = _guarded_fetch(
        ctx,
        API + "channels?" + urlencode(query),
        _YOUTUBE_HOSTS,
        headers=headers,
        max_attempts=1,  # one request per call: the three-request bound is exact
    )
    rows = _items(payload, 1)
    if not rows:
        raise SourceError("missing_field")
    item = _mapping(rows[0])
    found = item.get("id")
    if type(found) is not str or not CHANNEL_ID.fullmatch(found):
        raise SourceError("missing_field")
    if found != channel_id:
        raise SourceError("missing_field")  # another channel's row is never stored
    stats = _mapping(item.get("statistics"))
    related = _mapping(_mapping(item.get("contentDetails")).get("relatedPlaylists"))
    uploads = related.get("uploads")
    if type(uploads) is not str or not _UPLOADS.fullmatch(uploads):
        raise SourceError("missing_field")
    views = _count_of(stats, "viewCount")
    videos = _count_of(stats, "videoCount")
    return found, views, videos, uploads


def _recent_ids(ctx: Context, headers: dict[str, str], uploads: str) -> list[str]:
    query = {
        "part": "contentDetails",
        "playlistId": uploads,
        "maxResults": str(MAX_VIDEOS),
    }
    payload = _guarded_fetch(
        ctx,
        API + "playlistItems?" + urlencode(query),
        _YOUTUBE_HOSTS,
        headers=headers,
        max_attempts=1,
    )
    ids: list[str] = []
    for item in _items(payload, MAX_VIDEOS * MAX_PAGES):
        details = item.get("contentDetails") if isinstance(item, dict) else None
        found = details.get("videoId") if isinstance(details, dict) else None
        if type(found) is str and VIDEO_ID.fullmatch(found) and found not in ids:
            ids.append(found)
    return ids


def _video_figures(
    video_id: str, item: Mapping[str, object], slot: int
) -> list[PublicFigure] | None:
    """The figures of one video in ``slot``, or None when the row is unusable."""
    snippet = item.get("snippet")
    stats = item.get("statistics")
    if not isinstance(snippet, dict) or not isinstance(stats, dict):
        return None
    title = clean_title(snippet.get("title"))
    published = snippet.get("publishedAt")
    if (
        title is None
        or type(published) is not str
        or not _PUBLISHED.fullmatch(published)
    ):
        return None
    try:
        day = date.fromisoformat(published[:10])
        views = _count_of(stats, "viewCount")
    except (ValueError, SourceError):
        return None  # a bad row is skipped; the other videos still count
    note = _note({"v": video_id, "p": day.isoformat()}, title)
    out = [PublicFigure(video_metric(slot, "views"), views, note)]
    for kind, name in (("likes", "likeCount"), ("comments", "commentCount")):
        if name not in stats:
            continue  # hidden or switched off: a gap, never a zero
        try:
            value = _public_count(stats[name])
        except SourceError:
            continue
        out.append(PublicFigure(video_metric(slot, kind), value, _VIDEO_NOTE))
    return out


def _published_at(item: Mapping[str, object] | None) -> datetime | None:
    snippet = item.get("snippet") if item is not None else None
    published = snippet.get("publishedAt") if isinstance(snippet, dict) else None
    if type(published) is not str or not _PUBLISHED.fullmatch(published):
        return None
    try:
        return datetime.fromisoformat(published)
    except ValueError:
        return None


def _videos(
    ctx: Context, headers: dict[str, str], ids: list[str]
) -> list[PublicFigure]:
    if not ids:
        return []
    query = {"part": "snippet,statistics", "id": ",".join(ids)}
    payload = _guarded_fetch(
        ctx,
        API + "videos?" + urlencode(query),
        _YOUTUBE_HOSTS,
        headers=headers,
        max_attempts=1,
    )
    answered: dict[str, Mapping[str, object]] = {}
    for item in _items(payload, MAX_VIDEOS * 2):
        found = item.get("id") if isinstance(item, dict) else None
        if type(found) is str and found in ids and isinstance(item, dict):
            answered.setdefault(found, item)
    # The order of an uploads playlist is not documented, so the videos are
    # sorted by their own publish time, newest first (the sort is stable; a video
    # with no readable publish time is dropped).
    dated = [
        (when, video_id)
        for video_id in ids
        if (when := _published_at(answered.get(video_id))) is not None
    ]
    dated.sort(key=lambda pair: pair[0], reverse=True)
    figures: list[PublicFigure] = []
    slot = 0
    for _, video_id in dated:
        rows = _video_figures(video_id, answered[video_id], slot + 1)
        if rows is None:
            continue
        slot += 1
        figures.extend(rows)
    return figures


def _collect(
    source: YoutubeSource, env: Mapping[str, str], fetch: Fetch
) -> list[PublicFigure]:
    name = source.api_key_env
    if type(name) is not str or name != YOUTUBE_KEY_ENV:
        raise SourceError("bad_credential_name")
    channel_id = source.channel_id
    if channel_id is None or source.handle_env is not None:
        raise SourceError("bad_source_setting")
    ctx = Context(fetch=fetch, env=env)
    headers = {"x-goog-api-key": _secret(env, YOUTUBE_KEY_ENV)}
    try:
        found, views, videos, uploads = _channel(ctx, headers, channel_id)
        figures = [
            PublicFigure(METRIC_VIEWS, views, _note({"c": found})),
            PublicFigure(METRIC_VIDEOS, videos, _CHANNEL_NOTE),
        ]
        figures.extend(_videos(ctx, headers, _recent_ids(ctx, headers, uploads)))
        return figures
    finally:
        headers.clear()  # the credential does not outlive the call


def collect_public(
    source: YoutubeSource, env: Mapping[str, str], fetch: Fetch
) -> list[PublicFigure]:
    """The public figures of one channel, or ``YoutubePublicError`` with a fixed
    word. Every exception is reduced to a word here, with no cause kept, so no
    key, URL or response text can reach a log."""
    word = "fetch_failed"
    try:
        return _collect(source, env, fetch)
    except (SourceError, FetchError) as exc:
        if type(exc.kind) is str:
            word = exc.kind
    except Exception:
        word = "fetch_failed"
    raise YoutubePublicError(word) from None


# --- the reader: records of the history file to the value the kit shows --------


def _snapshot_note(records: list[Record], metric: str, stamp: str) -> dict[str, str]:
    """The JSON note of the ORIGINAL record (a correction's note says why it was
    made, so the original holds the id, title and date)."""
    for record in records:
        if (
            record.type == "record"
            and record.metric == metric
            and record.as_of_utc == stamp
            and record.note is not None
        ):
            try:
                found = json.loads(record.note)
            except ValueError:
                return {}
            if isinstance(found, dict) and all(
                type(k) is str and type(v) is str for k, v in found.items()
            ):
                return found
    return {}


def _at(points: list[Point], stamp: str) -> int | None:
    for point in points:
        if point.as_of_utc == stamp:
            return point.value
    return None


def select(history: History, platform: str, channel_id: str) -> YoutubePublic | None:
    """The newest public snapshot of ``platform`` in ``history``, or None.

    Only a record with ``api_provider: youtube_data_api`` (which the history
    validator allows on ``source: api`` records only) is read, and only by the
    metric names above; a YouTube Analytics record has the other tag and is never
    looked at. Redacted records are gone from the list, so they are gaps. A
    snapshot that does not parse is left out, not repaired. The snapshot must
    name ``channel_id`` (the configured channel); one recorded for another
    channel is no tab.
    """
    allowed = [
        r
        for r in history.records
        if r.platform == platform and r.api_provider == PROVIDER
    ]

    def points(metric: str) -> list[Point]:
        return Series([r for r in allowed if r.metric == metric]).points()

    channel = points(METRIC_VIEWS)
    if not channel:
        return None
    stamp = channel[-1].as_of_utc
    day = _parse_as_of(stamp).date()
    ident = _snapshot_note(allowed, METRIC_VIEWS, stamp).get("c", "")
    if ident != channel_id:
        return None
    # Every displayed number comes from the run that wrote the selected channel
    # record (same run id), so nothing collected for another channel, or in an
    # earlier run, can show under this one (#1258).
    run = next(
        (
            r.run_id
            for r in allowed
            if r.type == "record" and r.metric == METRIC_VIEWS and r.as_of_utc == stamp
        ),
        None,
    )
    keys = {
        (r.metric, r.as_of_utc)
        for r in allowed
        if r.type == "record" and r.run_id == run
    }

    def bound(metric: str) -> list[Point]:
        return [p for p in points(metric) if (metric, p.as_of_utc) in keys]

    subscribers = next((p.value for p in reversed(bound(METRIC_SUBSCRIBERS))), None)
    first = bound(video_metric(1, "views"))
    recent_stamp = first[-1].as_of_utc if first else None
    videos: list[YoutubeVideo] = []
    if recent_stamp is not None:
        for slot in range(1, MAX_VIDEOS + 1):
            views = _at(bound(video_metric(slot, "views")), recent_stamp)
            if views is None:
                break
            note = _snapshot_note(allowed, video_metric(slot, "views"), recent_stamp)
            try:
                videos.append(
                    YoutubeVideo(
                        video_id=note.get("v", ""),
                        title=note.get("t", ""),
                        published=date.fromisoformat(note.get("p", "")),
                        views=views,
                        likes=_at(bound(video_metric(slot, "likes")), recent_stamp),
                        comments=_at(
                            bound(video_metric(slot, "comments")), recent_stamp
                        ),
                    )
                )
            except ValueError:
                continue  # one unreadable video is left out; the rest stay
    try:
        return YoutubePublic(
            channel_id=ident,
            as_of=day,
            subscribers=subscribers,
            views=channel[-1].value,
            videos=_at(bound(METRIC_VIDEOS), stamp),
            recent_as_of=(
                _parse_as_of(recent_stamp).date()
                if recent_stamp is not None and videos
                else None
            ),
            recent=tuple(videos),
        )
    except ValueError:
        return None
