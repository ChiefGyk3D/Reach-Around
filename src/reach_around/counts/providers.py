# SPDX-License-Identifier: Apache-2.0
"""One function per platform kind: fetch, parse, return a validated count.

Fixed providers use fixed hosts. Configurable hosts were
validated as public names when the config loaded, and the transport checks
every resolved address again at connect time.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from reach_around.config.blocks import MAX_COUNT
from reach_around.config.numbers_sources import (
    YOUTUBE_HANDLE_ENV,
    YOUTUBE_KEY_ENV,
    BlueskySource,
    DiscordSource,
    GithubSource,
    InstagramSource,
    MastodonSource,
    MatrixSource,
    OwncastSource,
    PeerTubeSource,
    ThreadsSource,
    TiktokSource,
    TwitchSource,
    YoutubeSource,
)
from reach_around.counts.meta_user import (
    MetaError,
    MetaTokenSink,
    follower_total,
    token_configured,
)
from reach_around.counts.tiktok_user import (
    TiktokError,
)
from reach_around.counts.tiktok_user import (
    TokenSink as TiktokTokenSink,
)
from reach_around.counts.tiktok_user import (
    follower_total as tiktok_follower_total,
)
from reach_around.counts.tiktok_user import (
    token_configured as tiktok_token_configured,
)
from reach_around.counts.twitch_user import (
    TokenSink,
    TwitchUserError,
    check_names,
    followers_with_user_token,
    user_token_configured,
)
from reach_around.net.egress import EgressBlocked, validate_hostname
from reach_around.net.fetch import FetchError

# kind -> status word when a fetch is intentionally skipped (exit code 0)
SKIP_USER_AUTH = "needs_user_token"
SKIP_FEDERATION_DISABLED = "federation_disabled"
SKIP_HIDDEN = "hidden_subscriber_count"
SKIP_TOKEN_NOT_SET = "token_not_set"  # noqa: S105

Fetch = Callable[..., dict[str, object]]


class SourceSkip(Exception):
    """The source cannot give a number by design; not a failure."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class SourceError(Exception):
    """The source answered, but not with a usable count."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(kind)


@dataclass(frozen=True)
class Context:
    fetch: Fetch
    env: Mapping[str, str]
    token_sink: TokenSink | None = None
    meta_sink: MetaTokenSink | None = None
    tiktok_sink: TiktokTokenSink | None = None
    today: date | None = None


def _check_count(value: object) -> int:
    """A whole number from 0 to MAX_COUNT; bool, float, str and nesting refused."""
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise SourceError("bad_count")
    return value


def _count(payload: Mapping[str, object], field: str) -> int:
    if field not in payload:
        raise SourceError("missing_field")
    return _check_count(payload[field])


def _digit_count(value: object) -> int:
    """A count the API sends as a string of digits (YouTube) or as an int."""
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= 11
    ):
        value = int(value)
    return _check_count(value)


def _secret(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise SourceError("missing_credential")
    if len(value) > 512 or any(not ch.isprintable() or ch.isspace() for ch in value):
        raise SourceError("invalid_credential")
    return value


_FETCH_WORDS = frozenset(
    {
        "bad_json",
        "bad_url",
        "content_encoding",
        "content_type",
        "redirect",
        "too_large",
        "rate_limited",
        "server_error",
        "egress_scheme",
        "egress_port",
        "egress_host_syntax",
        "egress_non_public_address",
        "egress_no_address",
        "egress_resolution_failed",
        "egress_resolution_timeout",
        "egress_resolution_busy",
        "egress_connect_failed",
        "egress_tls_failed",
        "egress_timeout",
    }
)
_HTTP_WORD = re.compile(r"http_[45][0-9]{2}", re.ASCII)
_YOUTUBE_HOSTS = frozenset({"www.googleapis.com"})
_TWITCH_HOSTS = frozenset({"id.twitch.tv", "api.twitch.tv"})


def _guarded_fetch(
    ctx: Context, url: str, hosts: frozenset[str], **kwargs: Any
) -> dict[str, object]:
    """Fetch for a call that carries a credential.

    The URL must be https on one of the fixed ``hosts`` with no port; redirects
    are refused; ``FetchError`` (fixed words only) passes through; any other
    exception becomes the fixed word ``fetch_failed`` with no cause kept, so no
    header, URL or body text can reach a log or an error."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in hosts or parts.port:
        raise SourceError("bad_host")
    word = "fetch_failed"
    try:
        return ctx.fetch(url, follow_redirects=False, **kwargs)
    except FetchError as exc:
        # only a word from the closed set crosses; the exception itself, its
        # args, code and text are dropped
        found = exc.kind if type(exc.kind) is str else ""
        if found in _FETCH_WORDS or _HTTP_WORD.fullmatch(found):
            word = found
        failure_is_fetch_error = True
    except Exception:
        failure_is_fetch_error = False
    if failure_is_fetch_error:
        raise FetchError(word)
    raise SourceError("fetch_failed")


