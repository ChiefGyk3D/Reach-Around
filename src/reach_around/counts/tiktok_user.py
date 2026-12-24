# SPDX-License-Identifier: Apache-2.0
"""TikTok follower total from a user token, with one optional refresh.

API facts (VERIFIED = read on the vendor page on 2026-11-09, no live call made;
INFERRED = not stated on a page this code could read):

* VERIFIED https://developers.tiktok.com/doc/tiktok-api-v2-get-user-info :
  ``GET https://open.tiktokapis.com/v2/user/info/`` with a required ``fields``
  query parameter and ``Authorization: Bearer <user token>``; ``follower_count``
  (int64) needs the scope ``user.info.stats``; the answer holds ``data.user``
  and an ``error`` object whose ``code`` is ``"ok"`` on success.
* VERIFIED https://developers.tiktok.com/doc/oauth-refresh-a-user-access-token :
  refresh is ``POST https://open.tiktokapis.com/v2/oauth/token/``, form encoded,
  with ``client_key``, ``client_secret``, ``grant_type=refresh_token`` and
  ``refresh_token``; the answer holds ``access_token``, ``expires_in``,
  ``refresh_token``, ``refresh_expires_in``, ``open_id``, ``scope`` and
  ``token_type``.
* VERIFIED https://developers.tiktok.com/doc/oauth-user-access-token-management :
  access token lives 2 hours, refresh token 180 days; every refresh returns a
  different refresh token and a replaced one stops working, so the new pair is
  always handed to the sink (and is the only usable pair afterwards).
* VERIFIED https://developers.tiktok.com/doc/tiktok-api-v2-error-handling :
  ``access_token_invalid`` is HTTP 401; ``scope_not_authorized`` is also HTTP
  401.
* The fetch layer, when asked, returns only the ``error.code`` word of a 400 or
  401 body (8 KiB cap, lowercase letters, digits and underscores, 40 at most),
  never body text. Only ``access_token_invalid`` leads to a refresh;
  ``scope_not_authorized`` is ``scope_missing``; anything else is
  ``token_rejected``, with no rotation.

Rules: no secret is written to disk by this module; the rotated pair goes to a
``TokenSink`` whose ``store`` must return exactly ``True``. Errors and alerts
carry fixed words and variable NAMES, never a value, URL or response body. The
token travels only in the ``Authorization`` header. No redirect is followed.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, TextIO
from urllib.parse import urlencode, urlsplit

from reach_around.config.numbers_sources import (
    TIKTOK_ACCESS_ENV,
    TIKTOK_CLIENT_KEY_ENV,
    TIKTOK_CLIENT_SECRET_ENV,
    TIKTOK_REFRESH_ENV,
    TiktokSource,
)
from reach_around.counts.history import MAX_VALUE
from reach_around.net.fetch import FetchError

HOST = "open.tiktokapis.com"
INFO_URL = f"https://{HOST}/v2/user/info/?fields=follower_count"
TOKEN_URL = f"https://{HOST}/v2/oauth/token/"
MAX_TOKEN_LEN = 512
MAX_BODY = 65_536
FETCH_TIMEOUT = 10.0
MAX_ACCESS_LIFE = 2 * 86_400
MAX_REFRESH_LIFE = 400 * 86_400
NEEDED_SCOPE = "user.info.stats"

Fetch = Callable[..., dict[str, object]]


class TiktokError(Exception):
    """Fixed-word failure; same ``kind`` contract as SourceError."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(kind)


