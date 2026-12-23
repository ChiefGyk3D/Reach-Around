# SPDX-License-Identifier: Apache-2.0
"""The ``numbers`` config: where each platform's follower count comes from.

Credentials are never in the config. A keyed source reads its value from one
FIXED environment variable (supplied by ``doppler run`` or the CI store); a
config may only repeat that canonical name, never name another variable. The
value is read only at fetch time.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from reach_around.config.fediverse_sources import (
    MAX_FEDIVERSE_SOURCES,
    FediverseSource,
    sources_problem,
)
from reach_around.config.sanitized import SanitizedModel
from reach_around.net.egress import EgressBlocked, validate_hostname

MAX_SOURCES = 50

_SLUG = r"^[a-z0-9][a-z0-9-]{0,39}$"
_ENV_NAME = r"^[A-Z][A-Z0-9_]{1,63}$"
_HANDLE = re.compile(
    r"^(?=.{4,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_DID = re.compile(r"^did:[a-z]{3,10}:[A-Za-z0-9._:-]{1,200}$")
_ACCT = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_GITHUB_USER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_INVITE = re.compile(r"^[A-Za-z0-9-]{2,32}$")
_ALIAS = re.compile(r"^#[A-Za-z0-9._=/+-]{1,100}:([A-Za-z0-9.-]{3,253})$")
_CHANNEL_ID = re.compile(r"^UC[A-Za-z0-9_-]{22}$")
_TWITCH_LOGIN = re.compile(r"^[A-Za-z0-9_]{3,25}$")

_THREADS_USER_ID = re.compile(r"^[0-9]{1,24}$")
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

Platform = Annotated[str, StringConstraints(pattern=_SLUG)]
EnvName = Annotated[str, StringConstraints(pattern=_ENV_NAME)]


# Fixed credential variable names for Twitch. Names are not configurable: a
# config can never point the collector at another variable.
YOUTUBE_KEY_ENV = "YOUTUBE_API_KEY"  # noqa: S105 (a variable NAME)
# The YouTube channel handle (not a secret, but kept in the secret store so it can
# be changed without editing the config). Only the NAME is configurable-looking.
YOUTUBE_HANDLE_ENV = "YOUTUBE_USERNAME"
CLIENT_ID_ENV = "TWITCH_CLIENT_ID"
CLIENT_SECRET_ENV = "TWITCH_CLIENT_SECRET"  # noqa: S105 (a variable NAME)
USER_TOKEN_ENV = "TWITCH_USER_ACCESS_TOKEN"  # noqa: S105 (a variable NAME)
REFRESH_TOKEN_ENV = "TWITCH_USER_REFRESH_TOKEN"  # noqa: S105 (a variable NAME)

# Fixed credential variable names for YouTube Analytics (owner OAuth). ASSUMED
# names: no vendor text names them; they are this project's choice. Names are
# not configurable.
YOUTUBE_OAUTH_CLIENT_ID_ENV = "YOUTUBE_OAUTH_CLIENT_ID"
YOUTUBE_OAUTH_CLIENT_SECRET_ENV = "YOUTUBE_OAUTH_CLIENT_SECRET"  # noqa: S105 (a NAME)
YOUTUBE_OAUTH_REFRESH_TOKEN_ENV = "YOUTUBE_OAUTH_REFRESH_TOKEN"  # noqa: S105 (a NAME)

# Fixed credential variable names for TikTok. Names are not configurable.
TIKTOK_ACCESS_ENV = "TIKTOK_ACCESS_TOKEN"  # noqa: S105 (a variable NAME)
TIKTOK_REFRESH_ENV = "TIKTOK_REFRESH_TOKEN"  # noqa: S105 (a variable NAME)
TIKTOK_CLIENT_KEY_ENV = "TIKTOK_CLIENT_KEY"
TIKTOK_CLIENT_SECRET_ENV = "TIKTOK_CLIENT_SECRET"  # noqa: S105 (a variable NAME)


class _Source(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    platform: Platform
    # true (default): a platforms item for this platform shows the count on the
    # link hub. false: the count feeds only the media kit and the numbers file;
    # the hub never prints it (#689).
    show_on_hub: Annotated[bool, Field(strict=True)] = True


class BlueskySource(_Source):
    kind: Literal["bluesky"]
    actor: str

    @field_validator("actor")
    @classmethod
    def _actor(cls, value: str) -> str:
        if not (_HANDLE.match(value) or _DID.match(value)):
            raise ValueError("actor must be a handle like name.bsky.social or a DID")
        return value


class _HostedSource(_Source):
    host: str

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        try:
            return validate_hostname(value)
        except EgressBlocked:
            raise ValueError(
                "host must be a public host name (no IP address, no localhost, "
                "no port or path)"
            ) from None


class MastodonSource(_HostedSource):
    """Any server with the Mastodon API (Pixelfed and others included)."""

    kind: Literal["mastodon"]
    acct: str

    @field_validator("acct")
    @classmethod
    def _acct(cls, value: str) -> str:
        if not _ACCT.match(value):
            raise ValueError("acct must be the local user name, without a leading @")
        return value


class PeerTubeSource(_HostedSource):
    kind: Literal["peertube"]
    channel: Annotated[
        str,
        StringConstraints(
            pattern=(
                r"^(?:[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}"
                r"|\.[A-Za-z0-9_-][A-Za-z0-9_.-]{0,98}"
                r"|\.\.[A-Za-z0-9_.-]{1,98})$"
            )
        ),
    ]

    @field_validator("channel")
    @classmethod
    def _channel(cls, value: str) -> str:
        if value in {".", ".."}:
            raise ValueError("channel must not be a dot segment")
        return value


class OwncastSource(_HostedSource):
    kind: Literal["owncast"]


class GithubSource(_Source):
    kind: Literal["github"]
    user: str

    @field_validator("user")
    @classmethod
    def _user(cls, value: str) -> str:
        if not _GITHUB_USER.match(value):
            raise ValueError("user is not a valid GitHub user name")
        return value


class DiscordSource(_Source):
    kind: Literal["discord"]
    invite: str

    @field_validator("invite")
    @classmethod
    def _invite(cls, value: str) -> str:
        if not _INVITE.match(value):
            raise ValueError("invite must be the invite code, not a URL")
        return value


class MatrixSource(_Source):
    kind: Literal["matrix"]
    room: str

    @field_validator("room")
    @classmethod
    def _room(cls, value: str) -> str:
        found = _ALIAS.match(value)
        if not found:
            raise ValueError("room must be a public alias like #room:example.org")
        try:
            validate_hostname(found.group(1))
        except EgressBlocked:
            raise ValueError(
                "the alias server must be a public host name with no port"
            ) from None
        return value


class YoutubeSource(_Source):
    kind: Literal["youtube"]
    # Exactly one of ``channel_id`` or ``handle_env`` is set. ``handle_env`` only
    # repeats the fixed name YOUTUBE_USERNAME; the handle itself is read from that
    # variable at fetch time and validated there (#709).
    channel_id: str | None = None
    handle_env: Literal["YOUTUBE_USERNAME"] | None = None
    # Only the canonical name is accepted (the key may be left out).
    api_key_env: Literal["YOUTUBE_API_KEY"] = "YOUTUBE_API_KEY"  # noqa: S105
    # Off by default. When true, also collect the owner's authorized YouTube
    # Analytics figures (views, watch time, demographics) with OAuth credentials
    # from fixed environment variables. PRIVATE: never shown publicly (#391).
    # Removal of records past 30 days is NOT done here: it is the history
    # tombstone tool (#586). Until that is merged the owner removes them by hand.
    analytics: Annotated[bool, Field(strict=True)] = False
    # Off by default. When true, also collect the channel's PUBLIC statistics
    # (total views, video count, and the title, date, views, likes and comments
    # of the newest uploads) with the same API key (#1258, owner decision
    # 2026-12-16). Unlike ``analytics`` this is public data and has no OAuth.
    public_stats: Annotated[bool, Field(strict=True)] = False

    @field_validator("channel_id")
    @classmethod
    def _channel(cls, value: str | None) -> str | None:
        if value is not None and not _CHANNEL_ID.match(value):
            raise ValueError("channel_id must be the UC... channel id")
        return value

    @model_validator(mode="after")
    def _one_lookup(self) -> YoutubeSource:
        if (self.channel_id is None) == (self.handle_env is None):
            raise ValueError(
                "set exactly one of channel_id (the UC... id) or "
                "handle_env: YOUTUBE_USERNAME"
            )
        if self.public_stats is True and self.channel_id is None:
            # The kit tab must match its history to one channel, so a handle
            # (which can move to another channel) is not an identity (#1258).
            raise ValueError("public_stats needs channel_id, not handle_env")
        return self


class TwitchSource(_Source):
    kind: Literal["twitch"]
    login: str
    # Only the canonical names are accepted (the keys may be left out).
    client_id_env: Literal["TWITCH_CLIENT_ID"] = "TWITCH_CLIENT_ID"
    client_secret_env: Literal["TWITCH_CLIENT_SECRET"] = "TWITCH_CLIENT_SECRET"  # noqa: S105
    # Opt-in refresh of a broadcaster user token. Refused at run time unless the
    # caller supplies a sink that stores the rotated pair.
    auto_refresh: bool = False

    @field_validator("login")
    @classmethod
    def _login(cls, value: str) -> str:
        if not _TWITCH_LOGIN.match(value):
            raise ValueError("login must be a Twitch login name")
        return value


class _MetaSource(_Source):
    """Shared shape of the Instagram and Threads follower sources.

    The long-lived user token is read from one fixed environment variable
    (``INSTAGRAM_ACCESS_TOKEN`` or ``THREADS_ACCESS_TOKEN``); the config cannot
    name another, so no unrelated variable can be sent to the platform. The
    value is never in the config. ``token_expires`` is
    the non-secret day the token expires (the owner records it; about 60 days
    after issue or last refresh). ``refresh_within_days`` is how close to that
    day a run refreshes the token once.
    """

    token_expires: date | None = None
    refresh_within_days: Annotated[int, Field(strict=True, ge=1, le=59)] = 10
    # Off by default. The shipped code has no sink that can store a new token,
    # so a run only reports that a refresh is due. True is refused at run time
    # unless the caller supplies a real token sink.
    auto_refresh: Annotated[bool, Field(strict=True)] = False

    @field_validator("token_expires", mode="before")
    @classmethod
    def _expires_day(cls, value: object) -> object:
        if value is None or type(value) is date:
            return value
        if isinstance(value, str) and _ISO_DAY.match(value):
            return value
        raise ValueError("token_expires must be a date written YYYY-MM-DD")

    @field_validator("token_expires")
    @classmethod
    def _expires_plausible(cls, value: date | None) -> date | None:
        # Long-lived tokens last about 60 days; a day far ahead would silence
        # every reminder.
        if value is not None and value > datetime.now(UTC).date() + timedelta(days=120):
            raise ValueError("token_expires is more than 120 days from today")
        return value


class InstagramSource(_MetaSource):
    kind: Literal["instagram"]

    @property
    def access_token_env(self) -> str:
        """The one environment variable NAME read. Fixed; not configurable."""
        return "INSTAGRAM_ACCESS_TOKEN"

    # Off by default. PRIVATE owner insights (#393): when true, also collect the
    # owner's account reach, views, interactions and follower demographics into the
    # history file only. Needs ``user_id`` (the numeric Instagram professional
    # account id, the path segment of the insights route). UNVERIFIED vendor
    # behavior (docs/instagram-insights.md, #552).
    analytics: Annotated[bool, Field(strict=True)] = False
    user_id: str | None = None

    @field_validator("user_id")
    @classmethod
    def _user_id(cls, value: str | None) -> str | None:
        if value is not None and not _THREADS_USER_ID.fullmatch(value):
            raise ValueError("user_id must be the numeric Instagram account id")
        return value

    @model_validator(mode="after")
    def _analytics_needs_user_id(self) -> InstagramSource:
        if self.analytics is True and self.user_id is None:
            raise ValueError("analytics: true needs user_id (the numeric account id)")
        return self


class ThreadsSource(_MetaSource):
    kind: Literal["threads"]

    @property
    def access_token_env(self) -> str:
        """The one environment variable NAME read. Fixed; not configurable."""
        return "THREADS_ACCESS_TOKEN"

    # Threads user id (digits), the path segment of the documented insights route.
    user_id: str
    # Off by default. UNVERIFIED vendor behavior (see docs/engagement-sources.md):
    # when true, also collect aggregate views and engagement numbers.
    insights: Annotated[bool, Field(strict=True)] = False

    @field_validator("user_id")
    @classmethod
    def _user_id(cls, value: str) -> str:
        if not _THREADS_USER_ID.match(value):
            raise ValueError("user_id must be the numeric Threads user id")
        return value


class TiktokSource(_Source):
    """TikTok follower count from a user token (scope ``user.info.stats``).

    The credential variable names are fixed; a config may only repeat them.
    ``auto_refresh`` is off and refused at run time unless the caller supplies a
    sink that stores the rotated token pair.
    """

    kind: Literal["tiktok"]
    access_token_env: Literal["TIKTOK_ACCESS_TOKEN"] = "TIKTOK_ACCESS_TOKEN"  # noqa: S105
    client_key_env: Literal["TIKTOK_CLIENT_KEY"] = "TIKTOK_CLIENT_KEY"
    client_secret_env: Literal["TIKTOK_CLIENT_SECRET"] = "TIKTOK_CLIENT_SECRET"  # noqa: S105
    auto_refresh: Annotated[bool, Field(strict=True)] = False
    # Off by default. UNVERIFIED vendor behavior (see docs/engagement-sources.md):
    # when true, also collect aggregate views and engagement numbers.
    insights: Annotated[bool, Field(strict=True)] = False


Source = Annotated[
    BlueskySource
    | MastodonSource
    | PeerTubeSource
    | OwncastSource
    | GithubSource
    | DiscordSource
    | MatrixSource
    | YoutubeSource
    | TwitchSource
    | InstagramSource
    | ThreadsSource
    | TiktokSource,
    Field(discriminator="kind"),
]


class NumbersConfig(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    sources: list[Source] = Field(default_factory=list, max_length=MAX_SOURCES)
    # The fediverse collector (#940): public post counts of one Bluesky and one
    # Mastodon-API account. Daily only; no token; the account is config only.
    # Schema only: at least one entry when the key is present, and no repeated
    # entry. "At most one source per kind" is a run-time check that a list schema
    # cannot express (see docs/config.md); the validator below stays the authority.
    fediverse: list[FediverseSource] = Field(
        default_factory=list,
        max_length=MAX_FEDIVERSE_SOURCES,
        json_schema_extra={"minItems": 1, "uniqueItems": True},
    )
    # Per-platform stale limit in days for hand-kept numbers (default 30). The
    # key is a platform slug; a number older than its limit is stale.
    stale_days: dict[Platform, Annotated[int, Field(strict=True, ge=1, le=365)]] = (
        Field(default_factory=dict, max_length=MAX_SOURCES)
    )

    # Per-platform retention window in days for stored ``api`` history rows
    # (#620). Only a warning reads it: ``counts refresh`` counts the rows within
    # ``retain_warn_days`` of the window; nothing is stored or deleted for it.
    retain_days: dict[Platform, Annotated[int, Field(strict=True, ge=1, le=3650)]] = (
        Field(default_factory=dict, max_length=MAX_SOURCES)
    )
    retain_warn_days: Annotated[int, Field(strict=True, ge=1, le=365)] = 7

    history_file: str | None = Field(default=None, min_length=1, max_length=300)

    @model_validator(mode="after")
    def _margin_under_every_window(self) -> NumbersConfig:
        for platform, days in self.retain_days.items():
            if days <= self.retain_warn_days:
                raise ValueError(
                    f"retain_days for {platform!r} ({days}) must be more than "
                    f"retain_warn_days ({self.retain_warn_days})"
                )
        return self

    @field_validator("history_file")
    @classmethod
    def _history_file(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if (
            "\x00" in value
            or "\n" in value
            or "\\" in value
            or value.startswith("/")
            or any(part in ("", ".", "..") for part in value.split("/"))
        ):
            raise ValueError(
                "history_file must be a relative file path inside the folder of "
                "the config, with no '..'"
            )
        return value

    @model_validator(mode="after")
    def _sources_not_written_empty(self) -> NumbersConfig:
        # Leaving ``sources`` out is fine (only ``stale_days``); writing an
        # empty list is almost certainly a mistake.
        if "sources" in self.model_fields_set and not self.sources:
            raise ValueError("sources must list at least one source, or be left out")
        return self

    @model_validator(mode="after")
    def _one_analytics_source(self) -> NumbersConfig:
        # One run appends at most 200 history records; each analytics source can
        # add up to 62 (YouTube, #391) or 43 (Instagram, #393), so at most one
        # source per provider may collect them.
        for kind, kind_type in (
            ("youtube", YoutubeSource),
            ("instagram", InstagramSource),
        ):
            count = sum(
                1
                for source in self.sources
                if isinstance(source, kind_type) and source.analytics is True
            )
            if count > 1:
                raise ValueError(
                    f"analytics: true is allowed on at most one {kind} source "
                    f"(found {count})"
                )
        return self

    @model_validator(mode="after")
    def _fediverse_is_sound(self) -> NumbersConfig:
        if "fediverse" in self.model_fields_set and not self.fediverse:
            raise ValueError("fediverse must list at least one source, or be left out")
        problem = sources_problem(self.fediverse)
        if problem is not None:
            raise ValueError(problem)
        return self

    @model_validator(mode="after")
    def _one_source_per_platform(self) -> NumbersConfig:
        seen: set[str] = set()
        for source in self.sources:
            if source.platform in seen:
                raise ValueError(f"platform {source.platform!r} has two sources")
            seen.add(source.platform)
        return self