def _object(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise SourceError("missing_field")
    return value


def _first(payload: Mapping[str, object], key: str) -> Mapping[str, object]:
    value = payload.get(key)
    if not isinstance(value, list) or not value or not isinstance(value[0], dict):
        raise SourceError("missing_field")
    return value[0]


def bluesky(source: BlueskySource, ctx: Context) -> int:
    url = "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=" + quote(
        source.actor, safe=""
    )
    return _count(ctx.fetch(url), "followersCount")


def mastodon(source: MastodonSource, ctx: Context) -> int:
    url = f"https://{source.host}/api/v1/accounts/lookup?acct=" + quote(
        source.acct, safe=""
    )
    return _count(ctx.fetch(url), "followers_count")


def peertube(source: PeerTubeSource, ctx: Context) -> int:
    channel = quote(source.channel, safe="")
    url = f"https://{source.host}/api/v1/video-channels/{channel}"
    return _count(ctx.fetch(url), "followersCount")


def owncast(source: OwncastSource, ctx: Context) -> int:
    try:
        payload = ctx.fetch(f"https://{source.host}/api/followers?limit=1")
    except FetchError as exc:
        if exc.kind in {"http_403", "http_404"}:
            raise SourceSkip(SKIP_FEDERATION_DISABLED) from None
        raise
    return _count(_object(payload, "pagination"), "total")


def github(source: GithubSource, ctx: Context) -> int:
    url = "https://api.github.com/users/" + quote(source.user, safe="")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    return _count(ctx.fetch(url, headers=headers), "followers")


def discord(source: DiscordSource, ctx: Context) -> int:
    url = (
        "https://discord.com/api/v10/invites/"
        + quote(source.invite, safe="")
        + "?with_counts=true"
    )
    return _count(ctx.fetch(url), "approximate_member_count")


def _homeserver(server: str, ctx: Context) -> str:
    """The client API host for ``server``, following .well-known if published."""
    try:
        well_known = ctx.fetch(f"https://{server}/.well-known/matrix/client")
    except FetchError as exc:
        if exc.kind == "http_404":
            return server
        raise
    base = _object(well_known, "m.homeserver").get("base_url")
    if not isinstance(base, str):
        raise SourceError("bad_well_known")
    try:
        parts = urlsplit(base)
        if (
            parts.scheme != "https"
            or parts.port not in (None, 443)
            or parts.hostname is None
            or parts.username is not None
            or parts.query
            or parts.fragment
            or parts.path not in ("", "/")
        ):
            raise SourceError("bad_well_known")
        return validate_hostname(parts.hostname)
    except (ValueError, EgressBlocked):
        raise SourceError("bad_well_known") from None


def matrix(source: MatrixSource, ctx: Context) -> int:
    alias = source.room
    server = alias.split(":", 1)[1].lower()
    host = _homeserver(server, ctx)
    resolved = ctx.fetch(
        f"https://{host}/_matrix/client/v3/directory/room/" + quote(alias, safe="")
    )
    room_id = resolved.get("room_id")
    if (
        not isinstance(room_id, str)
        or not room_id.startswith("!")
        or len(room_id) > 255
    ):
        raise SourceError("missing_field")
    try:
        summary = ctx.fetch(
            f"https://{host}/_matrix/client/v1/room_summary/"
            + quote(room_id, safe="")
            + "?"
            + urlencode({"via": server})
        )
    except FetchError as exc:
        if exc.kind in ("http_401", "http_403", "http_404"):
            raise SourceError("room_not_public") from None
        raise
    return _count(summary, "num_joined_members")


# YouTube handle: 3 to 30 ASCII letters, digits, underscore, hyphen or period; no
# separator at either end. Non-Latin handles are not supported (refused, not
# guessed at). An optional single leading @ is accepted.
_YT_HANDLE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{1,28}[A-Za-z0-9])", re.ASCII)