@dataclass(frozen=True)
class TokenPair:
    """A token pair. ``repr`` never shows a value."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class TokenNames:
    """The environment variable NAMES that hold the pair. Safe to print."""

    access: str
    refresh: str


@dataclass(frozen=True)
class HealthAlert:
    """Content-free token health alert (shape for issue 390).

    ``kind``: ``refresh_needed`` (token rejected and no refresh is possible),
    ``refresh_failed`` (TikTok refused the refresh; authorize again),
    ``rotated_unstored`` (a new pair exists only in memory),
    ``refresh_response_invalid`` (TikTok answered a refresh with a pair but the
    rest of the answer is implausible or lacks the scope; the pair was still
    handed to the sink, the new access token was not used),
    ``scope_missing`` (401 ``scope_not_authorized``: the owner must authorize
    ``user.info.stats``; no refresh), ``token_rejected`` (401 with an unknown or
    absent code, or still refused after one refresh; owner action).
    """

    source: str
    kind: str
    names: tuple[str, ...]

    def line(self) -> str:
        return (
            f"token-health: source={self.source} kind={self.kind} "
            f"names={','.join(self.names)}"
        )


class TokenSink(Protocol):
    """Where a rotated pair goes.

    Future hook (NOT implemented): a sink that writes the pair to the secret
    manager. Agents never touch the secret store, so only the no-op sink ships.
    A sink must never log or print the values.
    """

    def store(self, pair: TokenPair, names: TokenNames, source: str) -> bool:
        """Persist the pair; return exactly ``True`` once it is kept.

        Any other result or any exception counts as not persisted and fails
        the collection.
        """
        ...

    def alert(self, alert: HealthAlert) -> None: ...


class NoopSink:
    """Prints the secret NAMES and what the owner must do; keeps no value."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def _out(self) -> TextIO:
        return self._stream if self._stream is not None else sys.stderr

    def store(self, pair: TokenPair, names: TokenNames, source: str) -> bool:
        self.alert(
            HealthAlert(source, "rotated_unstored", (names.access, names.refresh))
        )
        print(
            f"  action needed: TikTok rotated the token pair for {source}. This "
            f"run did not store it. Store the new values under {names.access} "
            f"and {names.refresh} in the secret manager, or authorize again "
            "(docs/tiktok-source.md).",
            file=self._out(),
        )
        return False  # nothing was kept

    def alert(self, alert: HealthAlert) -> None:
        print(alert.line(), file=self._out())