def _youtube_handle(env: Mapping[str, str]) -> str:
    value = env.get(YOUTUBE_HANDLE_ENV, "")
    if not value:
        raise SourceError("missing_handle")
    bare = value[1:] if value.startswith("@") else value
    if not _YT_HANDLE.fullmatch(bare):
        raise SourceError("invalid_handle")
    return "@" + bare


def youtube(source: YoutubeSource, ctx: Context) -> int:
    # use-time name and type check, before the environment is read
    name = source.api_key_env
    if type(name) is not str or name != YOUTUBE_KEY_ENV:
        raise SourceError("bad_credential_name")
    # exactly one lookup, again at use time (a forged object skips load checks)
    channel_id = source.channel_id
    handle_name = source.handle_env
    if (channel_id is None) == (handle_name is None):
        raise SourceError("bad_source_setting")
    if channel_id is not None and type(channel_id) is not str:
        raise SourceError("bad_source_setting")
    if handle_name is not None and (
        type(handle_name) is not str or handle_name != YOUTUBE_HANDLE_ENV
    ):
        raise SourceError("bad_source_setting")
    return _unseal(_youtube_sealed(ctx, channel_id))


def _unseal(outcome: tuple[str, object]) -> int:
    """Turn a sealed helper's outcome back into a count or the usual exception.

    The exception is raised here, in a frame that holds no credential, so a
    traceback-locals logger sees none."""
    tag, value = outcome
    if tag == "ok" and type(value) is int:
        return value
    word = value if type(value) is str else "fetch_failed"
    if tag == "skip":
        raise SourceSkip(word)
    if tag == "fetch":
        raise FetchError(word)
    raise SourceError(word)


def _sealed_outcome(exc: Exception) -> tuple[str, object]:
    """The fixed word for a failure; the exception itself is not kept."""
    if isinstance(exc, SourceSkip):
        return ("skip", exc.reason if type(exc.reason) is str else "fetch_failed")
    if isinstance(exc, FetchError):
        return ("fetch", exc.kind if type(exc.kind) is str else "fetch_failed")
    if isinstance(exc, SourceError):
        return ("source", exc.kind if type(exc.kind) is str else "fetch_failed")
    return ("source", "fetch_failed")


def _youtube_sealed(ctx: Context, channel_id: str | None) -> tuple[str, object]:
    """The credential-bearing YouTube call. Every exception is caught here and
    reduced to a fixed word; the credential locals are cleared on the way out,
    so no traceback frame of the caller holds them."""
    key: str | None = None
    headers: dict[str, str] | None = None
    try:
        key = _secret(ctx.env, YOUTUBE_KEY_ENV)
        query = {"part": "statistics"}
        if channel_id is not None:
            query["id"] = channel_id
        else:
            query["forHandle"] = _youtube_handle(ctx.env)
        url = "https://www.googleapis.com/youtube/v3/channels?" + urlencode(query)
        # the key travels in a header, never in the URL
        headers = {"x-goog-api-key": key}
        payload = _guarded_fetch(ctx, url, _YOUTUBE_HOSTS, headers=headers)
        stats = _object(_first(payload, "items"), "statistics")
        if stats.get("hiddenSubscriberCount") is True:
            raise SourceSkip(SKIP_HIDDEN)
        if "subscriberCount" not in stats:
            raise SourceError("missing_field")
        return ("ok", _digit_count(stats["subscriberCount"]))
    except Exception as exc:
        return _sealed_outcome(exc)
    finally:
        key = None
        headers = None


def twitch(source: TwitchSource, ctx: Context) -> int:
    try:
        use_user_token = user_token_configured(source, ctx.env)
    except TwitchUserError as err:
        raise SourceError(err.kind) from None
    if use_user_token:
        try:
            total = followers_with_user_token(
                source, ctx.env, ctx.fetch, ctx.token_sink
            )
        except TwitchUserError as err:
            raise SourceError(err.kind) from None
        return _check_count(total)
    try:
        check_names(source)
    except TwitchUserError as err:
        raise SourceError(err.kind) from None
    return _unseal(_twitch_app_sealed(source, ctx))


def _twitch_app_sealed(source: TwitchSource, ctx: Context) -> tuple[str, object]:
    """The credential-bearing Twitch app-token path; see ``_youtube_sealed``."""
    client_id: str | None = None
    client_secret: str | None = None
    form: bytes | None = None
    token: object = None
    token_reply: object = None
    headers: dict[str, str] | None = None
    try:
        client_id = _secret(ctx.env, source.client_id_env)
        client_secret = _secret(ctx.env, source.client_secret_env)
        form = urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            }
        ).encode("ascii")
        token_reply = _guarded_fetch(
            ctx,
            "https://id.twitch.tv/oauth2/token",
            _TWITCH_HOSTS,
            method="POST",
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        token = token_reply.get("access_token")
        if not isinstance(token, str) or not token or len(token) > 512:
            raise SourceError("missing_field")
        headers = {"Authorization": f"Bearer {token}", "Client-Id": client_id}
        user = _guarded_fetch(
            ctx,
            "https://api.twitch.tv/helix/users?" + urlencode({"login": source.login}),
            _TWITCH_HOSTS,
            headers=headers,
        )
        user_id = _first(user, "data").get("id")
        if not isinstance(user_id, str) or not (
            user_id.isascii() and user_id.isdigit()
        ):
            raise SourceError("missing_field")
        try:
            followers = _guarded_fetch(
                ctx,
                "https://api.twitch.tv/helix/channels/followers?"
                + urlencode({"broadcaster_id": user_id, "first": "1"}),
                _TWITCH_HOSTS,
                headers=headers,
            )
        except FetchError as exc:
            # Twitch has asked for a user token (moderator:read:followers) on this
            # route; app credentials cannot get one. Say so; do not guess another route.
            if exc.kind in ("http_401", "http_403"):
                raise SourceSkip(SKIP_USER_AUTH) from None
            raise
        return ("ok", _count(followers, "total"))
    except Exception as exc:
        return _sealed_outcome(exc)
    finally:
        client_id = client_secret = form = token = token_reply = headers = None


def _meta(source: InstagramSource | ThreadsSource, ctx: Context) -> int:
    """Instagram and Threads: the API when the token variable holds a value,
    otherwise a skip (the number stays hand-kept; see the docs)."""
    try:
        configured = token_configured(source, ctx.env)
    except MetaError as err:
        raise SourceError(err.kind) from None
    if not configured:
        raise SourceSkip(SKIP_TOKEN_NOT_SET)
    today = ctx.today if ctx.today is not None else datetime.now(UTC).date()
    try:
        total = follower_total(source, ctx.env, ctx.fetch, ctx.meta_sink, today)
    except MetaError as err:
        raise SourceError(err.kind) from None
    return _check_count(total)


def instagram(source: InstagramSource, ctx: Context) -> int:
    return _meta(source, ctx)


def threads(source: ThreadsSource, ctx: Context) -> int:
    return _meta(source, ctx)


def tiktok(source: TiktokSource, ctx: Context) -> int:
    """TikTok: the API when the access token variable holds a value, otherwise a
    skip (the number stays hand-kept; see docs/tiktok-source.md)."""
    try:
        configured = tiktok_token_configured(source, ctx.env)
    except TiktokError as err:
        raise SourceError(err.kind) from None
    if not configured:
        raise SourceSkip(SKIP_TOKEN_NOT_SET)
    try:
        total = tiktok_follower_total(source, ctx.env, ctx.fetch, ctx.tiktok_sink)
    except TiktokError as err:
        raise SourceError(err.kind) from None
    return _check_count(total)


PROVIDERS: dict[str, Callable[..., int]] = {
    "bluesky": bluesky,
    "mastodon": mastodon,
    "peertube": peertube,
    "owncast": owncast,
    "github": github,
    "discord": discord,
    "matrix": matrix,
    "youtube": youtube,
    "twitch": twitch,
    "instagram": instagram,
    "threads": threads,
    "tiktok": tiktok,
}