def check_url(url: str) -> None:
    """Refuse anything but plain https to exactly the TikTok API host."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise TiktokError("bad_host") from None
    if (
        parts.scheme != "https"
        or parts.hostname != HOST
        or port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise TiktokError("bad_host")


def check_source(source: TiktokSource) -> None:
    """Use-time check of names and types, before any environment read.

    ``model_copy`` and ``model_construct`` skip validation, so the fixed names
    and the boolean are required again here. Fixed words, no value echoed.
    """
    if (
        source.access_token_env != TIKTOK_ACCESS_ENV
        or source.client_key_env != TIKTOK_CLIENT_KEY_ENV
        or source.client_secret_env != TIKTOK_CLIENT_SECRET_ENV
    ):
        raise TiktokError("bad_credential_name")
    if type(source.auto_refresh) is not bool:
        raise TiktokError("bad_auto_refresh")
    if type(getattr(source, "insights", False)) is not bool:
        raise TiktokError("bad_source_setting")


def _usable(value: str) -> bool:
    return bool(value) and (
        len(value) <= MAX_TOKEN_LEN
        and value.isascii()
        and all(ch.isprintable() and not ch.isspace() for ch in value)
    )


def _life(value: object, top: int) -> bool:
    return type(value) is int and 0 < value <= top


def _response_ok(reply: Mapping[str, object]) -> bool:
    """The non-token parts of a refresh answer are plausible and in scope."""
    scope = reply.get("scope")
    token_type = reply.get("token_type")
    return (
        _life(reply.get("expires_in"), MAX_ACCESS_LIFE)
        and _life(reply.get("refresh_expires_in"), MAX_REFRESH_LIFE)
        and isinstance(token_type, str)
        and token_type.lower() == "bearer"
        and isinstance(scope, str)
        and NEEDED_SCOPE in scope.split(",")
    )


def _token(value: object) -> str:
    if not isinstance(value, str) or not _usable(value):
        raise TiktokError("missing_field")
    return value


def token_configured(source: TiktokSource, env: Mapping[str, str]) -> bool:
    check_source(source)
    return bool(env.get(TIKTOK_ACCESS_ENV))


class _Session:
    def __init__(
        self,
        source: TiktokSource,
        env: Mapping[str, str],
        fetch: Fetch,
        sink: TokenSink | None,
        allow_refresh: bool = True,
    ) -> None:
        check_source(source)
        self.source = source
        self.fetch = fetch
        self.can_refresh = allow_refresh and source.auto_refresh is True
        if self.can_refresh and (sink is None or isinstance(sink, NoopSink)):
            # The no-op sink discards the rotated pair, so a refresh would
            # break the next run (the old refresh token stops working).
            raise TiktokError("refresh_needs_sink")
        self.sink: TokenSink = sink if sink is not None else NoopSink()
        value = env.get(TIKTOK_ACCESS_ENV, "")
        if not value:
            raise TiktokError("missing_credential")
        if not _usable(value):
            raise TiktokError("invalid_credential")
        self.access = value
        # Only an enabled refresh reads the other three variables.
        self.refresh_value = env.get(TIKTOK_REFRESH_ENV, "") if self.can_refresh else ""
        self.client_key = env.get(TIKTOK_CLIENT_KEY_ENV, "") if self.can_refresh else ""
        self.client_secret = (
            env.get(TIKTOK_CLIENT_SECRET_ENV, "") if self.can_refresh else ""
        )
        self.refreshed = False

    def _alert(self, kind: str) -> None:
        # A sink is an untrusted boundary: its failure is dropped unformatted.
        try:
            self.sink.alert(
                HealthAlert(
                    self.source.platform, kind, (TIKTOK_ACCESS_ENV, TIKTOK_REFRESH_ENV)
                )
            )
        except Exception:  # noqa: S110
            pass

    def _call(self, url: str, **kw: object) -> dict[str, object]:
        """The only fetch site. Anything but a FetchError becomes a fixed word.

        The unexpected exception is dropped in the except block and the word is
        raised outside it, so no cause or context can carry a header or body.
        """
        failed = False
        try:
            return self.fetch(
                url,
                follow_redirects=False,
                max_bytes=MAX_BODY,
                timeout=FETCH_TIMEOUT,
                **kw,
            )
        except FetchError:
            raise
        except Exception:
            failed = True
        finally:
            kw.clear()
        if failed:
            raise TiktokError("fetch_failed")
        raise TiktokError("fetch_failed")  # unreachable; keeps the checker calm

    def _refresh_sealed(self) -> tuple[TokenPair | None, bool]:
        """Run the credential-bearing refresh POST and clear locals on exit."""
        form: bytes | None = None
        reply: dict[str, object] | None = None
        pair: TokenPair | None = None
        try:
            check_url(TOKEN_URL)
            form = urlencode(
                {
                    "client_key": self.client_key,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_value,
                }
            ).encode("ascii")
            # One POST only: rotation may have happened before a 429 or 5xx, and
            # a replay would send the invalidated refresh token.
            reply = self._call(
                TOKEN_URL,
                method="POST",
                body=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                max_attempts=1,
            )
            pair = TokenPair(
                _token(reply.get("access_token")), _token(reply.get("refresh_token"))
            )
            return pair, _response_ok(reply)
        except Exception:
            return None, False
        finally:
            form = None
            reply = None
            pair = None

    def _refresh(self) -> None:
        if self.refreshed:
            self._alert("token_rejected")
            raise TiktokError("token_rejected")
        usable = (
            self.can_refresh
            and _usable(self.refresh_value)
            and _usable(self.client_key)
            and _usable(self.client_secret)
        )
        if not usable:
            # No refresh request is made: the owner refreshes by hand.
            self._alert("refresh_needed")
            raise TiktokError("token_expired")
        self.refreshed = True
        pair, valid = self._refresh_sealed()
        if pair is None:
            self._alert("refresh_failed")
            raise TiktokError("refresh_failed")
        # Store first. Only a pair the sink confirmed (receipt exactly True)
        # replaces the one in use; the sink's exception is never kept.
        kept = False
        try:
            kept = (
                self.sink.store(
                    pair,
                    TokenNames(TIKTOK_ACCESS_ENV, TIKTOK_REFRESH_ENV),
                    self.source.platform,
                )
                is True
            )
        except Exception:
            kept = False
        if not kept:
            self._alert("rotated_unstored")
        if not valid:
            # Rotation may already have happened, so the pair went to the sink
            # above; the new access token is not used for the count.
            pair = None
            self._alert("refresh_response_invalid")
            raise TiktokError("refresh_response_invalid")
        if not kept:
            pair = None
            raise TiktokError("refresh_store_failed")
        self.access = pair.access_token
        self.refresh_value = pair.refresh_token

    def get_info(self) -> dict[str, object]:
        return self.api(INFO_URL)

    def api(self, url: str, body: bytes | None = None) -> dict[str, object]:
        """One authorized call with the 401 classification and one refresh."""
        check_url(url)
        for _ in range(2):
            expired = False
            headers: dict[str, str] | None = None
            kw: dict[str, object] | None = None
            try:
                headers = {"Authorization": f"Bearer {self.access}"}
                kw = {"headers": headers, "error_code": True}
                if body is not None:
                    headers["Content-Type"] = "application/json"
                    kw.update(method="POST", body=body, max_attempts=1)
                return self._call(url, **kw)
            except FetchError as exc:
                if exc.kind != "http_401":
                    raise
                code = exc.code
                if code == "scope_not_authorized":
                    # Owner action; rotating tokens would not help.
                    self._alert("scope_missing")
                    raise TiktokError("scope_missing") from None
                if code != "access_token_invalid":
                    # Absent or unknown code: never rotate automatically.
                    self._alert("token_rejected")
                    raise TiktokError("token_rejected") from None
                expired = True
            finally:
                headers = None
                kw = None
            if expired:
                self._refresh()
        self._alert("token_rejected")
        raise TiktokError("token_rejected")


def follower_total(
    source: TiktokSource,
    env: Mapping[str, str],
    fetch: Fetch,
    sink: TokenSink | None,
) -> object:
    """The raw ``follower_count``; the caller validates it as a count."""
    session = _Session(source, env, fetch, sink)
    reply = session.get_info()
    err = reply.get("error")
    if isinstance(err, dict) and err.get("code") not in (None, "ok"):
        raise TiktokError("api_error")
    data = reply.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict) or "follower_count" not in user:
        raise TiktokError("missing_field")
    return user["follower_count"]


# ---------------------------------------------------------------------------
# Optional video stats (issue 395). Off unless ``insights`` is true in the config.
#
# VERIFIED 2026-11-09 https://developers.tiktok.com/doc/tiktok-api-v2-video-list :
#   POST https://open.tiktokapis.com/v2/video/list/ , scope ``video.list``,
#   JSON body ``cursor`` (int64, UTC Unix milliseconds; older videos than it) and
#   ``max_count`` (int32, default 10, at most 20); answer ``data.videos``,
#   ``data.cursor``, ``data.has_more`` and ``error``; public videos only, newest
#   first. The page documents the ``fields`` query parameter only by example.
# VERIFIED 2026-11-09 https://developers.tiktok.com/doc/tiktok-api-v2-video-object :
#   ``create_time`` int64 UTC seconds, ``view_count`` int64, ``like_count``,
#   ``comment_count``, ``share_count`` int32.
# INFERRED: there is no account-level view total, so the number is a sum of
# per-video counts; those counts are lifetime counts of each video. Whether the
# ``fields`` list below is accepted as written, and whether ``video.list`` returns
# data in a Sandbox, are UNVERIFIED.
# ---------------------------------------------------------------------------

VIDEO_URL = (
    f"https://{HOST}/v2/video/list/"
    "?fields=id,create_time,view_count,like_count,comment_count,share_count"
)
VIDEO_WINDOW_DAYS = 28
VIDEO_PAGE_SIZE = 20
VIDEO_MAX_PAGES = 5
MAX_VIDEO_COUNT = 10**12
MAX_CURSOR = 2**63 - 1  # documented int64


def _whole(value: object, top: int) -> int | None:
    if type(value) is not int or not 0 <= value <= top:
        return None
    return value


def video_stats(
    source: TiktokSource,
    env: Mapping[str, str],
    fetch: Fetch,
    now_utc_seconds: int,
) -> dict[str, int]:
    """Aggregate over public videos posted in the last 28 days (UTC).

    ``video_views_28d`` = sum of ``view_count`` and ``video_engagement_28d`` = sum
    of ``like_count + comment_count + share_count``, both over the videos whose
    ``create_time`` is within 28 days of ``now``. The counts are each video's
    lifetime counts. A metric is left out (never zero) when any video in the
    window lacks a field or has a wrong type. Raises ``window_incomplete`` when
    the page limit ends before the window does. Never refreshes tokens.
    """
    session = _Session(source, env, fetch, None, allow_refresh=False)
    cutoff = now_utc_seconds - VIDEO_WINDOW_DAYS * 86_400
    views: int | None = 0
    engagement: int | None = 0
    videos = 0
    cursor: int | None = None
    for _ in range(VIDEO_MAX_PAGES):
        request: dict[str, int] = {"max_count": VIDEO_PAGE_SIZE}
        if cursor is not None:
            request["cursor"] = cursor
        body = json.dumps(request).encode("ascii")
        reply = session.api(VIDEO_URL, body)
        err = reply.get("error")
        if isinstance(err, dict) and err.get("code") not in (None, "ok"):
            raise TiktokError("api_error")
        data = reply.get("data")
        items = data.get("videos") if isinstance(data, dict) else None
        if items is None and isinstance(data, dict) and "videos" not in data:
            items = []  # an account with no public videos may omit the list
        if not isinstance(items, list) or len(items) > VIDEO_PAGE_SIZE:
            raise TiktokError("missing_field")
        more = data.get("has_more") if isinstance(data, dict) else None
        if type(more) is not bool:
            raise TiktokError("missing_field")
        reached_cutoff = False
        for item in items:
            if not isinstance(item, dict):
                raise TiktokError("missing_field")
            created = _whole(item.get("create_time"), now_utc_seconds + 86_400)
            if created is None:
                raise TiktokError("missing_field")
            if created < cutoff:
                reached_cutoff = True
                break
            videos += 1
            view = _whole(item.get("view_count"), MAX_VIDEO_COUNT)
            views = None if view is None or views is None else views + view
            parts = [
                _whole(item.get(name), MAX_VIDEO_COUNT)
                for name in ("like_count", "comment_count", "share_count")
            ]
            if engagement is not None:
                engagement = (
                    None if None in parts else engagement + sum(p or 0 for p in parts)
                )
        if not isinstance(data, dict):
            raise TiktokError("missing_field")
        if reached_cutoff or more is False:
            return _video_result(views, engagement, videos)
        nxt = data.get("cursor")
        if (
            type(nxt) is not int
            or not 0 < nxt <= MAX_CURSOR
            or (cursor is not None and nxt >= cursor)
        ):
            raise TiktokError("missing_field")
        cursor = nxt
    raise TiktokError("window_incomplete")


def _video_result(
    views: int | None, engagement: int | None, videos: int
) -> dict[str, int]:
    out: dict[str, int] = {"videos_28d": videos}
    for total in (views, engagement):
        if total is not None and total > MAX_VALUE:
            raise TiktokError("bad_aggregate")
    if views is not None:
        out["video_views_28d"] = views
    if engagement is not None:
        out["video_engagement_28d"] = engagement
    if views is None and engagement is None:
        raise TiktokError("missing_field")
    return out
